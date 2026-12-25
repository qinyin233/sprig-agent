"""Explicit recovery spends only the remaining steps of the interrupted task."""
from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from sprig_agent import cli
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider, ProviderError
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from sprig_agent.tui import ApprovalScreen
from tests import test_tui as ui
from tests.test_command_reads import replacements
from tests.test_transport import envelope, peer, reply


def unavailable(handler):
    handler.send_response(503)
    handler.send_header("Content-Length", "0")
    handler.end_headers()


class InterruptedTaskTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.target = self.root / "demo.py"
        self.target.write_bytes(b"old\r\n")
        self.config = Config(self.root, "fixture", max_steps=3, api_key="private-fixture",
                             max_context_bytes=16384, proxy="direct")

    def test_retry_after_read_spends_last_step_and_requires_separate_approval_and_verification(self):
        for protocol, streaming in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, streaming=streaming):
                self.target.write_bytes(b"old\r\n")
                history = [{"role": "system", "content": "system"}]
                approvals, emitted, ids = [], [], []

                def script(handler, stopped):
                    if len(captured) == 1:
                        calls = [("read", "read_file", {"path": self.target.name})]
                    elif len(captured) == 2:
                        return unavailable(handler)
                    else:
                        ids.extend(replacements(json.loads(captured[-1][1])))
                        edit = {"path": self.target.name, "read_id": ids[0]["read_id"] if ids else "missing",
                                "edits": [{"start_line": 1, "end_line": 1, "lines": ["new"]}]}
                        calls = [("edit", "edit_lines", edit)]
                    reply(handler, envelope(protocol, "", calls, streaming))

                with peer(script) as (url, captured, *_):
                    check = (sys.executable, "-I", "-B", "-c",
                             "from pathlib import Path; assert Path('demo.py').read_bytes()==b'new\\r\\n'")
                    cfg = replace(self.config, wire_api=protocol, stream=streaming, checks=(check,), base_url=url)
                    with closing(Tools(cfg, lambda prompt: approvals.append(prompt.split()[0]) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, emitted.append)
                        with self.assertRaises(ProviderError) as caught:
                            agent.run("Update demo", history)
                        self.assertEqual(caught.exception.status, 503)
                        self.assertEqual((len(captured), approvals, agent.retry_steps), (2, [], 1))
                        history, complete = agent.run(messages=validate_history(history), retry=True)
                        self.assertTrue(complete)
                        self.assertEqual(agent.retry_steps, 0)
                        self.assertEqual(agent.runtime_snapshot()["step"], 3)
                        self.assertEqual(agent.runtime_snapshot()["work"]["inspection_calls"], 1)
                        self.assertEqual(agent.usage_ledger.report()["attempts"], 3)
                        with self.assertRaisesRegex(ValueError, "retry"):
                            agent.run(messages=history, retry=True)
                self.assertEqual(len(captured), 3)
                self.assertTrue(all(len(data) <= cfg.max_context_bytes for _, data in captured))
                self.assertIn(b"model request 3 of 3", captured[-1][1])
                self.assertNotIn(b"/retry", captured[-1][1])
                self.assertNotEqual(ids[0]["previous_read_id"], ids[0]["read_id"])
                self.assertEqual(approvals, ["WRITE", "RUN"])
                self.assertEqual(self.target.read_bytes(), b"new\r\n")
                self.assertNotIn("previous_read_id", json.dumps(history))

    def interrupted(self, error=None, *, agent_config=None, context_files=()):
        provider = Mock()
        provider.complete.side_effect = error or ProviderError("offline", code="timeout")
        history = [{"role": "system", "content": "system"}]
        config = agent_config or self.config
        tools = Tools(config, self.fail)
        self.addCleanup(tools.close)
        agent = Agent(config, provider, tools, lambda _: None)
        with self.assertRaises(ProviderError):
            agent.run("Inspect", history, context_files=context_files)
        return agent, history

    def test_repeated_outages_exhaust_the_original_budget_without_automatic_calls(self):
        def script(handler, stopped):
            unavailable(handler)

        with peer(script) as (url, captured, *_):
            cfg = replace(self.config, base_url=url)
            with closing(Tools(cfg, self.fail)) as tools:
                emitted = []
                agent = Agent(cfg, Provider(cfg), tools, emitted.append)
                with patch("builtins.input", side_effect=["/status", "/retry", "/retry", "/retry", "/exit"]):
                    self.assertEqual(cli.chat(agent, "check source", None, emitted.append), 1)
                self.assertEqual(agent.retry_steps, 0)
                self.assertEqual(len(captured), 3)
                self.assertEqual(agent.usage_ledger.report()["failures"], {"http_error": 3})
                for n, (_, body) in enumerate(captured, 1):
                    self.assertIn(f"model request {n} of 3".encode(), body)
                    self.assertEqual(body.count(b"check source"), 1)
                self.assertIn("/retry resumes this task with 2 model steps left", "".join(emitted))
                self.assertIn("/retry resumes this task with 1 model step left", "".join(emitted))
                self.assertEqual("".join(emitted).count("Use /continue or enter a new request"), 1)
                self.assertIn("No interrupted task", "".join(emitted))

    def test_unavailable_retry_cannot_fall_through_to_a_full_new_run(self):
        for error in (ProviderError("expired", code="http_error", status=401), ProviderError("bad response"),
                      ProviderError("too large", code="request_budget"), ProviderError("blocked", code="content_filter"),
                      ProviderError("tls", code="tls_error"), ProviderError("limit", code="output_limit")):
            with self.subTest(code=error.code):
                agent, history = self.interrupted(error)
                self.assertEqual(agent.retry_steps, 0)
                with self.assertRaisesRegex(ValueError, "retry"):
                    agent.run(messages=history, retry=True)
                agent.provider.complete.assert_called_once()

    def test_reject_replaced_history_changed_settings_and_transient_attachments_before_network(self):
        for change in ("task", "history", "session", "references", "one-shot", "model", "limit", "pending", "summary"):
            with self.subTest(change=change):
                files = ("demo.py",) if change == "one-shot" else ()
                agent, history = self.interrupted(context_files=files)
                self.assertEqual(agent.retry_steps, 0 if files else 2)
                if change == "history":
                    history[-1]["content"] = "another intent"
                if change == "session":
                    agent.reset_runtime()
                if change == "references":
                    agent.references.files = ("demo.py",)
                if change == "model":
                    agent.config = replace(agent.config, model="another")
                if change == "limit":
                    agent.config = replace(agent.config, max_steps=40)
                if change == "pending":
                    agent.steering_ids = lambda: {"pending"}
                if change == "summary":
                    agent.summary = {"end": 2}
                with self.assertRaisesRegex(ValueError, "retry"):
                    agent.run("other" if change == "task" else None, history, retry=True)
                agent.provider.complete.assert_called_once()

    def test_changed_source_and_guidance_are_rechecked_without_replaying_proposals(self):
        def script(handler, stopped):
            if len(captured) == 1:
                reply(handler, envelope("chat_completions", "", [("read", "read_file", {"path": "demo.py"})]))
            elif len(captured) == 2:
                unavailable(handler)
            else:
                previous = json.loads(captured[1][1])["messages"][-1]
                old = json.loads(previous["content"])["read_id"]
                reply(handler, envelope("chat_completions", "", [("stale", "edit_lines", {
                    "path": "demo.py", "read_id": old, "edits": [{"start_line": 1, "end_line": 1, "lines": ["bad"]}]})]))

        with peer(script) as (url, captured, *_):
            cfg = replace(self.config, base_url=url)
            with closing(Tools(cfg, self.fail)) as tools:
                history = [{"role": "system", "content": "system"}]
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                with self.assertRaises(ProviderError):
                    agent.run("Change demo", history)
                self.target.write_bytes(b"external")
                (self.root / "AGENTS.md").write_bytes(b"UPDATED_DIRECTORY_RULE")
                history, done = agent.run(messages=history, retry=True)
                self.assertFalse(done)
                self.assertEqual(self.target.read_bytes(), b"external")
                self.assertIn(b"UPDATED_DIRECTORY_RULE", captured[2][1])
                self.assertNotIn(b"previous_read_id", captured[2][1])
                self.assertIn("error", json.loads(history[-1]["content"]))
                self.assertEqual(len(captured), 3)

    def test_manual_retry_and_automatic_backoff_account_separately(self):
        def script(handler, stopped):
            if len(captured) <= 2:
                unavailable(handler)
            else:
                reply(handler, envelope("chat_completions", "done"))

        with peer(script) as (url, captured, *_):
            cfg = replace(self.config, base_url=url, max_steps=2, retry_attempts=1)
            history = [{"role": "system", "content": "system"}]
            provider = Provider(cfg)
            with closing(Tools(cfg, self.fail)) as tools, patch.object(provider, "_wait_retry") as wait:
                agent = Agent(cfg, provider, tools, lambda _: None)
                with self.assertRaises(ProviderError):
                    agent.run("Investigate", history)
                wait.assert_called_once()
                self.assertEqual((len(captured), agent.retry_steps), (2, 1))
                self.assertEqual(captured[0], captured[1])
                self.assertTrue(agent.run(messages=history, retry=True)[1])
                self.assertEqual(len(captured), 3)
                self.assertIn(b"model request 2 of 2", captured[-1][1])
                self.assertEqual(agent.usage_ledger.report()["attempts"], 3)

    def test_new_input_and_explicit_continue_keep_fresh_budgets(self):
        for task in (None, "new task"):
            with self.subTest(task=task):
                agent, history = self.interrupted()
                agent.provider.complete.side_effect = None
                agent.provider.complete.return_value = {"role": "assistant", "content": "done"}
                self.assertTrue(agent.run(task, history)[1])
                self.assertIn("model request 1 of 3", agent.provider.complete.call_args.args[0][0]["content"])
                self.assertEqual(agent.retry_steps, 0)
                with self.assertRaisesRegex(ValueError, "retry"):
                    agent.run(messages=history, retry=True)

    def test_retry_does_not_repeat_approved_commands_and_keeps_requirement_scope(self):
        prompts = []
        command = [sys.executable, "-I", "-B", "-c", "with open('count', 'ab') as f: f.write(b'x')"]
        provider = Mock()
        provider.complete.side_effect = [
            ui.call("probe", "run", {"argv": command}),
            ProviderError("offline", code="timeout"),
            ui.call("next", "edit_file", {"path": "next.txt", "old": "", "new": "done"}),
            ui.response(),
        ]
        cfg = replace(self.config, max_steps=4)
        with closing(Tools(cfg, lambda detail: prompts.append(detail) or True)) as tools:
            agent = Agent(cfg, provider, tools, lambda _: None)
            history, _ = agent.change_requirement([], "set counter count only once")
            with self.assertRaises(ProviderError):
                agent.run("Count then write", history, requirement="counter")
            self.assertEqual((self.root / "count").read_bytes(), b"x")
            self.assertEqual(agent.retry_steps, 2)
            history, done = agent.run(messages=validate_history(history), retry=True)
            self.assertTrue(done)
            self.assertEqual((self.root / "count").read_bytes(), b"x")
            self.assertEqual([p.splitlines()[1].split()[0] for p in prompts], ["RUN", "WRITE"])
            self.assertIn("scope is counter (revision 1)", prompts[1])
            record, = agent.requirement_changes(history, "counter")["records"]
            self.assertEqual((record["requirement_revision"], record["task_message"]), (1, 3))
            self.assertIsNone(tools.history.edit_scope)

    def test_retry_cannot_replenish_output_limit_recovery(self):
        cfg = replace(self.config, recover_output_limit=True, max_steps=4)
        provider = Mock()
        provider.complete.side_effect = [
            ProviderError("cut", code="output_limit"), ProviderError("offline", code="timeout"),
            ProviderError("again", code="output_limit"), ui.response(),
        ]
        history = [{"role": "system", "content": "system"}]
        with closing(Tools(cfg, self.fail)) as tools:
            agent = Agent(cfg, provider, tools, lambda _: None)
            with self.assertRaisesRegex(ProviderError, "offline"):
                agent.run("Inspect", history)
            self.assertEqual(agent.retry_steps, 2)
            with self.assertRaisesRegex(ProviderError, "again"):
                agent.run(messages=history, retry=True)
            self.assertEqual((provider.complete.call_count, agent.retry_steps), (3, 0))

    def test_baseline_approval_is_fresh_and_refusal_stops_recovery(self):
        accepted = iter([True, False])
        prompts = []
        cfg = replace(self.config, check_before_task=True, checks=((sys.executable, "-I", "-B", "-c", "print(1)"),))
        with closing(Tools(cfg, lambda prompt: prompts.append(prompt) or next(accepted))) as tools:
            provider = Mock()
            provider.complete.side_effect = ProviderError("offline", code="connection_error")
            agent = Agent(cfg, provider, tools, lambda _: None)
            history = [{"role": "system", "content": "system"}]
            with self.assertRaises(ProviderError):
                agent.run("Investigate", history)
            self.assertFalse(agent.run(messages=history, retry=True)[1])
            self.assertEqual(len(prompts), 2)
            self.assertEqual(agent.baseline_status, "blocked")
            self.assertEqual(agent.retry_steps, 0)
            provider.complete.assert_called_once()


class InterruptedTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    send_text = ui.TuiTests.send_text
    until = ui.TuiTests.until
    click = ui.TuiTests.click

    async def test_new_guidance_during_retry_supersedes_old_edit_without_starting_queued_work(self):
        entered, release = threading.Event(), threading.Event()

        def script(handler, stopped):
            if len(captured) == 1:
                return unavailable(handler)
            if len(captured) == 2:
                entered.set()
                release.wait(6)
                try:
                    reply(handler, envelope("chat_completions", "", [("late", "edit_file", {
                        "path": "stale.txt", "old": "", "new": "stale"})], streamed=True))
                except OSError:
                    pass  # The client may have closed the superseded stream.
            else:
                reply(handler, envelope("chat_completions", "explained", streamed=True))

        with peer(script) as (url, captured, *_):
            self.config = replace(self.config, base_url=url, proxy="direct", max_steps=3, request_timeout=12)
            app = self.app(Provider(self.config), save_session="interrupted")
            with patch.object(app.tools, "approve", side_effect=self.fail) as prompts:
                async with app.run_test(size=(80, 24)) as pilot:
                    await self.send_text(pilot, "/queue initial requirement")
                    await self.send_text(pilot, "/queue hold this followup")
                    await self.send_text(pilot, "/queue run")
                    await self.until(pilot, lambda: not app.busy)
                    self.assertEqual((app.agent.retry_steps, len(captured), len(app.pending_tasks)), (2, 1, 1))
                    await self.send_text(pilot, "/retry")
                    try:
                        await self.until(pilot, entered.is_set)
                        await self.send_text(pilot, "do not write. explain only")
                    finally:
                        release.set()
                    await self.until(pilot, lambda: not app.busy)
                    prompts.assert_not_called()
                    self.assertEqual((app.task_status, app.agent.retry_steps, len(captured)), (0, 0, 3))
                    self.assertEqual(len(app.pending_tasks), 1)
                    self.assertFalse(app._queue_running)
                    self.assertFalse((self.root / "stale.txt").exists())
                    self.assertIn(b"do not write. explain only", captured[2][1])
                    self.assertIn(b"model request 3 of 3", captured[2][1])
                    self.assertNotIn(b"hold this followup", b"".join(body for _, body in captured))
                    self.assertNotIn("stale.txt", json.dumps(app.store.load("interrupted")))

    async def test_enter_retry_after_partial_stream_never_replays_prior_or_unfinished_edit(self):
        def script(handler, stopped):
            n = len(captured)
            name = {1: "first", 2: "partial", 3: "fresh"}[n]
            body = envelope("chat_completions", "", [(name, "edit_file", {
                "path": name + ".txt", "old": "", "new": "written"})], streamed=True)
            reply(handler, body.removesuffix(b"data: [DONE]\n\n") if n == 2 else body)

        with peer(script) as (url, captured, *_):
            self.config = replace(self.config, base_url=url, proxy="direct", max_steps=3)
            app = self.app(Provider(self.config), save_session="interrupted")
            async with app.run_test(size=(80, 24)) as pilot:
                await self.send_text(pilot, "Write both files")
                await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen))
                await self.click(pilot, "#approve")
                await self.until(pilot, lambda: not app.busy)
                self.assertEqual((app.task_status, len(captured)), (1, 2))
                self.assertIn("/retry", app.task_message)
                self.assertIn("剩余 1 轮", app.transcript)
                self.assertNotIn("partial.txt", json.dumps(app.store.load("interrupted")))
                self.assertEqual((self.root / "first.txt").read_bytes(), b"written")
                await self.send_text(pilot, "/retry")
                await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen))
                self.assertIn("fresh.txt", app.screen.description)
                self.assertFalse((self.root / "fresh.txt").exists())
                await pilot.press("escape")
                await self.until(pilot, lambda: not app.busy)
                self.assertEqual((app.agent.retry_steps, len(captured)), (0, 3))
                self.assertIn(b"model request 3 of 3", captured[-1][1])
                self.assertNotIn(b"partial.txt", captured[-1][1])
                self.assertNotIn(b"/retry", captured[-1][1])
                await self.send_text(pilot, "/retry")
                self.assertEqual(len(captured), 3)
                self.assertEqual([p.name for p in self.root.iterdir()], ["first.txt"])
