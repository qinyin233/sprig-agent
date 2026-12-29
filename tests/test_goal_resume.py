"""Reopening goals must not silently consume a new request budget."""

from contextlib import closing
import unittest
from unittest.mock import patch

from sprig_agent import cli, goals
from sprig_agent.input_inbox import new_input
from sprig_agent.session import SessionStore
from tests import test_settings
from tests.test_tui import response


class SavedGoalCliTests(unittest.TestCase):
    def setUp(self):
        self.case = test_settings.SettingsTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.sessions = self.case.parent / "sessions"
        self.private = "goal-body-visible-only-on-request"
        self.path = self.sessions / "work.json"
        self.invoke(["--chat", "--save-session", "work"], ["/goal " + self.private], calls=1)

    def invoke(self, options, commands=(), *, calls=0, status=0):
        args = ["--no-config", "--model", "test", "--base-url", "http://localhost/v1",
                "--session-dir", str(self.sessions), *options]
        with (
            patch.object(cli.sys.stdin, "isatty", return_value=True),
            patch("builtins.input", side_effect=[*commands, "/exit"]),
            patch.object(cli, "approve", return_value=False) as approve,
            patch.object(cli, "Provider") as model,
        ):
            model.return_value.complete.return_value = response("answer")
            code, out, error = self.case.invoke(args)
        approve.assert_not_called()
        self.assertEqual(model.return_value.complete.call_count, calls)
        self.assertEqual(code, status, error)
        if model.called:
            self.config = model.call_args.args[0]
        return out

    def test_reopening_an_interrupted_goal_preserves_the_checkpoint_until_explicit_resume(self):
        with closing(SessionStore(self.sessions, self.config)) as store:
            rows = store.load("work")
            # The process stopped after checkpointing the objective, before a reply.
            store.save("work", rows[:2])
        original = self.path.read_bytes()
        for args in (["--resume", "work"], ["--resume", "work", "   "], ["--chat", "--resume", "work"]):
            with self.subTest(args=args):
                output = self.invoke(args, status=0 if "--chat" in args else 2)
                self.assertIn("interrupted", output)
                self.assertIn("No model request sent", output)
                self.assertNotIn(self.private, output)
                self.assertEqual(self.path.read_bytes(), original)
        output = self.invoke(["--chat", "--resume", "work"], ["/goal", "/goal resume"], calls=1)
        self.assertIn(self.private, output)
        with closing(SessionStore(self.sessions, self.config)) as store:
            state = goals.goal_state(store.load("work"))
        self.assertEqual((state.status, state.runs, state.steps, state.interrupted), ("review", 2, 1, 1))

    def test_goal_review_and_confirmation_are_local_and_a_new_task_is_explicit(self):
        self.assertIn("review", self.invoke(["--resume", "work"], status=2))
        self.assertIn("done", self.invoke(["--chat", "--resume", "work"], ["/goal done"]))
        self.assertIn("done", self.invoke(["--resume", "work"], status=2))
        self.invoke(["--resume", "work", "new request"], calls=1)
        self.invoke(["--chat", "--resume", "work", "another request"], calls=1)
        self.invoke(["--chat", "--resume", "work"], ["/continue"], calls=1)
        with closing(SessionStore(self.sessions, self.config)) as store:
            self.assertEqual(goals.goal_state(store.load("work")).status, "done")

    def test_pending_input_blocks_goal_and_task_without_consuming_the_input(self):
        with closing(SessionStore(self.sessions, self.config)) as store:
            store.enqueue_input("work", new_input("pending correction"))
        original = self.path.read_bytes()
        self.assertIn("/pending", self.invoke(["--resume", "work"], status=2))
        self.assertIn("/pending", self.invoke(["--chat", "--resume", "work"], ["/goal resume"]))
        self.invoke(["--resume", "work", "another request"], status=2)
        self.assertEqual(self.path.read_bytes(), original)

    def test_ordinary_session_keeps_its_cli_continuation_behavior(self):
        self.invoke(["--save-session", "ordinary", "plain request"], calls=1)
        self.invoke(["--resume", "ordinary"], calls=1)
        self.invoke(["--chat", "--resume", "ordinary"], calls=1)
