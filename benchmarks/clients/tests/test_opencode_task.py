"""Drive the real OpenCode CLI using local HTTP fixtures. No provider key or shell."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "benchmarks/clients"))
import opencode_task
from test_pi_task import API, Task, call
from tests.test_glob_protocols import answer
from tests.test_native_protocols import backend


class OpenCodeTests(unittest.TestCase):
    def execute(self, replies, consent, *, verify=False, **options):
        captured, approvals = [], []
        decisions = iter(consent)

        def confirm(prompt):
            approvals.append(prompt)
            return next(decisions)

        def verify_result(result):
            return {"status": "passed" if result.get("returncode") == 0 else "failed"}

        with backend(API, replies, captured, stream=True) as url:
            config = dict(model="deepseek-flash-2", base_url=url, proxy="direct", api_key="fixture-private-token",
                          max_tokens=2048, max_steps=8, max_context_bytes=131072)
            report = opencode_task.run_case(Task.case, config | options, case_adapter=Task(), confirm=confirm,
                                            post_check=verify_result if verify else None)
        self.assertEqual(report["requests"]["request_bytes"], sum(r["bytes"] for r in captured))
        self.assertEqual(report["requests"]["attempts"], len(captured))
        self.assertTrue(report["verifier_intact"])
        for request in captured:
            self.assertEqual(request["path"], "/v1/chat/completions")
            self.assertEqual(request["headers"]["Authorization"], "Bearer fixture-private-token")
            body = request["body"]
            self.assertEqual(body["max_tokens"], 2048)
            self.assertEqual(body["model"], "deepseek-flash-2")
            self.assertTrue(body["stream"])
            self.assertEqual({t["function"]["name"] for t in body["tools"]}, opencode_task.TOOL_NAMES)
            for item in ("fixture-private-token", "sprig-task-bench-", str(ROOT), str(Path.home())):
                self.assertNotIn(item, json.dumps(body))
        for item in ("fixture-private-token", "demo.py", "value = 9", "test_demo.py"):
            self.assertNotIn(item, json.dumps(report))
        return report, captured, approvals

    def test_native_cli_operates_on_approved_fixture_and_no_extra_remote_turns(self):
        replies = [call("read", "repo_read", {"filePath": "/workspace/src/click/demo.py"}),
                   call("edit", "repo_edit", {"filePath": "src/click/demo.py", "oldString": "value = 8",
                                              "newString": "value = 9"}),
                   call("verify", "repo_run_check", {}), answer(API, True, text="done")]
        report, captured, approvals = self.execute(replies, [True, True, True], verify=True)
        self.assertEqual(report["outcome"], "session_ended")
        self.assertEqual(len(approvals), 3)
        self.assertIn("value = 9", approvals[0])
        self.assertEqual(len(captured), 4)
        self.assertTrue(report["request_usage"])
        self.assertLessEqual(report["local_only"].get("title", 0), 1)
        self.assertIn("value = 8", captured[1]["body"]["messages"][-1]["content"])
        self.assertTrue(report["acceptance_passed"])
        self.assertEqual(report["independent_post_check"]["status"], "passed")
        self.assertEqual(report["tools"], {"read": 1, "edit": 1, "run_check": 1})

    def test_two_nonoverlapping_edits_in_one_reply_each_require_approval(self):
        path = "src/click/demo.py"

        def edit(identity, old, new):
            return (identity, "repo_edit", {"filePath": path, "oldString": old, "newString": new})

        replies = [call("read", "repo_read", {"filePath": path}),
                   answer(API, True, calls=[edit("name", "value", "result"), edit("number", "8", "9")]),
                   answer(API, True, calls=[edit("restore", "result", "value")]),
                   call("verify", "repo_run_check", {}), answer(API, True, text="done")]
        report, captured, approvals = self.execute(replies, [True] * 5, verify=True)
        self.assertEqual(len(captured), 5)
        self.assertEqual([v.split()[0] for v in approvals], ["WRITE"] * 3 + ["RUN"] * 2)
        self.assertTrue(report["acceptance_passed"])
        self.assertEqual(report["independent_post_check"]["status"], "passed")

    def test_path_escape_test_mutation_and_user_refusal(self):
        replies = [call("escape", "repo_read", {"filePath": "../private/home"}),
                   call("test", "repo_read", {"filePath": "tests/test_demo.py"}),
                   call("tamper", "repo_write", {"filePath": "tests/test_demo.py", "content": "wrong"}),
                   call("read", "repo_read", {"filePath": "src/click/demo.py"}),
                   call("write", "repo_write", {"filePath": "src/click/demo.py", "content": "value = 9\n"}),
                   answer(API, True, text="stopped")]
        report, captured, approvals = self.execute(replies, [False, True], verify=True)
        self.assertEqual(report["outcome"], "session_ended")
        self.assertEqual(len(approvals), 2)
        self.assertEqual(report["approvals"]["rejected"], 1)
        self.assertEqual(report["independent_post_check"]["status"], "failed")
        self.assertEqual([r["success"] for r in report["operations"]], [False, True, False, True, False])
        self.assertFalse(report["acceptance_passed"])

    def test_length_stops_before_any_operation_and_reports_its_cause(self):
        raw = b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"length"}]}\n\ndata: [DONE]\n\n'
        report, captured, approvals = self.execute([raw], [])
        self.assertEqual(report["outcome"], "provider_error")
        measurement, = report["requests"]["measurements"]
        self.assertEqual((measurement["stream_error"], measurement["finish_reason"]), ("output_limit", "length"))
        self.assertFalse(report["operations"])
        self.assertFalse(approvals)

    def test_missing_initial_mcp_catalog_does_not_spend_a_model_turn(self):
        original = opencode_task.OpenCodeBroker.rpc
        launches = []

        def empty_first_catalog(broker, request):
            if request["method"] == "initialize":
                launches.append(broker.work)
            if request["method"] == "tools/list" and len(launches) == 1:
                return {"jsonrpc": "2.0", "id": request["id"], "result": {"tools": []}}
            return original(broker, request)

        with patch.object(opencode_task.OpenCodeBroker, "rpc", empty_first_catalog):
            report, captured, approvals = self.execute([answer(API, True, text="done")], [], max_steps=1)
        self.assertEqual(len(set(launches)), 2)
        self.assertEqual(report["outcome"], "session_ended")
        self.assertEqual(report["local_only"]["catalog_retry"], 1)
        self.assertEqual(len(captured), 1)
        self.assertFalse(report["operations"])
        self.assertFalse(approvals)

    def test_step_limit_precedes_another_provider_attempt(self):
        reply = call("read", "repo_read", {"filePath": "src/click/demo.py"})
        report, captured, approvals = self.execute([reply], [], max_steps=1)
        self.assertEqual(report["outcome"], "step_limit")
        self.assertEqual(len(captured), 1)
        self.assertFalse(approvals)
