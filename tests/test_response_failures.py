"""Recover after two failed responses, without touching approvals or saved history."""
from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.runtime import work_label
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from sprig_agent.work_progress import WorkProgress
from tests.test_glob_protocols import answer
from tests.test_inspection_cycles import prompt, tools_in
from tests.test_native_protocols import backend
from tests.test_tui import ScriptedProvider, call, response


NOTICE = "Repeated tool failure."
BAD = {"error": "do not copy", "changed": False, "edit_failure": {"reason": "not_found"}}
SKIP = {"skipped": True, "approved": False, "error": "skipped sibling"}


class ResponseFailureTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.file = self.root / "target.txt"
        self.file.write_bytes(b"before\n")
        self.cfg = Config(self.root, "fixture", proxy="direct", max_steps=5, max_context_bytes=32768)

    @staticmethod
    def batch(work, step, *results, name="edit_file", **flags):
        work.model_response(step, [], [(name, {}, None)] * len(results))
        for result in results:
            work.observe(step, name, result, **flags)
        return work.failures.advice(step + 1, {name, "read_file"}, last=False)

    def test_repeated_failures_count_responses_and_skip_siblings_once(self):
        work = WorkProgress()
        self.assertFalse(self.batch(work, 1, BAD, BAD, SKIP))
        message = self.batch(work, 2, SKIP, BAD)
        self.assertIn(NOTICE, message)
        self.assertIn("unique", message)
        self.assertNotIn("do not copy", message)
        self.assertFalse(self.batch(work, 3, BAD))
        self.assertFalse(self.batch(work, 4, BAD))
        self.assertFalse(self.batch(work, 5, {"changed": False}))
        self.assertFalse(self.batch(work, 6, BAD))
        self.assertIn(NOTICE, self.batch(work, 7, BAD))
        work.reset_inspections()
        self.assertFalse(self.batch(work, 8, BAD))

    def test_success_partial_and_untrusted_results_cannot_create_a_streak(self):
        for other in ({"approved": True, "changed": True}, {"changed": False}, {"approved": False},
                      {"partial": True, **BAD}, {"outcome": "unknown", **BAD}, {"error": "not_found"},
                      {"error": "string", "edit_failure": {"reason": ["bad"]}}, {"argument_error": ["bad"]}):
            with self.subTest(other=other):
                work = WorkProgress()
                self.batch(work, 1, BAD)
                self.assertFalse(self.batch(work, 2, BAD, other))
                self.assertFalse(self.batch(work, 3, BAD))
        for flags in ({"declined": True}, {"pending_write": True}, {"unavailable_repair": True},
                      {"name": "mcp"}, {"name": "run"}, {"name": "made-up"}):
            with self.subTest(flags=flags):
                work = WorkProgress()
                self.batch(work, 1, BAD, **flags)
                self.assertFalse(self.batch(work, 2, BAD, **flags))

    def test_match_specific_error_and_tool_and_require_all_results(self):
        work = WorkProgress()
        self.assertFalse(self.batch(work, 1, {"argument_error": "escape"}))
        self.assertFalse(self.batch(work, 2, {"argument_error": "control"}))
        self.assertFalse(self.batch(work, 3, {"argument_error": "control"}, name="read_file"))
        self.assertIn("JSON", self.batch(work, 4, {"argument_error": "control"}, name="read_file"))
        self.assertFalse(work.failures.advice(5, {"edit_file"}, last=False))
        self.assertFalse(work.failures.advice(6, {"read_file"}, last=False))
        work.model_response(5, [], [("edit_file", {}, None)] * 2)
        work.observe(5, "edit_file", BAD)
        self.assertFalse(self.batch(work, 6, BAD))
        self.assertFalse(self.batch(work, 8, BAD))

    def test_typed_corrections_never_quote_untrusted_receipts(self):
        for name, issue, expected in (
            ("edit_file", {"argument_issue": "fields"}, "schema"),
            ("grep", {"argument_issue": "fields"}, "schema"),
            ("edit_lines", {"edit_failure": {"reason": "stale_revision"}}, "never guess"),
            ("edit_lines", {"edit_failure": {"reason": "patch_counts"}}, "one edit form"),
            ("patch_files", {"edit_failure": {"reason": "patch_manifest"}}, "schema"),
            ("patch_files", {"edit_failure": {"reason": "python_binding"}}, "guard"),
        ):
            with self.subTest(name=name, issue=issue):
                work = WorkProgress()
                receipt = {"error": "untrusted-test", "detail": "untrusted-test", **issue}
                self.assertFalse(self.batch(work, 1, receipt, name=name))
                message = self.batch(work, 2, receipt, name=name)
                self.assertIn(expected, message.lower())
                self.assertNotIn("untrusted-test", message)
                self.assertNotIn("untrusted-test", json.dumps(vars(work)))

    def test_refusal_does_not_encourage_another_attempt(self):
        proposals = [call(f"e{i}", "edit_file", {"path": self.file.name, "old": old, "new": "after"})
                     for i, old in enumerate(("before", "wrong", "wrong"))]
        provider, approvals = ScriptedProvider([*proposals, response()]), []
        with closing(Tools(self.cfg, lambda q: approvals.append(q.split()[0]) or False)) as tools:
            agent = Agent(self.cfg, provider, tools, lambda _: None)
            agent.run("Fix")
        self.assertEqual(approvals, ["WRITE"])
        self.assertEqual(self.file.read_bytes(), b"before\n")
        self.assertNotIn(NOTICE, repr(provider.calls))
        self.assertEqual(agent.work_progress.report().failure_hints, 0)

    def test_last_turn_keeps_edit_and_independent_final_check_on_all_wires(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.file.write_bytes(b"before\n")
                captured, approvals, events = [], [], []
                check = (sys.executable, "-I", "-B", "-c",
                         "from pathlib import Path; assert Path('target.txt').read_bytes() == b'after\\n'")
                replies = [answer(protocol, stream, calls=[(f"e{i}", "edit_file",
                           {"path": self.file.name, "old": old, "new": "after"})])
                           for i, old in enumerate(("before!", "before?", "before"))]
                with backend(protocol, replies, captured, stream=stream) as url:
                    cfg = replace(self.cfg, wire_api=protocol, stream=stream, stable_prefix=stream, base_url=url,
                                  checks=(check,), check_after_edit=True, max_steps=3)
                    with closing(Tools(cfg, lambda q: approvals.append(q.split()[0]) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None, on_event=events.append)
                        history, done = agent.run("Change before to after in target.txt")
                self.assertTrue(done)
                self.assertEqual(self.file.read_bytes(), b"after\n")
                self.assertEqual(approvals, ["WRITE", "RUN"])
                self.assertEqual(history, validate_history(history))
                self.assertNotIn(NOTICE, repr(history))
                self.assertEqual(len(captured), 3)
                bodies = [r["body"] for r in captured]
                self.assertNotIn(NOTICE, repr(bodies[:2]))
                self.assertIn(NOTICE, repr(bodies[-1]))
                self.assertNotIn(NOTICE, prompt(bodies[-1]))
                self.assertNotIn("before?", prompt(bodies[-1]))
                self.assertNotIn("read_file", repr(bodies[-1]).split(NOTICE)[1][:180])
                self.assertIn("edit_file", tools_in(bodies[-1]))
                self.assertTrue(all(r["bytes"] <= cfg.max_context_bytes for r in captured))
                snapshot = events[-1].snapshot()
                self.assertEqual(snapshot["work"]["failure_hints"], 1)
                self.assertIn("重复错误", work_label(snapshot, chinese=True))
                self.assertIn("failure hints", work_label(snapshot))

    def test_real_malformed_action_batches_do_not_execute_valid_siblings(self):
        actions = []
        for i in range(4):
            bad = call(f"bad{i}", "edit_file", {})
            bad["tool_calls"][0]["function"]["arguments"] = '{"new":'
            bad["tool_calls"] += call(f"sibling{i}", "edit_file", {
                "path": self.file.name, "old": "before", "new": "after"})["tool_calls"]
            actions.append(bad)
        provider = ScriptedProvider([*actions, response()])
        with closing(Tools(self.cfg, lambda _: self.fail("must not ask"))) as tools:
            agent = Agent(self.cfg, provider, tools, lambda _: None)
            history, _ = agent.run("Fix")
        self.assertEqual(self.file.read_bytes(), b"before\n")
        self.assertNotIn(NOTICE, repr(history))
        self.assertEqual([i for i, req in enumerate(provider.calls, 1) if NOTICE in repr(req)], [3])
        self.assertEqual(provider.calls[2][-1]["sprig_origin"], "application")
        self.assertIn("JSON", provider.calls[2][-1]["content"].split(NOTICE)[1])

    def test_steering_or_insufficient_room_omits_hint(self):
        for steer in (True, False):
            with self.subTest(steer=steer):
                provider = ScriptedProvider([call(f"e{i}", "edit_file", {
                    "path": self.file.name, "old": "wrong", "new": "after"}) for i in range(2)] + [response()])
                queue = ["Review only."] if steer else []
                with closing(Tools(self.cfg, lambda _: self.fail("must not ask"))) as tools:
                    agent = Agent(self.cfg, provider, tools, lambda _: None, receive_input=lambda:
                                  [queue.pop()] if queue and len(provider.calls) == 2 else [])
                    fits = agent._advice_fits

                    def limited(messages, *args, **kwargs):
                        if not steer and NOTICE in messages[-1]["content"]:
                            return False
                        return fits(messages, *args, **kwargs)

                    with patch.object(agent, "_advice_fits", side_effect=limited):
                        agent.run("Fix")
                self.assertNotIn(NOTICE, repr(provider.calls))
                self.assertEqual(agent.work_progress.report().failure_hints, 0)
                if steer:
                    self.assertIn("Review only.", repr(provider.calls[-1]))
