"""Bounded fixed-check history retains current evidence and every approval boundary."""
from contextlib import closing
import copy
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context, request_body, request_size
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import TOOL_SCHEMAS, Tools
from tests.test_named_reads import call
from tests.test_planning import replies
from tests.test_context_folding import projected_inspections
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


class FixedCheckContextTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.argv = [sys.executable, "-I", "-B", "check.py", "x" * 300]
        self.config = Config(self.root, "fixture", checks=(tuple(self.argv),), max_context_bytes=32768)

    def result(self, code=1, **overrides):
        return {"approved": True, "returncode": code, "output": "failure details " + "x" * 4000,
                "timed_out": False, "output_limited": False, **overrides}

    def append(self, history, identity, name, args, result):
        history.extend([call(identity, name, args),
            {"role": "tool", "tool_call_id": identity, "content": json.dumps(result)}])

    def history(self, newer=None, args=None, name="run"):
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "preserve all user constraints"}]
        self.append(history, "old", "run", {"argv": self.argv}, self.result())
        self.append(history, "new", name, {"argv": self.argv} if args is None else args,
                    self.result() if newer is None else newer)
        history.extend({"role": "user", "content": f"constraint {number}: do not delete"} for number in range(6))
        return history

    def compact(self, history, config=None):
        return prepare_context(config or self.config, history, TOOL_SCHEMAS, compact=True, force=True)

    def test_older_failure_keeps_status_and_refers_to_retained_newer_failure_without_rewriting_history(self):
        history = self.history(self.result(output="different latest failure " + "y" * 4000))
        original = copy.deepcopy(history)
        selected, report = self.compact(history)
        old = json.loads(selected[3]["content"])
        self.assertEqual((old["approved"], old["returncode"], old["check_ref"]), (True, 1, "new"))
        self.assertTrue(old["context_elided"])
        self.assertNotIn("output", old)
        marker = json.loads(selected[2]["tool_calls"][0]["function"]["arguments"])
        self.assertTrue(marker["context_elided"])
        self.assertIn("not runnable", marker["note"])
        self.assertNotIn("argv", marker)
        self.assertEqual(selected[4:6], history[4:6])
        self.assertEqual(selected[-6:], history[-6:])
        self.assertEqual(history, original)
        self.assertEqual(validate_history(selected), selected)
        self.assertEqual(report["after_bytes"], request_size(self.config, selected, TOOL_SCHEMAS))

    def test_latest_success_keeps_its_status_and_existing_output_policy_while_prior_failure_stays_a_failure(self):
        history = self.history(self.result(0, output="passed " + "p" * 4000))
        selected, _ = self.compact(history)
        current = json.loads(selected[5]["content"])
        self.assertEqual((current["returncode"], current["approved"]), (0, True))
        self.assertTrue(current["context_elided"])
        self.assertNotIn("output", current)
        self.assertEqual(json.loads(selected[3]["content"])["returncode"], 1)
        disabled, _ = prepare_context(self.config, history, TOOL_SCHEMAS, compact=False)
        self.assertEqual(disabled, history)

    def test_refused_incomplete_or_malformed_newer_checks_never_supersede_a_completed_observation(self):
        cases = [self.result(approved=False), self.result(timed_out=True), self.result(output_limited=True),
            self.result(cancelled=True), self.result(skipped=True), self.result(interrupted=True),
            self.result(outcome="unknown"), self.result(returncode=-9), self.result(returncode=True),
            self.result(error="failure"), self.result(output={"unknown": True}), self.result(approved=None),
            self.result(timed_out=0), self.result(context_elided=True)]
        for newer in cases:
            with self.subTest(newer=list(newer)):
                history = self.history(newer)
                selected, _ = self.compact(history)
                self.assertEqual(selected[2:4], history[2:4])
                if newer.get("approved") is False or newer.get("timed_out") or "error" in newer:
                    self.assertEqual(selected[5], history[5])

    def test_only_the_exact_configured_default_cwd_argv_qualifies_not_a_prefix_or_extra_arguments(self):
        variants = [{"argv": self.argv[:-1]}, {"argv": self.argv, "cwd": "."},
                    {"argv": self.argv, "timeout": 5}, {"argv": "not an argv"},
                    {"argv": [True]}, {"argv": self.argv, "extra": "not allowed"}]
        for args in variants:
            history = self.history(args=args)
            selected, _ = self.compact(history)
            self.assertEqual(selected[2:4], history[2:4])
        history = self.history(name="read_file")
        selected, _ = self.compact(history)
        self.assertEqual(selected[2:4], history[2:4])
        selected, _ = self.compact(self.history(), replace(self.config, checks=()))
        self.assertIn("output", json.loads(selected[3]["content"]))

    def test_duplicate_ids_cannot_hide_results_or_qualify_as_a_newer_observation(self):
        history = self.history(self.result(0))
        history[4]["tool_calls"][0]["id"] = "old"
        history[5]["tool_call_id"] = "old"
        selected, _ = self.compact(history)
        self.assertEqual(selected, history)

    def test_discarded_read_body_drops_provenance_and_line_metadata_but_keeps_coverage_and_recent_reads(self):
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "task"}]
        read = {"path": "file.py", "content": "value = 1\n" * 1000, "sha256": "a" * 64,
                "read_id": "r0123456789ab-1", "offset": 1, "end_line": 1000, "total_lines": 2000,
                "next_offset": 1001, "line_numbers": True, "range_complete": True,
                "truncated": True, "line_truncated": False}
        for number in range(5):
            self.append(history, str(number), "read_file", {"path": "file.py", "offset": 1, "limit": 1000}, read)
        selected, _ = self.compact(history)
        old = projected_inspections(selected)["0"][2]
        self.assertTrue(old["context_elided"] and old["range_complete"] and old["truncated"])
        self.assertFalse(old["line_truncated"])
        for field in ("content", "sha256", "read_id", "offset", "end_line", "total_lines", "next_offset", "line_numbers", "path"):
            self.assertNotIn(field, old)
        self.assertEqual(projected_inspections(selected)["0"][1], json.loads(history[2]["tool_calls"][0]["function"]["arguments"]))
        self.assertEqual(selected[-6:], history[-6:])
        history[3]["content"] = json.dumps({**read, "path": "different.py"})
        selected, _ = self.compact(history)
        self.assertIn("read_id", projected_inspections(selected)["0"][2])

    def test_redaction_and_json_escaping_use_the_actual_wire_size_while_original_history_stays_intact(self):
        secret = "dummy-credential-value"
        history = self.history(self.result(output=('中文🙂 "\\\t ' + secret + "\n") * 60))
        original = copy.deepcopy(history)
        config = replace(self.config, api_key=secret)
        selected, report = self.compact(history, config)
        wire = request_body(config, selected, TOOL_SCHEMAS)
        self.assertEqual(report["after_bytes"], len(wire))
        self.assertNotIn(secret.encode(), wire)
        self.assertIn(b"REDACTED", wire)
        self.assertEqual(history, original)

    def test_protected_large_reads_and_unconfigured_runs_do_not_decode_their_bodies_to_find_checks(self):
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "task"}]
        self.append(history, "read", "read_file", {"path": "large.txt"}, {"content": "x" * 10000})
        self.append(history, "other", "run", {"argv": ["unconfigured"]}, self.result(output="y" * 10000))
        bodies = {m["content"] for m in history if m["role"] == "tool"}
        decode = json.loads
        def bounded(value, *args, **kwargs):
            self.assertNotIn(value, bodies, "protected body was unnecessarily decoded")
            return decode(value, *args, **kwargs)
        for checks in ((), self.config.checks):
            with patch("sprig_agent.context.json.loads", side_effect=bounded):
                selected, _ = self.compact(history, replace(self.config, checks=checks))
            self.assertEqual(selected, history)

    def test_actual_http_uses_the_newest_check_without_replaying_history_or_bypassing_approval(self):
        workspace = self.root / "workspace"
        workspace.mkdir()
        (workspace / "state.txt").write_text("0")
        (workspace / "notes.txt").write_text("notes\n" * 300)
        checker = self.root / "check.py"
        counter = self.root / "counter.txt"
        checker.write_text("from pathlib import Path\nimport sys\np=Path(" + repr(str(counter)) + ")\n"
            "p.write_text(str(int(p.read_text())+1) if p.exists() else '1')\n"
            "ok=Path('state.txt').read_text()=='1'\nprint('passed' if ok else 'FAIL fixture '+('x'*4000))\nsys.exit(0 if ok else 1)\n")
        argv = (sys.executable, "-I", "-B", str(checker))
        approve = Mock(return_value=True)
        config = Config(workspace, "fixture", checks=(argv,), check_before_task=True, check_after_edit=True,
                        compact_context=True, context_trigger_ratio=0, max_output=6000, max_steps=2)
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "Set state to 1, preserve all files"}]
        with closing(Tools(config, approve)) as tools:
            self.append(history, "old", "run", {"argv": list(argv)}, tools.run(list(argv)))
            for number in range(4):
                args = {"path": "notes.txt", "offset": 1, "limit": 50}
                self.append(history, "read-" + str(number), "read_file", args, tools.execute("read_file", args))
        original = copy.deepcopy(history)
        captured = []
        def propose(payload):
            old = next(m for m in payload["messages"] if m.get("tool_call_id") == "old")
            result = json.loads(old["content"])
            self.assertTrue(result["context_elided"])
            self.assertEqual(result["returncode"], 1)
            current = next(m for m in payload["messages"] if m.get("tool_call_id") == result["check_ref"])
            self.assertIn("FAIL fixture", json.loads(current["content"])["output"])
            return call("edit", "edit_file", {"path": "state.txt", "old": "0", "new": "1"})
        with replies([propose, {"role": "assistant", "content": "Updated and checked"}], captured) as url:
            config = replace(config, base_url=url, proxy="direct")
            with closing(Tools(config, approve)) as tools:
                result, complete = Agent(config, Provider(config), tools, lambda _: None).run(messages=history)
        self.assertTrue(complete)
        self.assertEqual(len(captured), 2)
        self.assertEqual(counter.read_text(), "4")  # old, baseline, after edit, independent final
        self.assertEqual(approve.call_count, 5)  # four commands and one edit, each fresh
        self.assertEqual(result[3], original[3])
        self.assertEqual((workspace / "state.txt").read_text(), "1")

    def test_verbose_fixed_failure_reaches_repair_and_independent_acceptance_near_budget(self):
        target = self.root / "state.txt"
        progress = '中文 "路径\\文件" '
        (self.root / "check.py").write_text(
            "from pathlib import Path\n"
            "if Path('state.txt').read_text() != '2':\n"
            f"    print('开始 ' + {progress!r} * 1800)\n"
            "    print('AssertionError: state must equal 2')\n"
            "    raise SystemExit(1)\n"
            "print('PASS state is 2')\n", encoding="utf-8")
        for protocol in ("chat_completions", "messages", "responses"):
            for streamed in (False, True):
                with self.subTest(protocol=protocol, stream=streamed):
                    target.write_text("0", encoding="utf-8")
                    captured, approvals = [], []

                    def edit(identity, before, after):
                        return answer(protocol, streamed, calls=[(identity, "edit_file", {
                            "path": "state.txt", "old": before, "new": after,
                        })])

                    def repair(data):
                        failure = next(row for row in values(data) if row.get("returncode") == 1)
                        self.assertTrue(failure["approved"])
                        self.assertTrue(failure["output_context_truncated"])
                        self.assertIn("AssertionError: state must equal 2", failure["output"])
                        self.assertFalse(failure["timed_out"] or failure["output_limited"])
                        return edit("repair", "1", "2")

                    with backend(protocol, [edit("edit", "0", "1"), repair, answer(protocol, streamed, text="Done")],
                                 captured, stream=streamed) as url:
                        config = replace(self.config, base_url=url, wire_api=protocol, stream=streamed, proxy="direct",
                                         checks=((sys.executable, "-I", "-B", "-X", "utf8", "check.py"),),
                                         compact_context=True, check_after_edit=True, max_steps=3,
                                         check_history_format="observations" if streamed else "tool_calls",
                                         max_output=8192, max_context_bytes=20000)
                        with closing(Tools(config, lambda prompt: approvals.append(prompt) or True)) as tools:
                            history, complete = Agent(config, Provider(config), tools, lambda _: None).run("Fix state. " + "A" * 8200)
                    self.assertTrue(complete)
                    self.assertEqual(len(captured), 3)
                    self.assertTrue(all(request["bytes"] <= config.max_context_bytes for request in captured))
                    self.assertEqual(len(approvals), 5)
                    self.assertEqual(target.read_text(encoding="utf-8"), "2")
                    self.assertTrue(any(row.get("sprig_check") == "acceptance" for row in history))
                    original = next(json.loads(row["content"]) for row in history if row["role"] == "tool"
                                    and json.loads(row["content"]).get("returncode") == 1)
                    self.assertNotIn("output_context_truncated", original)
                    self.assertGreater(len(original["output"].encode()), 7500)

    def test_request_fits_multiple_fixed_diagnostics_and_preserves_other_failures(self):
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "preserve my task"}]
        checks = (tuple(self.argv), (sys.executable, "verify_other.py"))
        fixed_ids = ["sprig-edit-check-" + char * 32 for char in "ab"]
        for index, (identity, argv) in enumerate(zip(fixed_ids, checks), 1):
            self.append(history, identity, "run", {"argv": list(argv)},
                        self.result(output='progress "路径\\文件"\r\n' * 600 + f"\nFAILURE {index}\n"))
            history[-2]["sprig_check"] = "edit-check"
        self.append(history, "model-run", "run", {"argv": list(checks[0])}, self.result(output="ordinary " * 70))
        self.append(history, "sprig-edit-check-" + "c" * 32, "run", {"argv": list(checks[0])},
                    {**self.result(output="uncertain " * 70), "output_limited": True})
        history[-2]["sprig_check"] = "edit-check"
        saved = copy.deepcopy(history)
        config = replace(self.config, checks=checks, max_context_bytes=6000, context_keep_recent_messages=48)
        selected, report = prepare_context(config, history, [], compact=True)
        self.assertTrue(report["within_budget"])
        self.assertEqual(report["after_bytes"], len(request_body(config, selected, [])))
        self.assertEqual([row["tool_call_id"] for row in report["changes"]], fixed_ids)
        for index, message in enumerate((selected[3], selected[5]), 1):
            result = json.loads(message["content"])
            self.assertTrue(result["output_context_truncated"])
            self.assertEqual(result["returncode"], 1)
            self.assertTrue(result["output"].endswith(f"FAILURE {index}\n"))
        self.assertEqual(selected[-4:], saved[-4:])
        self.assertEqual(history, saved)
        uncompressed, unchanged = prepare_context(config, history, [], compact=False)
        self.assertEqual(uncompressed, saved)
        self.assertFalse(unchanged["within_budget"])

    def test_numbered_check_in_a_tool_batch_fits_without_changing_the_saved_failure(self):
        path = "fixture.txt"
        check = call("chosen", "run_check", {"index": 1})
        check["tool_calls"].insert(0, call("read", "read_file", {"path": path})["tool_calls"][0])
        long_output = 'progress "路径\\文件"\r\n' * 600 + "FIXTURE CHECK FAILURE\n"
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "Inspect the failure"},
                   check, {"role": "tool", "tool_call_id": "read", "content": json.dumps({"path": path})},
                   {"role": "tool", "tool_call_id": "chosen", "content": json.dumps(
                       self.result(check=1, overall_acceptance=False, output=long_output))}]
        original = copy.deepcopy(history)
        config = replace(self.config, max_context_bytes=6000, context_keep_recent_messages=48)
        selected, report = prepare_context(config, history, [], compact=True)
        self.assertTrue(report["within_budget"])
        self.assertEqual(report["after_bytes"], len(request_body(config, selected, [])))
        self.assertEqual([row["tool_call_id"] for row in report["changes"]], ["chosen"])
        observed = json.loads(selected[-1]["content"])
        self.assertEqual((observed["check"], observed["returncode"], observed["overall_acceptance"]), (1, 1, False))
        self.assertTrue(observed["output_context_truncated"])
        self.assertTrue(observed["output"].endswith("FIXTURE CHECK FAILURE\n"))
        self.assertEqual(history, original)


if __name__ == "__main__":
    unittest.main()
