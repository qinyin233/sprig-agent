"""Keep a useful repair turn when a check's only stack frame is in the omitted middle."""

from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import check_source_preview, request_size
from sprig_agent.provider import Provider, ProviderError
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_named_reads import call
from tests.test_native_protocols import backend


class CheckProjectionTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.lib = self.root / "lib"
        self.lib.mkdir()
        (self.lib / "AGENTS.md").write_bytes(b"RULE_FROM_LIB\n")

    def project(self, language, size):
        if language == "python":
            source = self.lib / "calc.py"
            source.write_bytes(b"def calc(x):\n    return missing + 1\n")
            (self.root / "test_calc.py").write_text(f"""import sys, unittest
sys.path.insert(0, 'lib')
from calc import calc
class Example(unittest.TestCase):
    def test_answer(self):
        self.assertEqual(calc(41), 42)
print("START" + "x" * {size} + "PRIVATE_MIDDLE", flush=True)
suite = unittest.main(exit=False)
print("y" * {size} + "END", flush=True)
sys.exit(not suite.result.wasSuccessful())
""", encoding="utf-8")
            command = (sys.executable, "-B", "-I", "test_calc.py")
        else:
            source = self.lib / "calc.cjs"
            source.write_bytes(b"module.exports = function calc(x) {\n    return missing + 1;\n};\n")
            (self.root / "unit.test.cjs").write_text(f"""const test = require('node:test');
const assert = require('node:assert/strict');
const calc = require('./lib/calc.cjs');
test('answer', t => {{
  console.log("START" + "x".repeat({size}) + "PRIVATE_MIDDLE");
  t.diagnostic("y".repeat({size}) + "END");
  assert.equal(calc(41), 42);
}});
""", encoding="utf-8")
            command = (shutil.which("node"), "--test", "--test-reporter=tap", "unit.test.cjs")
        cfg = Config(self.root, "fixture", proxy="direct", checks=(command,), check_before_task=True,
                     max_steps=1, check_after_edit=True, compact_context=True, max_context_bytes=16384,
                     check_source_paths=("lib/",))
        return cfg, source

    def test_noisy_project_can_be_repaired_in_one_response(self):
        for api, stream, language in product(("chat_completions", "messages", "responses"),
                                             (False, True), ("python", "node")):
            sampled = (language == "python") == stream
            with self.subTest(api=api, stream=stream, language=language, sampled=sampled):
                cfg, source = self.project(language, 20000 if sampled else 6500)
                old = source.read_bytes()
                requests, approvals = [], []

                def edit(payload):
                    result, = [row for row in values(payload) if "source_excerpts" in row]
                    self.assertTrue(result["locations_from_complete_check"])
                    self.assertEqual(result["output_truncated"], sampled)
                    self.assertTrue(result["output_context_truncated"])
                    self.assertIn("END", result["output"])
                    self.assertNotIn("PRIVATE_MIDDLE", json.dumps(payload))
                    self.assertIn("RULE_FROM_LIB", json.dumps(payload))
                    self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), cfg.max_output)
                    item, = result["source_excerpts"]
                    self.assertEqual(item["path"], "lib/" + source.name)
                    self.assertEqual(item["focus_line"], 2)
                    self.assertIn("2:     return missing + 1", item["content"])
                    if sampled:
                        self.assertEqual([r["path"] for r in result["suggested_read_file"]], [item["path"]])
                    line = "    return x + 1" + (";" if language == "node" else "")
                    return answer(api, stream, calls=[("repair", "edit_lines", {
                        "path": item["path"], "read_id": item["read_id"],
                        "edits": [{"start_line": 2, "end_line": 2, "lines": [line]}]})])

                with backend(api, [edit], requests, stream=stream) as url:
                    cfg = replace(cfg, base_url=url, wire_api=api, stream=stream,
                                  check_history_format="observations" if stream else "tool_calls")
                    with closing(Tools(cfg, lambda message: approvals.append(message) or True)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Repair calc")
                self.assertTrue(done)
                self.assertEqual(source.read_bytes(), old.replace(b"missing", b"x"))
                self.assertEqual([a.split()[0] for a in approvals], ["RUN", "WRITE", "RUN"])
                self.assertEqual(len(requests), 1)
                self.assertLessEqual(requests[0]["bytes"], cfg.max_context_bytes)
                self.assertNotIn("source_excerpts", json.dumps(history))
                self.assertNotIn("output_context_truncated", json.dumps(history))
                self.assertEqual(history, validate_history(history))
                failed, = [row for row in values(history) if row.get("returncode") == 1]
                self.assertEqual("PRIVATE_MIDDLE" in failed["output"], not sampled)
                self.assertEqual(failed["output_truncated"], sampled)

    def observe(self, cfg, *, numbered=False):
        provider = Mock()
        responses = [{"role": "assistant", "content": "Report the failure"}]
        if numbered:
            cfg = replace(cfg, check_before_task=False, max_steps=2)
            responses.insert(0, call("selected", "run_check", {"index": 1}))
        provider.complete.side_effect = responses
        approvals = []
        with closing(Tools(cfg, lambda m: approvals.append(m) or len(approvals) == 1)) as tools:
            agent = Agent(cfg, provider, tools, lambda _: None)
            history, done = agent.run("Diagnose the failure")
            self.assertFalse(done)
            self.assertEqual(len(provider.complete.call_args_list), 2 if numbered else 1)
            messages, schemas = provider.complete.call_args.args
            self.assertLessEqual(request_size(cfg, messages, schemas), cfg.max_context_bytes)
            return messages, history, approvals, tools.read_versions.snapshot()

    def test_numbered_check_over_display_limit_preserves_output_and_log_metadata(self):
        cfg, _ = self.project("python", 20000)
        cfg = replace(cfg, max_context_bytes=131072, compact_context=False)
        messages, history, approvals, _ = self.observe(cfg, numbered=True)
        shown, = [r for r in values(messages) if "source_excerpts" in r]
        saved, = [r for r in values(history) if r.get("check") == 1]
        self.assertTrue(shown["output_truncated"] and shown["output_context_truncated"])
        self.assertEqual(shown["log"], saved["log"])
        self.assertEqual(shown["output_bytes"], saved["output_bytes"])
        self.assertEqual(shown["output_omitted_bytes"], saved["output_omitted_bytes"])
        self.assertEqual(len(saved["output"].encode()), cfg.max_output)
        self.assertNotIn("PRIVATE_MIDDLE", str(messages))
        self.assertIn("complete diagnostics", approvals[0])

    def test_sampled_output_cannot_bypass_scope_or_disabled_tools(self):
        cfg, _ = self.project("python", 20000)
        for change in ({"check_source_paths": ()}, {"check_source_paths": ("other/",)},
                       {"disabled_tools": ("read_log",)}, {"disabled_tools": ("read_file",)}):
            with self.subTest(change=change):
                messages, _, _, versions = self.observe(replace(cfg, **change))
                self.assertNotIn("source_excerpts", str(messages))
                self.assertNotIn("suggested_read_file", str(messages))
                self.assertNotIn("RULE_FROM_LIB", str(messages))
                self.assertFalse(versions)

    def test_oversize_report_cannot_be_treated_as_complete(self):
        cfg, _ = self.project("python", 35000)
        messages, _, _, versions = self.observe(cfg)
        self.assertNotIn("suggested_read_file", str(messages))
        self.assertFalse(versions)

    def test_restored_complete_report_and_clipped_history_are_distinct(self):
        cfg, source = self.project("python", 6500)
        output = "x" * 6500 + '\nFile "lib/calc.py", line 2, in calc\n' + "y" * 6500 + "\nEND"
        for flags in ({}, {"output_context_truncated": True}, {"output_truncated": True},
                      {"timed_out": True}, {"output_limited": True}):
            with self.subTest(flags=flags), closing(Tools(cfg, self.fail)) as tools:
                provider = Mock()
                provider.complete.return_value = {"role": "assistant", "content": "Diagnose"}
                agent = Agent(cfg, provider, tools, lambda _: None)
                observation = dict(approved=True, returncode=1, check=1, overall_acceptance=False,
                                   output=output, **flags)
                history = [{"role": "system", "content": ""}, {"role": "user", "content": "Review"},
                           call("check", "run_check", {"index": 1}),
                           {"role": "tool", "tool_call_id": "check", "content": json.dumps(observation)}]
                if flags.get("timed_out") or flags.get("output_limited"):
                    # Incomplete observations are protected from shortening.
                    with self.assertRaises(ProviderError):
                        agent._complete(history, step=1)
                    provider.complete.assert_not_called()
                else:
                    agent._complete(history, step=1)
                    sent = provider.complete.call_args.args[0]
                    row, = [r for r in values(sent) if r.get("check") == 1]
                    self.assertTrue(row["output_context_truncated"])
                    self.assertNotIn(source.name, row["output"])
                    self.assertEqual("source_excerpts" in row, not flags)
                self.assertEqual(json.loads(history[-1]["content"]), observation)
                self.assertEqual(bool(tools.read_versions.snapshot()), not flags)

    def test_sampled_report_cannot_disclose_ignored_or_private_files(self):
        for kind in ("ignored", "private", "command"):
            with self.subTest(kind=kind):
                cfg, source = self.project("python", 20000)
                ignore = self.root / ".sprigignore"
                ignore.write_text("lib/calc.py\n" if kind == "ignored" else "", encoding="utf-8")
                if kind == "private":
                    source.write_bytes(source.read_bytes() + b"# fixture-secret-key\n")
                    cfg = replace(cfg, api_key="fixture-secret-key")
                if kind == "command":
                    cfg = replace(cfg, checks=(cfg.checks[0] + (str(source),),))
                messages, _, _, versions = self.observe(cfg)
                self.assertNotIn("suggested_read_file", str(messages))
                self.assertNotIn("RULE_FROM_LIB", str(messages))
                self.assertFalse(versions)

    def test_shortening_cannot_split_an_absolute_fixed_check_path(self):
        private = str(self.root / ("HIDDEN_DRIVER_" * 7 + "test.py"))
        cfg = Config(self.root, "fixture", checks=((sys.executable, private),), max_output=1024)
        result = {"output": (private + "\n") * 50, "output_truncated": True}
        value = check_source_preview(cfg, result, 0)
        self.assertNotIn("HIDDEN_DRIVER", value["output"])
        self.assertIn("[check path]", value["output"])
        self.assertTrue(value["output_context_truncated"])
        self.assertIn(private, result["output"])

    def test_denied_and_hard_limited_commands_cannot_supply_a_diagnostic(self):
        cfg, _ = self.project("python", 20000)
        cfg = replace(cfg, max_output=1024, command_output_limit=25000)
        for allow in (True, False):
            with self.subTest(allow=allow), closing(Tools(cfg, lambda _: allow)) as tools:
                provider = Mock()
                agent = Agent(cfg, provider, tools, lambda _: None)
                history, done = agent.run("Repair calc")
                self.assertFalse(done)
                provider.complete.assert_not_called()
                result, = [v for v in values(history) if "approved" in v]
                self.assertEqual(result["approved"], allow)
                if allow:
                    self.assertTrue(result["output_limited"])
                self.assertFalse(tools.read_versions.snapshot())
                self.assertFalse(agent._check_locations)
                self.assertIsNone(tools._check_output)

    def test_new_human_guidance_and_reuse_do_not_recover_a_previous_sample(self):
        cfg, _ = self.project("python", 20000)
        pending = []
        approvals = []

        def decide(message):
            approvals.append(message)
            if len(approvals) == 1:
                pending.append("Explain only")
                return True
            return False

        with closing(Tools(cfg, decide)) as tools:
            provider = Mock()
            provider.complete.return_value = {"role": "assistant", "content": "The check failed"}
            agent = Agent(cfg, provider, tools, lambda _: None,
                          receive_input=lambda: [pending.pop()] if pending else [])
            history, done = agent.run("Investigate")
            self.assertFalse(done)
            self.assertEqual(agent.baseline_status, "steered")
            provider.complete.assert_not_called()
            self.assertIn("Explain only", str(history))
            self.assertNotIn("source_excerpts", str(history))
            self.assertFalse(tools.read_versions.snapshot())
            self.assertFalse(agent._check_locations)
            self.assertTrue(tools.logs.has_memory_log())
            # Even the same live log and tool ID cannot recreate a missing
            # stack frame from the saved preview on a later request.
            end = next(i for i, m in enumerate(history, 1) if m["role"] == "tool")
            selected, report = agent.project_context(history[:end])
            agent._show_check_locations(selected, report, agent.schemas, records=tools.instructions.context())
            self.assertNotIn("source_excerpts", str(selected))
            self.assertNotIn("suggested_read_file", str(selected))
            self.assertFalse(tools.read_versions.snapshot())

    def test_versions_and_approval_still_guard_a_repair_from_a_sampled_check(self):
        for event in ("deny", "change", "rule"):
            with self.subTest(event=event):
                cfg, source = self.project("node", 20000)
                original = source.read_bytes()
                approvals = []

                def propose(messages, schemas):
                    item, = next(row["source_excerpts"] for row in values(messages) if "source_excerpts" in row)
                    if event == "change":
                        source.write_bytes(b"// user edit\n")
                    if event == "rule":
                        (self.lib / "AGENTS.md").write_bytes(b"RULE_UPDATED\n")
                    return call("repair", "edit_lines", {
                        "path": item["path"], "read_id": item["read_id"],
                        "edits": [{"start_line": 2, "end_line": 2, "lines": ["    return x + 1;"]}]})

                provider = Mock()
                provider.complete.side_effect = propose
                with closing(Tools(cfg, lambda m: approvals.append(m.split()[0]) or len(approvals) == 1)) as tools:
                    _, done = Agent(cfg, provider, tools, lambda _: None).run("Repair calc")
                self.assertFalse(done)
                self.assertEqual(approvals, ["RUN", "WRITE"] if event == "deny" else ["RUN"])
                self.assertEqual(source.read_bytes(), b"// user edit\n" if event == "change" else original)

    def test_cancel_after_check_keeps_the_observation_without_releasing_source(self):
        cfg, _ = self.project("python", 20000)
        cancelled = threading.Event()
        saved = []

        def checkpoint(history):
            if history[-1]["role"] == "tool":
                saved.append(json.loads(history[-1]["content"]))
                cancelled.set()

        with closing(Tools(cfg, lambda _: True, cancelled)) as tools:
            provider = Mock()
            agent = Agent(cfg, provider, tools, lambda _: None, cancel_event=cancelled, checkpoint=checkpoint)
            with self.assertRaises(KeyboardInterrupt):
                agent.run("Diagnose")
            self.assertTrue(saved[0]["output_truncated"])
            self.assertNotIn("PRIVATE_MIDDLE", str(saved))
            provider.complete.assert_not_called()
            self.assertFalse(tools.read_versions.snapshot())
            self.assertFalse(agent._check_locations)
            self.assertIsNone(tools._check_output)
