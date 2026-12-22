"""Fit logged command previews without changing outcomes, approval or session history."""

from contextlib import closing
import copy
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context, request_body
from sprig_agent.provider import Provider
from sprig_agent.tools import Tools
from tests.test_call_windows import QUERY, edits, seed
from tests.test_command_reads import probe, replacements
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import offered, tool_result
from tests.test_native_protocols import backend
from tests.test_read_versions import model_call


PROTOCOLS = ("chat_completions", "messages", "responses")
VERBOSE = probe("import sys; noise = '行\\t\\\\\"\\n' * 9500; "
                "sys.stdout.buffer.write(('BEGIN\\n' + noise + 'keyword=' + 'label\\n' + noise + 'FAIL keyword\\n').encode()); "
                "sys.exit(1)")


class CommandPreviewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.config = Config(self.root, "fixture", proxy="direct", max_context_bytes=16384,
                             max_steps=4, api_key="private-preview-fixture")
        seed(self.root)

    def test_recover_middle_of_log_after_nonzero_exit_then_edit_and_verify(self):
        check = tuple(probe("import sys; sys.path.insert(0,'.'); import client; assert client.value == 'ok'")["argv"])
        for protocol, stream in product(PROTOCOLS, (False, True)):
            seed(self.root)
            approvals, captured = [], []

            def find(body):
                result = next(item for item in values(body) if "output_context_truncated" in item)
                self.assertTrue(result["output_context_truncated"] and result["output_truncated"])
                self.assertTrue(result["output"].startswith("BEGIN\n"))
                self.assertTrue(result["output"].endswith("FAIL keyword\n"))
                self.assertNotIn("keyword=label", result["output"])
                self.assertEqual(result["returncode"], 1)
                self.assertFalse(result["output_limited"] or result["timed_out"])
                self.assertIn("read_log", offered(body))
                return answer(protocol, stream, calls=[("lookup", "read_log",
                                                         {"log_id": result["log"]["log_id"], "query": "keyword="})])

            def fix(body):
                page = next(row for row in values(body) if "match_offset" in row)
                self.assertTrue(page["historical"] and page["not_current_evidence"])
                self.assertTrue(page["text"].startswith("keyword=label\n"))
                self.assertIn("patch_files", offered(body))
                files = edits({"files": replacements(body)})
                return answer(protocol, stream, calls=[("fix", "patch_files", {"files": files})])

            replies = [answer(protocol, stream, calls=[("map", "project_map", QUERY)]),
                       answer(protocol, stream, calls=[("verbose", "run", VERBOSE)]), find, fix]
            with self.subTest(protocol=protocol, stream=stream), backend(protocol, replies, captured, stream=stream) as url:
                config = replace(self.config, wire_api=protocol, stream=stream, base_url=url, checks=(check,))
                with closing(Tools(config, lambda prompt: approvals.append(prompt.split()[0]) or True)) as tools:
                    agent = Agent(config, Provider(config), tools, lambda _: None)
                    history, done = agent.run("Check and repair the load keyword")
                self.assertTrue(done)
                self.assertEqual(len(captured), 4)
                self.assertLessEqual(max(row["bytes"] for row in captured), config.max_context_bytes)
                saved = tool_result(history, "verbose")
                self.assertNotIn("output_context_truncated", saved)
                self.assertGreater(len(saved["output"].encode()), 15500)
                self.assertTrue(saved["output_truncated"])
                self.assertGreater(saved["output_bytes"], 100000)
                self.assertEqual(tool_result(history, "fix")["changed_files"], 2)
                self.assertEqual(approvals, ["RUN", "WRITE", "WRITE", "RUN"])
                self.assertEqual(history[-2]["sprig_check"], "acceptance")
                self.assertEqual(tool_result(history, history[-1]["tool_call_id"])["returncode"], 0)

    def history(self, **overrides):
        output = 'first\n' + '测试"\\\n' * 2000 + 'last\n'
        result = {"approved": True, "returncode": 1, "timed_out": False, "output_limited": False,
                  "output": output, "output_bytes": 32100, "output_omitted_bytes": 12000,
                  "output_truncated": True, "log": {"log_id": "a" * 32, "saved": True}}
        return [{"role": "system", "content": "system"}, {"role": "user", "content": "Test"},
                model_call("probe", "run", probe()), {"role": "tool", "tool_call_id": "probe",
                "content": json.dumps({**result, **overrides}, ensure_ascii=False)}]

    def test_exact_boundary_then_one_byte_over_preserves_original_and_all_outcome_fields(self):
        rows = self.history(returncode=-1, output_limited=True)
        saved = copy.deepcopy(rows)
        for protocol in PROTOCOLS:
            with self.subTest(protocol=protocol):
                config = replace(self.config, wire_api=protocol)
                size = len(request_body(config, rows, []))
                self.assertEqual(prepare_context(replace(config, max_context_bytes=size), rows, [])[0], rows)
                config = replace(config, max_context_bytes=size - 1)
                projected, report = prepare_context(config, rows, [])
                self.assertTrue(report["within_budget"])
                self.assertFalse(report["compaction_triggered"])
                self.assertEqual(report["after_bytes"], len(request_body(config, projected, [])))
                self.assertEqual([c["operation"] for c in report["changes"]], ["fit_command_preview"])
                clipped = tool_result(projected, "probe")
                self.assertTrue(clipped.pop("output_context_truncated"))
                original = tool_result(rows, "probe")
                self.assertNotEqual(clipped.pop("output"), original.pop("output"))
                self.assertEqual(clipped, original)
                self.assertEqual(rows, saved)

    def test_no_shortening_unlogged_full_ambiguous_refused_or_previous_task_observations(self):
        for override in ({"approved": False}, {"output_truncated": False}, {"log": {"saved": False}},
                         {"log": {"saved": True, "log_id": "../path"}}, {"error": "unknown"},
                         {"outcome": "uncertain"}, {"cancelled": True}, {"output_omitted_bytes": 0}):
            with self.subTest(override=override):
                rows = self.history(**override)
                projected, report = prepare_context(self.config, rows, [], compact=True)
                self.assertFalse(report["within_budget"])
                self.assertEqual(projected, rows)
        rows = self.history()
        for candidate in (rows + rows[2:], rows + [{"role": "user", "content": "Another task"}],
                          rows[:2] + [model_call("probe", "run", {**probe(), "background": True}), rows[-1]],
                          rows[:1] + [{"role": "user", "content": "x" * 19000}] + rows[2:]):
            projected, report = prepare_context(self.config, candidate, [])
            self.assertFalse(report["within_budget"])
            self.assertEqual(projected, candidate)
        disabled = replace(self.config, disabled_tools=("read_log",))
        self.assertEqual(prepare_context(disabled, rows, [])[0], rows)

    def test_two_long_previews_share_budget_with_fixed_check_only_when_compaction_enabled(self):
        config = replace(self.config, checks=(tuple(VERBOSE["argv"]),))
        rows = self.history()
        second = self.history(timed_out=True, returncode=-1, log={"storage": "memory", "log_id": "b" * 32})
        rows[2]["tool_calls"].extend(model_call("second", "run", probe())["tool_calls"])
        rows.append({**second[-1], "tool_call_id": "second"})
        failure = {"approved": True, "check": 1, "overall_acceptance": False, "returncode": 1,
                   "output": "details\n" * 3000 + "FAIL fixed check"}
        rows.extend([model_call("check", "run_check", {"index": 1}),
                     {"role": "tool", "tool_call_id": "check", "content": json.dumps(failure)}])
        before = copy.deepcopy(rows)
        selected, report = prepare_context(config, rows, [])
        self.assertFalse(report["within_budget"])
        self.assertEqual(selected, before)
        selected, report = prepare_context(config, rows, [], compact=True)
        self.assertTrue(report["within_budget"])
        self.assertEqual(report["after_bytes"], len(request_body(config, selected, [])))
        self.assertEqual([c["operation"] for c in report["changes"]],
                         ["fit_command_preview", "fit_command_preview", "fit_fixed_check_output"])
        self.assertTrue(tool_result(selected, "second")["timed_out"])
        self.assertEqual(tool_result(selected, "second")["log"]["log_id"], "b" * 32)
        self.assertTrue(tool_result(selected, "check")["output"].endswith("FAIL fixed check"))
        self.assertEqual(rows, before)

    def test_expired_memory_log_never_returns_another_commands_text(self):
        with closing(Tools(self.config, lambda _: True)) as tools:
            result = tools.execute("run", VERBOSE)
            identity = result["log"]["log_id"]
            rows = self.history(**result)
            tools.logs.reset_memory()
            agent = Agent(self.config, None, tools, self.fail)
            projected, report = agent.project_context(rows)
            self.assertTrue(report["within_budget"])
            self.assertEqual(tool_result(projected, "probe")["log"], result["log"])
            self.assertNotIn("read_log", offered({"tools": agent._request_schemas(projected, report)}))
            other = tools.execute("run", probe("print('replacement-log' * 3000)"))
            self.assertNotEqual(other["log"]["log_id"], identity)
            failed = tools.execute("read_log", {"log_id": identity})
            self.assertIn("unavailable", failed["error"])
            self.assertNotIn("replacement-log", json.dumps(failed))
