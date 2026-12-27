"""Bound multi-request context recovery by progress, fresh approval and total steps."""

from contextlib import closing
import copy
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.native_protocols import parse_response
from sprig_agent.provider import Provider, ProviderError
from sprig_agent.session import SessionStore
from sprig_agent.tools import Tools
from sprig_agent.tui import TaskInput
from tests import test_tui as fixture
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend, native
from tests.test_summary import context_rejection, fields, history


def long_history(protocol="chat_completions"):
    rows = history()
    rows[2:-6] = [fixture.response(f"Earlier detail {i} " + "x" * 1000) for i in range(37)]
    if protocol == "chat_completions":
        rows[3]["reasoning_content"] = "PRIVATE_REASON"
    else:
        rows[3] = parse_response(protocol, native(protocol, text=rows[3]["content"]))
    return rows


def report(number):
    return {**fields(), "active": [f"Progress {number}"]}


def replies():
    return [fixture.response(json.dumps(report(i))) for i in range(1, 4)] + [fixture.response("Finished")]


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "work"
        self.root.mkdir()
        self.config = Config(self.root, "fixture", proxy="direct", compact_context=True, max_context_bytes=16384,
                             max_steps=4, recover_context_budget=True, max_recovery_summaries=3)
        self.approvals = Mock(return_value=True)

    def test_real_wire_closes_each_range_and_charges_every_summary_and_remote_rejection(self):
        for api, stream, remote in product(("chat_completions", "messages", "responses"),
                                           (False, True), (False, True)):
            with self.subTest(api=api, stream=stream, remote=remote):
                source = long_history(api)
                captured, events = [], []
                self.approvals.reset_mock()
                count = 2 if remote else 3
                responses = []
                for number in range(1, count + 1):
                    if remote:
                        responses.append(context_rejection(api))
                    responses.append(answer(api, stream, text=json.dumps(report(number))))
                responses.append(answer(api, stream, text="Finished"))
                with backend(api, responses, captured, stream=stream) as url:
                    cfg = replace(self.config, base_url=url, wire_api=api, stream=stream, max_steps=len(responses),
                                  max_context_bytes=65536 if remote else 16384, preserve_reasoning=api == "chat_completions")
                    with closing(Tools(cfg, self.approvals)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, self.fail_if_private, on_event=events.append)
                        rows, done = agent.run(messages=copy.deepcopy(source))
                self.assertTrue(done)
                self.assertEqual(rows[1:-1], source[1:])
                self.assertEqual(len(captured), len(responses))
                self.assertEqual(agent.usage_report()["session_usage"]["attempts"], len(captured))
                self.assertEqual(self.approvals.call_count, count)
                self.assertEqual([(e.step, e.phase) for e in events if e.outcome == "running" and
                                  e.phase in ("summary", "model")],
                                 [(i, "model" if "tools" in req["body"] else "summary")
                                  for i, req in enumerate(captured, 1)])
                previous = 1
                for number, request in enumerate(captured[1::2] if remote else captured[:-1], 1):
                    body = request["body"]
                    self.assertNotIn("tools", body)
                    self.assertNotIn("tool_choice", body)
                    self.fail_if_private(json.dumps(body))
                    data, = [row for row in values(body) if "source_end" in row]
                    self.assertEqual(data["source_start"], previous + 1)
                    self.assertEqual(data.get("previous_summary"), report(number - 1) if number > 1 else None)
                    self.assertEqual([row["message"] for row in data["messages"]],
                                     list(range(previous + 1, data["source_end"] + 1)))
                    previous = data["source_end"]
                    prompt = self.approvals.call_args_list[number - 1].args[0]
                    self.assertIn("ONE additional model request", prompt)
                    approval = json.loads(prompt.rsplit("\n", 1)[1])
                    self.assertEqual(approval["recovery_number"], number)
                    self.assertEqual(approval["new_source_start"], data["source_start"])
                    self.assertEqual(approval["input_bytes"], request["bytes"])
                    self.assertEqual(approval["source_end"], previous)
                    if remote:
                        rejected = captured[2 * number - 2]["bytes"]
                        self.assertLessEqual(request["bytes"], rejected * 4 // 5)
                        self.assertLess(captured[2 * number]["bytes"], rejected)
                self.assertEqual(previous, len(source) - cfg.context_keep_recent_messages)
                self.assertTrue(all(row["bytes"] <= cfg.max_context_bytes for row in captured))
                last = json.dumps(captured[-1]["body"])
                self.assertIn("Keep tests intact", last)
                self.assertIn("read_history", last)
                self.assertIn(f"Progress {count}", last)
                self.assertNotIn("Earlier detail", last)

    def fail_if_private(self, text):
        for private in ("PRIVATE_REASON", "OPAQUE_SIGNATURE", "OPAQUE_CIPHER", "PRIVATE_SERVER_DETAIL"):
            self.assertNotIn(private, text)

    def test_rejection_ceiling_survives_a_second_local_overflow_after_live_files_grow(self):
        api = "chat_completions"
        refs = ("first.txt", "second.txt")
        # Expanded schemas on the rejected request allow a larger first
        # summary. Exercise both sides of the second recovery boundary and
        # ensure a retry that already fits never spends another summary.
        for size, summaries, fits in ((18500, 1, True), (19400, 2, True), (20400, 2, False)):
            with self.subTest(size=size):
                for name in refs:
                    (self.root / name).write_bytes(b"small")

                def change_files(event):
                    if event.phase == "summary" and event.outcome == "completed":
                        for name in refs:
                            (self.root / name).write_bytes(b"X" * size)

                captured = []
                script = [context_rejection(api)]
                script.extend(answer(api, False, text=json.dumps(report(n))) for n in range(1, summaries + 1))
                script.append(answer(api, False, text="done"))
                with backend(api, script, captured) as url:
                    cfg = replace(self.config, base_url=url, max_context_bytes=65536, max_output=32768,
                                  reference_files=refs)
                    with closing(Tools(cfg, self.approvals)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, self.fail_if_private, on_event=change_files)
                        if fits:
                            self.assertTrue(agent.run(messages=long_history())[1])
                        else:
                            with self.assertRaisesRegex(ProviderError, "no longer smaller"):
                                agent.run(messages=long_history())
                self.assertEqual(["tools" in item["body"] for item in captured], [True] + [False] * summaries + [True] * fits)
                self.assertTrue(all(row["bytes"] < captured[0]["bytes"] for row in captured[1:]))
                self.assertEqual(agent.summary["summary"], report(summaries if fits else 1))

    def test_summary_and_step_limits_are_independent_and_disabled_or_default_behavior_is_preserved(self):
        for enabled, steps, limit, calls, saved in (
                (False, 8, 3, 0, False), (True, 8, 1, 1, False), (True, 8, 2, 2, True),
                (True, 3, 9, 2, True), (True, 2, 9, 1, True), (True, 1, 3, 0, False)):
            with self.subTest(enabled=enabled, steps=steps, limit=limit):
                cfg = replace(self.config, recover_context_budget=enabled, max_steps=steps, max_recovery_summaries=limit)
                self.approvals.reset_mock()
                provider = fixture.ScriptedProvider(replies())
                with closing(Tools(cfg, self.approvals)) as tools:
                    agent = Agent(cfg, provider, tools, self.fail_if_private)
                    with self.assertRaisesRegex(ProviderError, "budget exceeded"):
                        agent.run(messages=long_history())
                self.assertEqual(self.approvals.call_count, calls)
                self.assertEqual(len(provider.calls), calls)
                self.assertEqual(bool(agent.summary), saved)
                if saved:
                    self.assertEqual(agent.summary["summary"], report(calls))
                    first = json.loads(self.approvals.call_args_list[0].args[0].rsplit("\n", 1)[1])
                    self.assertEqual(first["recovery_limit"], min(limit, steps - 1))
                    self.assertTrue(first["allow_partial"])

    def test_second_summary_failure_cannot_discard_the_first_or_apply_its_own_tool_intent(self):
        for action in ("deny", "invalid", "tool", "cancel", "steer", "save"):
            with self.subTest(action=action):
                cfg = replace(self.config, max_recovery_summaries=2)
                cancel, pending, submitted = threading.Event(), [], []
                script = replies()
                if action == "invalid":
                    script[1] = fixture.response("bad JSON")
                if action == "tool":
                    script[1] = fixture.call("attack", "edit_file", {"path": "x", "old": "", "new": "no"})
                provider = fixture.ScriptedProvider(script)
                send = provider.complete

                def complete(*args, **kwargs):
                    result = send(*args, **kwargs)
                    if len(provider.calls) == 2:
                        if action == "cancel":
                            cancel.set()
                        if action == "steer":
                            pending.append("Only inspect the code")
                    return result

                def save(messages):
                    if agent.summary:
                        if action == "save" and agent.summary["summary"] == report(2):
                            raise ValueError("save refused")
                        submitted.append(copy.deepcopy(agent.summary))

                provider.complete = complete
                rows = long_history()
                approve = Mock(side_effect=[True, action != "deny"])
                with closing(Tools(cfg, approve)) as tools:
                    agent = Agent(cfg, provider, tools, self.fail_if_private, save, cancel_event=cancel)
                    agent.receive_input = lambda: [pending.pop()] if pending else []
                    error = {"cancel": KeyboardInterrupt, "save": ValueError}.get(action, ProviderError)
                    with self.assertRaises(error):
                        agent.run(messages=rows)
                self.assertEqual(agent.summary["summary"], report(1))
                self.assertTrue(submitted)
                self.assertTrue(all(entry == agent.summary for entry in submitted))
                self.assertEqual(approve.call_count, 2)
                self.assertEqual(len(provider.calls), 1 if action == "deny" else 2)
                self.assertFalse((self.root / "x").exists())
                if action == "steer":
                    self.assertEqual(rows[-1]["content"], "Only inspect the code")


class RecoveryTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.TuiTests.setUp
    asyncSetUp = fixture.TuiTests.asyncSetUp
    app = fixture.TuiTests.app
    until = fixture.TuiTests.until
    click = fixture.TuiTests.click

    async def test_enter_decline_second_summary_then_reopen_and_continue_from_the_saved_boundary(self):
        self.config = replace(self.config, max_context_bytes=16384, max_steps=5, max_recovery_summaries=3,
                              recover_context_budget=True, compact_context=True, preserve_reasoning=True)
        rows = long_history()
        with closing(SessionStore(self.parent / "sessions", self.config)) as store:
            store.ensure_new("long")
            store.save("long", rows)

        async def start(pilot, app):
            editor = app.query_one("#task", TaskInput)
            editor.load_text("/continue")
            editor.focus()
            await pilot.press("enter")
            await self.until(pilot, lambda: app.approval is not None)

        first = fixture.ScriptedProvider(replies())
        app = self.app(first, resume="long")
        async with app.run_test(size=(80, 24)) as pilot:
            await start(pilot, app)
            self.assertEqual(first.calls, [])
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: app.approval is not None and len(first.calls) == 1)
            checkpoint = copy.deepcopy(app.agent.summary)
            await self.click(pilot, "#reject")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(len(first.calls), 1)
        app.close()

        provider = fixture.ScriptedProvider(replies()[1:3] + [
            fixture.call("read", "read_history", {"message": 3}), fixture.response("Complete")])
        restored = self.app(provider, resume="long")
        async with restored.run_test(size=(80, 24)) as pilot:
            self.assertEqual(restored.agent.summary, checkpoint)
            self.assertEqual(restored.messages[1:], rows[1:])
            await start(pilot, restored)
            for number in (0, 1):
                self.assertEqual(len(provider.calls), number)
                await self.click(pilot, "#approve")
                if number == 0:
                    await self.until(pilot, lambda: restored.approval is not None and len(provider.calls) == 1)
            await self.until(pilot, lambda: not restored.busy)
            self.assertEqual(restored.task_status, 0)
            self.assertEqual(json.loads(provider.calls[0][1]["content"])["source_start"], checkpoint["end"] + 1)
            self.assertIn("Earlier detail 0", json.dumps(provider.calls[-1]))
            self.assertEqual(restored.messages[1:len(rows)], rows[1:])
