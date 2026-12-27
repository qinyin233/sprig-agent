"""An individual local stop must never become parent cancellation or model input."""

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer
from tests.test_native_protocols import backend
from tests.test_parallel_exploration import proposals, reports, which


def sandbox(test):
    temp = tempfile.TemporaryDirectory()
    test.addCleanup(temp.cleanup)
    root = Path(temp.name).resolve() / "repo"
    for i in range(2):
        (root / f"unit-{i}").mkdir(parents=True)
    return Config(root, "fixture", proxy="direct", base_url="http://127.0.0.1:1", stream=False,
                  max_steps=2, explore_enabled=True, explore_parallelism=2)


class ControlsTests(unittest.TestCase):
    def test_stop_during_a_local_read_drops_the_rest_of_the_tools_and_report_turn(self):
        from sprig_agent.exploration import _ScopedTools

        cfg = sandbox(self)
        api, captured, started = "chat_completions", [], []
        calls = [("read1", "read_file", {"path": "unit-0/source.py"}),
                 ("read2", "read_file", {"path": "unit-0/other.py"})]
        replies = [answer(api, False, calls=proposals(1)), answer(api, False, calls=calls),
                   answer(api, False, text="Done")]

        def reading(child, name, arguments):
            progress, = agent.investigations.snapshot()
            started.append((progress.phase, arguments["path"]))
            self.assertTrue(agent.investigations.stop(progress.key))
            child._check_cancelled()
            self.fail("local read ignored the investigation stop")

        with backend(api, replies, captured) as url:
            cfg = replace(cfg, base_url=url)
            with closing(Tools(cfg, lambda _: True)) as tools, patch.object(_ScopedTools, "execute", reading):
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                history, done = agent.run("Inspect")
        self.assertTrue(done)
        self.assertEqual(started, [("reading", "unit-0/source.py")])
        self.assertEqual(reports(history)[0]["error"], "investigation stopped by user")
        self.assertEqual(reports(history)[0]["model_calls"], 1)
        self.assertFalse(agent.investigations.snapshot())
        self.assertEqual(len(captured), 3)

    def test_stop_while_a_sibling_is_being_approved_never_sends_the_first_task(self):
        api = "messages"
        cfg = replace(sandbox(self), wire_api=api)
        captured, visible = [], []

        def approve(_):
            rows = agent.investigations.snapshot()
            visible.append(rows)
            if len(visible) == 2:
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0].phase, "queued")
                self.assertTrue(agent.investigations.stop(rows[0].key))
            return True

        replies = [answer(api, False, calls=proposals(requests=1)), answer(api, False, text="other"),
                   answer(api, False, text="Done")]
        with backend(api, replies, captured) as url:
            cfg = replace(cfg, base_url=url)
            with closing(Tools(cfg, approve)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                history, done = agent.run("Inspect")
        self.assertTrue(done)
        self.assertFalse(visible[0])
        self.assertFalse(agent.investigations.snapshot())
        self.assertFalse(agent.investigations.stop(visible[-1][0].key))
        self.assertEqual(len(captured), 3)
        self.assertEqual(which(captured[1]["body"]), 1)
        self.assertEqual(reports(history)[0], {"approved": True, "status": "incomplete", "model_calls": 0,
                                               "error": "investigation stopped by user"})
        self.assertEqual(reports(history)[1]["findings"], "other")
        self.assertEqual(agent.usage_ledger.report()["attempts"], 3)
        self.assertIsNone(agent.usage_ledger.snapshot()["pending"])

    def test_single_stop_interrupts_the_transport_without_blocking_the_parent_or_next_run(self):
        api = "responses"
        cfg = replace(sandbox(self), wire_api=api, stream=True, explore_parallelism=1)
        release, captured, keys = threading.Event(), [], []

        def respond(_):
            progress, = agent.investigations.snapshot()
            keys.append(progress.key)
            if len(keys) == 1:
                agent.investigations.stop(progress.key)
                release.wait(6)
                return answer(api, True, text="abandoned")
            if agent.investigations.stop(keys[0]):
                return 500, {}
            return answer(api, True, text="fresh")

        replies = [answer(api, True, calls=proposals(1, 1)), respond, answer(api, True, text="Done"),
                   answer(api, True, calls=[("next", "explore", proposals(1, 1)[0][-1])]),
                   respond, answer(api, True, text="Done")]
        with backend(api, replies, captured, stream=True) as url:
            cfg = replace(cfg, base_url=url)
            with closing(Tools(cfg, lambda _: True)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                try:
                    first, done = agent.run("Inspect")
                    self.assertTrue(done)
                    self.assertEqual(reports(first)[0]["error"], "investigation stopped by user")
                    self.assertEqual(reports(first)[0]["model_calls"], 1)
                    self.assertNotIn("abandoned", json.dumps(first))
                    self.assertFalse(agent.investigations.snapshot())
                finally:
                    release.set()
                second, done = agent.run("Inspect once more", first)
        self.assertTrue(done)
        self.assertEqual(len(set(keys)), 2)
        self.assertEqual(reports(second)[-1]["findings"], "fresh")
        self.assertEqual(agent.usage_ledger.snapshot()["counts"]["outcomes"]["cancelled"], 1)

    def test_interrupt_during_approval_clears_every_live_control(self):
        api = "messages"
        cfg = replace(sandbox(self), wire_api=api)
        captured = []

        def approve(_):
            if agent.investigations.snapshot():
                raise KeyboardInterrupt
            return True

        with backend(api, [answer(api, False, calls=proposals())], captured) as url:
            cfg = replace(cfg, base_url=url)
            with closing(Tools(cfg, approve)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                with self.assertRaises(KeyboardInterrupt):
                    agent.run("Inspect")
        self.assertFalse(agent.investigations.snapshot())
        self.assertEqual(len(captured), 1)


class ControlsTuiTests(unittest.IsolatedAsyncioTestCase):
    async def test_enter_lists_and_stops_one_active_request_preserving_the_other_and_session(self):
        from textual.widgets import Static, TextArea
        from sprig_agent.tui import ApprovalScreen, SprigApp
        from tests.test_tui import TuiTests

        cfg = sandbox(self)
        api = "chat_completions"
        captured = []
        release = threading.Event()

        def respond(body):
            if which(body) == 0:
                release.wait(20)
                return answer(api, False, text="abandoned")
            return answer(api, False, text="sibling report")

        replies = [answer(api, False, calls=proposals(requests=1)), respond, respond,
                   answer(api, False, text="Only one report")]
        with backend(api, replies, captured) as url:
            cfg = replace(cfg, base_url=url)
            app = SprigApp(cfg, provider=Provider(cfg), session_dir=cfg.workdir.parent / "sessions",
                           save_session="control")
            try:
                async with app.run_test(size=(100, 34)) as pilot:
                    editor = app.query_one("#task", TextArea)

                    async def submit(text):
                        editor.load_text(text)
                        editor.focus()
                        await pilot.press("enter")

                    await submit("Investigate two topics")
                    for i in range(2):
                        await TuiTests.until(self, pilot, lambda: isinstance(app.screen, ApprovalScreen)
                                             and f"unit-{i}" in app.screen.description)
                        approve = app.screen.query_one("#approve")
                        approve.focus()
                        await TuiTests.until(self, pilot, lambda: app.screen.focused is approve)
                        await pilot.press("enter")
                    await TuiTests.until(self, pilot, lambda: len(captured) == 3)
                    panel = app.query_one("#investigations", Static)
                    await TuiTests.until(self, pilot, lambda: panel.display and "1/2" in str(panel.content))
                    rows = app.agent.investigations.snapshot()
                    self.assertEqual([row.label for row in rows], ["1/2", "2/2"])
                    first = rows[0].key
                    self.assertRegex(first, r"^t[0-9a-f]{8}$")
                    await submit("/investigations")
                    await TuiTests.until(self, pilot, lambda: "停止单项" in app.transcript)
                    self.assertIn(first, app.transcript)
                    await submit("/investigations stop all")
                    self.assertTrue(app.busy)
                    self.assertEqual(len(captured), 3)
                    self.assertFalse(app.pending_tasks)
                    await submit("/investigations stop " + first)
                    await TuiTests.until(self, pilot, lambda: not app.busy and not panel.display)
                    self.assertFalse(app.cancel_event.is_set())
                    self.assertFalse(app.pending_tasks)
                    self.assertEqual(len(captured), 4)
                    self.assertNotIn("/investigations", json.dumps(app.messages))
                    self.assertNotIn(first, json.dumps(captured[-1]["body"]))
                    self.assertNotIn("abandoned", json.dumps(app.messages))
                    a, b = reports(app.messages)
                    self.assertEqual(a["error"], "investigation stopped by user")
                    self.assertEqual(a["model_calls"], 1)
                    self.assertEqual(b["findings"], "sibling report")
                    self.assertEqual(app.store.load("control"), validate_history(app.messages))
                    self.assertEqual(app.store.loaded_usage["counts"]["outcomes"]["cancelled"], 1)
                    self.assertIsNone(app.store.loaded_usage["pending"])
                    self.assertFalse(app.agent.investigations.snapshot())
            finally:
                release.set()
                app.close()
