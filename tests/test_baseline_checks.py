"""Fresh baseline commands precede HTTP, never replace final independent checks."""

import copy
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context
from sprig_agent.provider import Provider
from sprig_agent.session import SessionError, SessionStore, validate_history
from sprig_agent.tools import Tools
from tests.test_configuration_profiles import backend
from tests.test_mcp_stdio import wire
from tests.test_named_reads import call
from tests.test_native_protocols import backend as protocol_backend
from tests.test_tui import response


class BaselineChecksTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name)
        self.root = self.parent / "workspace"
        self.root.mkdir()
        self.check = (sys.executable, "-I", "-B", "-c", "print('BASELINE_OBSERVED')")
        self.config = Config(self.root, "fixture", checks=(self.check,), check_before_task=True, max_steps=3)
        self.saved, self.prompts = [], []

    def make_agent(self, tools, provider=None):
        provider = provider or Mock()
        provider.complete.return_value = {"role": "assistant", "content": "Done"}
        return Agent(self.config, provider, tools, lambda _: None,
                     lambda history: self.saved.append(copy.deepcopy(history))), provider

    def test_real_http_receives_fresh_results_and_baseline_pass_never_skips_final_check(self):
        captured = []
        reply = {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "Done"}}]}
        with backend(reply, captured) as url:
            config = replace(self.config, base_url=url, proxy="direct")
            def approve(description):
                if not self.prompts:
                    self.assertEqual(captured, [])
                else:
                    self.assertEqual(len(captured), 1)
                self.assertTrue(self.saved[-1][-1].get("tool_calls"))
                self.prompts.append(description)
                return True
            tools = Tools(config, approve)
            try:
                agent = Agent(config, Provider(config), tools, lambda _: None,
                              lambda history: self.saved.append(copy.deepcopy(history)))
                history, complete = agent.run("Inspect the project and verify the configured check")
            finally:
                tools.close()
        self.assertTrue(complete)
        self.assertEqual(agent.baseline_status, "passed")
        self.assertEqual(len(self.prompts), 2)
        sent = captured[0][3]["messages"]
        self.assertIn("BASELINE_OBSERVED", json.dumps(sent))
        self.assertIn("A baseline pass does not prove", sent[0]["content"])
        self.assertTrue(any(m.get("tool_call_id", "").startswith("sprig-baseline-") for m in sent))
        self.assertTrue(history[-1]["tool_call_id"].startswith("sprig-check-"))
        self.assertEqual(validate_history(history), history)

    def test_actual_baseline_failure_guides_edit_then_final_check_verifies_repair(self):
        path = self.root / "value.txt"
        path.write_text("bad", encoding="utf-8")
        self.config = replace(self.config, checks=((sys.executable, "-I", "-B", "-c",
            "from pathlib import Path;assert Path('value.txt').read_text()=='good','BASELINE_FAILURE'"),))
        tools = Tools(self.config, lambda description: self.prompts.append(description) or True)
        self.addCleanup(tools.close)
        provider = Mock()
        def respond(messages, schemas):
            if provider.complete.call_count == 1:
                results = [json.loads(m["content"]) for m in messages if m.get("role") == "tool"]
                self.assertNotEqual(results[-1]["returncode"], 0)
                self.assertIn("BASELINE_FAILURE", results[-1]["output"])
                return {"role": "assistant", "content": None, "tool_calls": [{"id": "fix", "type": "function",
                    "function": {"name": "edit_file", "arguments": json.dumps({"path": "value.txt", "old": "bad", "new": "good"})}}]}
            return {"role": "assistant", "content": "Done"}
        provider.complete.side_effect = respond
        agent, _ = self.make_agent(tools, provider)
        history, complete = agent.run("Repair the failing behavior")
        self.assertTrue(complete)
        self.assertEqual(agent.baseline_status, "failed")
        self.assertEqual(path.read_text(encoding="utf-8"), "good")
        self.assertEqual(provider.complete.call_count, 2)
        self.assertEqual(len(self.prompts), 3)
        self.assertEqual(json.loads(history[-1]["content"])["returncode"], 0)

    def test_model_check_selects_exact_configured_argv_and_keeps_fresh_final_acceptance(self):
        second = (*self.check[:-1], "print('SECOND_RESULT')")
        for protocol in ("chat_completions", "messages", "responses"):
            captured, approvals = [], []
            replies = [wire(protocol, call("check", "run_check", {"index": 2})), wire(protocol, response())]
            with self.subTest(protocol=protocol), protocol_backend(protocol, replies, captured,
                    stream=protocol != "chat_completions") as url:
                config = replace(self.config, base_url=url, proxy="direct", checks=(self.check, second),
                                 check_before_task=False, wire_api=protocol, stream=True)
                def approve(description):
                    line = next(line for line in description.splitlines() if line.startswith("argv: "))
                    approvals.append((len(captured), tuple(json.loads(line.removeprefix("argv: ")))))
                    return True
                tools = Tools(config, approve)
                try:
                    history, passed = Agent(config, Provider(config), tools, lambda _: None).run("Run the second check")
                finally:
                    tools.close()
            self.assertTrue(passed)
            self.assertEqual(approvals, [(1, second), (2, self.check), (2, second)])
            self.assertIn('"run_check"', json.dumps(captured[0]["body"]["tools"]))
            first = next(m for m in history if m.get("tool_call_id") == "check")
            chosen = json.loads(first["content"])
            self.assertEqual((chosen["check"], chosen["overall_acceptance"], chosen["returncode"]), (2, False, 0))
            self.assertIn("SECOND_RESULT", chosen["output"])
            self.assertIn("SECOND_RESULT", json.dumps(captured[1]["body"]))
            self.assertTrue(history[-1]["tool_call_id"].startswith("sprig-check-"))
            self.assertEqual(validate_history(history), history)

    def test_check_invocations_stay_local_across_all_wire_protocols(self):
        script = self.parent / "private-check-路径 (1).py"
        script.write_text("import sys\nfrom pathlib import Path\nsys.stdout.reconfigure(errors='replace')\n"
                          "print('CHECK_DIAGNOSTIC', __file__, flush=True)\n"
                          "print(Path(__file__).as_uri(), flush=True)\n"
                          "sys.stdout.buffer.write(('UTF-8 ' + __file__ + '\\n').encode('utf-8'))\n", encoding="utf-8")
        argv = (sys.executable, "-I", "-B", str(script), "FIXED_LOCAL_ARGUMENT")
        for protocol in ("chat_completions", "messages", "responses"):
            for format in ("tool_calls", "observations"):
                captured, approvals = [], []
                replies = [wire(protocol, call("mid-check", "run_check", {"index": 1})), wire(protocol, response())]
                with self.subTest(protocol=protocol, format=format), protocol_backend(protocol, replies, captured,
                        stream=protocol != "chat_completions") as url:
                    config = replace(self.config, base_url=url, proxy="direct", checks=(argv,), wire_api=protocol,
                                     check_history_format=format, stream=True)
                    tools = Tools(config, lambda detail: approvals.append(detail) or True)
                    try:
                        history, passed = Agent(config, Provider(config), tools, lambda _: None).run("Check this workspace")
                    finally:
                        tools.close()
                self.assertTrue(passed)
                self.assertEqual(len(approvals), 3)
                self.assertTrue(all("FIXED_LOCAL_ARGUMENT" in prompt for prompt in approvals))
                self.assertIn("private-check-", json.dumps(history))
                self.assertIn("FIXED_LOCAL_ARGUMENT", json.dumps(history))
                for record in captured:
                    wire_body = json.dumps(record["body"])
                    self.assertIn("Application fixed-check observation (baseline, check 1)", wire_body)
                    self.assertIn("CHECK_DIAGNOSTIC", wire_body)
                    self.assertIn("[check path]", wire_body)
                    self.assertNotIn("private-check-", wire_body)
                    self.assertNotIn("FIXED_LOCAL_ARGUMENT", wire_body)
                self.assertEqual(validate_history(history), history)

    def test_model_check_rejects_overrides_unavailable_and_denied_requests(self):
        def decline(description):
            self.prompts.append(description)
            return False
        tools = Tools(self.config, decline)
        self.addCleanup(tools.close)
        for args in ({"index": True}, {"index": 0}, {"index": 2}, {"index": 1, "argv": ["untrusted"]},
                     {"index": 1, "cwd": ".."}, {"index": 1, "timeout": 100}, {}):
            with self.subTest(args=args):
                self.assertIn("error", tools.execute("run_check", args))
        self.assertEqual(self.prompts, [])
        self.assertEqual(tools.execute("run_check", {"index": 1}),
                         {"check": 1, "overall_acceptance": False, "approved": False})
        self.assertEqual(len(self.prompts), 1)
        for config in (replace(self.config, disabled_tools=("run_check",)),
                       replace(self.config, check_before_task=False, checks=()),
                       replace(self.config, check_before_task=False, checks=(), read_only=True)):
            unavailable = Tools(config, decline)
            self.addCleanup(unavailable.close)
            agent = Agent(config, Mock(), unavailable, lambda _: None)
            history = agent._request_messages([{"role": "system", "content": agent._prompt()},
                                               {"role": "user", "content": "Check"}], 1)
            projected, report = prepare_context(config, history, agent.schemas)
            self.assertNotIn("run_check", [tool["function"]["name"]
                                           for tool in agent._request_schemas(projected, report)])
            self.assertIn("error", unavailable.execute("run_check", {"index": 1}))
        self.assertEqual(len(self.prompts), 1)

    def test_model_cannot_run_check_that_did_not_fit_its_request(self):
        tools = Tools(self.config, lambda description: self.prompts.append(description) or True)
        self.addCleanup(tools.close)
        agent = Agent(self.config, Mock(), tools, lambda _: None)
        request = [{"role": "system", "content": "fixture"}]
        projected, report = prepare_context(self.config, request, agent.schemas)
        report["budget_bytes"] = report["after_bytes"]
        agent._offered_schemas = agent._request_schemas(projected, report)
        self.assertIn("error", agent._execute_model_tool("run_check", {"index": 1}))
        self.assertEqual(self.prompts, [])

    def test_model_check_preserves_only_revalidated_reads(self):
        for name in ("unchanged.txt", "changed.txt"):
            (self.root / name).write_text("before\n", encoding="utf-8")
        argv = (*self.check[:-1], "from pathlib import Path;Path('changed.txt').write_text('after');raise SystemExit(1)")
        config = replace(self.config, checks=(argv,))
        tools = Tools(config, lambda _: True)
        self.addCleanup(tools.close)
        reads = {name: tools.execute("read_file", {"path": name})["read_id"]
                 for name in ("unchanged.txt", "changed.txt")}
        result = tools.execute("run_check", {"index": 1})
        self.assertEqual(result["returncode"], 1)
        verified = dict(tools.read_versions.snapshot())
        self.assertIn(reads["unchanged.txt"], verified)
        self.assertNotIn(reads["changed.txt"], verified)

    def test_rejected_incomplete_timed_out_and_invalid_checks_never_contact_model(self):
        outcomes = [({"approved": False}, "blocked"), ({"error": "missing executable"}, "incomplete"),
                    ({"approved": True, "returncode": 0, "timed_out": True}, "incomplete"),
                    ({"approved": True, "returncode": 0, "output_limited": True}, "incomplete"),
                    ({"approved": True, "returncode": True}, "incomplete"),
                    ({"approved": True, "returncode": -9}, "incomplete")]
        for result, expected in outcomes:
            with self.subTest(result=result):
                tools = Mock()
                tools.execute.return_value = result
                agent, provider = self.make_agent(tools)
                history, complete = agent.run("Task")
                self.assertFalse(complete)
                self.assertEqual(agent.baseline_status, expected)
                provider.complete.assert_not_called()
                self.assertEqual(validate_history(history), history)

    def test_cancel_and_failed_checkpoint_prevent_model_and_pending_calls_are_not_replayed(self):
        tools = Mock()
        tools.execute.side_effect = KeyboardInterrupt()
        agent, provider = self.make_agent(tools)
        with self.assertRaises(KeyboardInterrupt):
            agent.run("Task")
        self.assertEqual(agent.baseline_status, "cancelled")
        restored = validate_history(self.saved[-1])
        self.assertIn("NOT replayed", restored[-1]["content"])
        provider.complete.assert_not_called()
        tools.execute.assert_called_once()
        agent, provider = self.make_agent(Mock())
        def fail(history):
            if history[-1].get("tool_calls"):
                raise OSError("disk full")
        agent.checkpoint = fail
        with self.assertRaises(OSError):
            agent.run("Task")
        agent.tools.execute.assert_not_called()
        self.assertEqual(agent.baseline_status, "error")
        provider.complete.assert_not_called()

    def test_user_guidance_during_baseline_stops_until_explicit_continuation(self):
        pending = []
        tools = Mock()
        def execute(*_):
            pending.append("changed scope")
            return {"approved": True, "returncode": 0}
        tools.execute.side_effect = execute
        agent, provider = self.make_agent(tools)
        agent.receive_input = lambda: [pending.pop()] if pending else []
        history, complete = agent.run("Original task")
        self.assertFalse(complete)
        self.assertEqual(agent.baseline_status, "steered")
        self.assertEqual(history[-1], {"role": "user", "content": "changed scope"})
        provider.complete.assert_not_called()

    def test_explicit_continue_runs_fresh_baseline_and_does_not_replay_saved_intent(self):
        tools = Mock()
        tools.execute.return_value = {"approved": True, "returncode": 0}
        agent, provider = self.make_agent(tools)
        history, complete = agent.run("Task")
        self.assertTrue(complete)
        first_ids = {m["tool_call_id"] for m in history if m.get("role") == "tool"}
        history, complete = agent.run(None, history)
        self.assertTrue(complete)
        self.assertEqual(tools.execute.call_count, 4)
        all_ids = [m["tool_call_id"] for m in history if m.get("role") == "tool"]
        self.assertEqual(len(all_ids), 4)
        self.assertTrue(first_ids < set(all_ids))
        self.assertEqual(provider.complete.call_count, 2)

    def test_config_validation_and_session_binding_preserve_default_behavior(self):
        for value in (1, None, "yes"):
            with self.assertRaises(ValueError):
                replace(self.config, check_before_task=value)
        with self.assertRaises(ValueError):
            replace(self.config, checks=())
        with self.assertRaises(ValueError):
            replace(self.config, read_only=True)
        with self.assertRaises(ValueError):
            replace(self.config, disabled_tools=("run",))
        self.assertNotIn("check_before_task", replace(self.config, check_before_task=False).binding())
        store = SessionStore(self.parent / "sessions", self.config)
        try:
            store.save("bound", [{"role": "system", "content": "s"}, {"role": "user", "content": "task"}])
        finally:
            store.close()
        other = SessionStore(self.parent / "sessions", replace(self.config, check_before_task=False))
        try:
            with self.assertRaises(SessionError):
                other.load("bound")
        finally:
            other.close()


if __name__ == "__main__":
    unittest.main()
