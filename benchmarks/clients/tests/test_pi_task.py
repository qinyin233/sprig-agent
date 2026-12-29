"""Scripted HTTP replies drive the real pinned Pi SDK. No live provider or user files."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "benchmarks/clients"))
import pi_task
from tests.test_glob_protocols import answer
from tests.test_native_protocols import backend

API = "chat_completions"


def call(identity, name, args):
    return answer(API, True, calls=[(identity, name, args)])


class Task:
    case = {"id": "sdk-test", "category": "repository-bug", "language": "python",
            "task": "Update the number and run the fixed check."}
    files = {"src/click/demo.py": b"value = 8\n", "tests/test_demo.py": b"# do not edit\n"}
    metadata = {"protocol": 1}

    @staticmethod
    def bundle(parent, case):
        command = (sys.executable, "-I", "-B", "-c",
                   "from pathlib import Path; assert Path('src/click/demo.py').read_bytes()==b'value = 9\\n'")
        return command, "d" * 64, lambda: True


class PiTaskTests(unittest.TestCase):
    def execute(self, replies, consent, *, verify=False, **options):
        captured, approvals = [], []
        choices = iter(consent)

        def confirm(description):
            approvals.append(description)
            return next(choices)

        def score(result):
            return {"status": "passed" if result.get("returncode") == 0 else "failed"}

        with backend(API, replies, captured, stream=True) as url:
            config = dict(model="fixture-7", base_url=url, proxy="direct", api_key="private-test-sentinel",
                          max_tokens=2048, max_steps=8, max_context_bytes=131072)
            report = pi_task.run_case(Task.case, config | options, case_adapter=Task(), confirm=confirm,
                                      post_check=score if verify else None)
        self.assertEqual(report["requests"]["request_bytes"], sum(r["bytes"] for r in captured))
        self.assertEqual(report["requests"]["attempts"], len(captured))
        for request in captured:
            self.assertEqual(request["path"], "/v1/chat/completions")
            self.assertEqual(request["headers"]["Authorization"], "Bearer private-test-sentinel")
            body = request["body"]
            self.assertEqual(body["max_tokens"], 2048)
            self.assertEqual(body["model"], "fixture-7")
            self.assertTrue(body["stream"])
            self.assertNotIn("private-test-sentinel", json.dumps(body))
            self.assertNotIn(str(pi_task.MODULES), body["messages"][0]["content"])
        for item in ("private-test-sentinel", "value = 9", "src/click/demo.py", "test_demo.py"):
            self.assertNotIn(item, json.dumps(report))
        return report, captured, approvals

    def test_real_sdk_uses_native_edit_and_requires_three_fresh_approvals(self):
        replies = [call("list", "ls", {"path": "src"}),
                   call("search", "find", {"pattern": "**/demo.py"}),
                   call("grep", "grep", {"pattern": "value", "literal": True}),
                   call("open", "read", {"path": "src/click/demo.py"}),
                   call("replace", "edit", {"path": "src/click/demo.py", "edits": [
                       {"oldText": "value = 8", "newText": "value = 9"}]}),
                   call("verify", "run_check", {}), answer(API, True, text="Done")]
        report, captured, approvals = self.execute(replies, [True, True, True], verify=True)
        self.assertEqual(report["outcome"], "session_ended")
        self.assertTrue(report["verifier_intact"])
        self.assertEqual(report["independent_post_check"]["status"], "passed")
        self.assertTrue(report["client_check_passed"])
        self.assertIn("value = 9", approvals[0])
        self.assertEqual(len(approvals), 3)
        self.assertEqual(report["approvals"]["accepted"], 2)
        self.assertEqual(report["tools"]["edit"], 1)
        self.assertEqual(len(captured), 7)
        for item, expected in zip(captured[1:6], ("click", "demo.py", "value = 8", "value = 8", "replaced"), strict=True):
            self.assertIn(expected, item["body"]["messages"][-1]["content"])

    def test_no_shell_no_external_reads_no_test_changes_and_denied_edit_cannot_pass(self):
        replies = [call("escape", "read", {"path": "../private/auth.json"}),
                   call("test", "write", {"path": "tests/test_demo.py", "content": "wrong"}),
                   call("try", "write", {"path": "src/click/demo.py", "content": "value = 9\n"}),
                   call("again", "read", {"path": "src/click/demo.py"}), answer(API, True, text="Done")]
        report, captured, approvals = self.execute(replies, [False, True], verify=True)
        self.assertEqual(report["outcome"], "session_ended")
        self.assertNotIn("bash", {row["function"]["name"] for row in captured[0]["body"]["tools"]})
        self.assertEqual(len(approvals), 2)
        self.assertEqual(report["approvals"]["rejected"], 1)
        self.assertIn("value = 8", captured[-1]["body"]["messages"][-1]["content"])
        self.assertEqual(report["independent_post_check"]["status"], "failed")
        self.assertFalse(report["acceptance_passed"])

    def test_virtual_absolute_write_and_invalid_queue_paths(self):
        virtual = Path(Path(tempfile.gettempdir()).anchor) / "workspace"
        replies = [call("escape", "edit", {"path": "../private/auth.json", "edits": [
                       {"oldText": "1", "newText": "2"}]}),
                   call("missing", "write", {"path": "src/click/missing.py", "content": "wrong"}),
                   call("save", "write", {"path": str(virtual / "src/click/demo.py"), "content": "value = 9\n"}),
                   answer(API, True, text="Done")]
        report, captured, approvals = self.execute(replies, [True, True], verify=True)
        self.assertEqual(report["outcome"], "session_ended")
        self.assertEqual(report["operations"], [{"name": "write", "success": True}])
        self.assertEqual(len(approvals), 2)
        self.assertEqual(report["independent_post_check"]["status"], "passed")
        self.assertIn(virtual.as_posix(), captured[0]["body"]["messages"][0]["content"].splitlines())
        for row, expected in zip(captured[1:], ("Outside the benchmark workspace", "Not a fixture file",
                                                "Successfully wrote to src/click/demo.py"), strict=True):
            self.assertIn(expected, row["body"]["messages"][-1]["content"])

    def test_budget_stops_before_dispatch_and_failed_request_has_no_retry(self):
        cases = [
            ([call("open", "read", {"path": "src/click/demo.py"})], {"max_steps": 1}, "step_limit"),
            ([(503, b"unavailable")], {}, "provider_error"),
            ([call("many", "read", {"path": "src/click/demo.py"})], {"max_context_bytes": 16384}, "request_budget"),
        ]
        for replies, options, outcome in cases:
            with self.subTest(outcome=outcome), patch.dict(Task.files, {"src/click/demo.py": b"source_line = 123456789\n" * 1500}):
                report, captured, approvals = self.execute(replies, [], **options)
                self.assertEqual(report["outcome"], outcome)
                self.assertLessEqual(len(captured), 1)
                if outcome != "request_budget":
                    self.assertEqual(len(captured), 1)
                self.assertFalse(approvals)
