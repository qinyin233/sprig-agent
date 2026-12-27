"""Human control and provider boundaries for interactive goals."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from textual.widgets import TextArea

from sprig_agent import cli, goals
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.session import SessionError, validate_history
from sprig_agent.tools import Tools
from tests import test_tui as fixture
from tests.test_requirement_edits import edit


class GoalChatTests(unittest.TestCase):
    def test_chat_budget_and_confirmation_are_explicit(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = Config(Path(directory), "fixture", max_steps=1)
            provider = fixture.ScriptedProvider([fixture.call('read', 'read_file', {'path': 'test.txt'}),
                                                fixture.response(), fixture.response()])
            output, saved = [], []
            commands = ['/goal fix this', '/goal', '/goal pause', '/goal resume', '/goal edit now finish',
                        '/goal done', '/goal', '/goal clear', '/exit']
            with closing(Tools(cfg, lambda _: self.fail("no actions expected"))) as tools:
                agent = Agent(cfg, provider, tools, output.append, checkpoint=lambda rows: saved.append(list(rows)))
                with patch("builtins.input", side_effect=commands):
                    self.assertEqual(cli.chat(agent, None, None, output.append), 0)
            self.assertEqual(len(provider.calls), 3)
            self.assertTrue(any('paused · step_limit' in text for text in output))
            self.assertTrue(any('done · answer' in text for text in output))
            self.assertIsNone(goals.goal_state(saved[-1]))
            self.assertEqual(goals.goal_state(saved[-2]).revision, 2)
            self.assertEqual(validate_history(saved[-1]), saved[-1])
            self.assertNotIn('/goal', json.dumps(provider.calls))

    def test_local_control_syntax_does_not_fall_through_to_a_task(self):
        for text in ('resume foo', 'edit', 'start', 'clear x', 'pause now', 'done yes', 'show extra'):
            with self.subTest(command=text), self.assertRaises(ValueError):
                goals.command(text)
        self.assertEqual(goals.command('start clear x'), ('start', 'clear x'))
        self.assertEqual(goals.command('edit part one\n/goal clear'), ('edit', 'part one\n/goal clear'))
        for text in ('/goal ', '/goal clear ', '/goal resume ', 'prefix /goal start '):
            self.assertIsNone(goals.work_prefix(text))
        self.assertEqual(goals.work_prefix(' /goal start x'), ' /goal start ')

    def test_compact_status_respects_utf8_bound(self):
        task, run = goals.begin([], 'start', '字' * 1300, 17)
        rows = [{'role': 'system', 'content': 'system'},
                {'role': 'user', 'content': task, goals.GOAL_KEY: run.marker()}]
        for zh in (True, False):
            for active in (None, 3):
                display = goals.describe(rows, 256, zh=zh, running=active)
                self.assertLessEqual(len(display.encode()), 256)
                self.assertTrue(display.endswith('…'))


class GoalTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.TuiTests.setUp
    asyncSetUp = fixture.TuiTests.asyncSetUp
    app = fixture.TuiTests.app
    until = fixture.TuiTests.until
    click = fixture.TuiTests.click
    send_text = fixture.TuiTests.send_text

    async def test_enter_show_button_edit_done_and_clear_preserve_draft(self):
        provider = fixture.ScriptedProvider([fixture.response(), fixture.response()])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            await self.send_text(pilot, '/goal 检查测试')
            await self.until(pilot, lambda: not app.busy and len(provider.calls) == 1)
            self.assertEqual(goals.goal_state(app.messages).text, '检查测试')
            self.assertIn('待你确认', app.transcript)
            editor = app.query_one('#task', TextArea)
            self.assertEqual(editor.text, '')
            editor.load_text('draft')
            await self.click(pilot, '#goal')
            self.assertEqual(editor.text, 'draft')
            await self.send_text(pilot, '/goal edit 查看结果')
            await self.until(pilot, lambda: not app.busy and len(provider.calls) == 2)
            await self.send_text(pilot, '/goal done')
            self.assertEqual(goals.goal_state(app.messages).status, 'done')
            self.assertIn('用户已确认', app.transcript)
            await self.send_text(pilot, '/goal clear')
            self.assertIsNone(goals.goal_state(app.messages))
            self.assertEqual(len(provider.calls), 2)
            self.assertEqual(editor.text, '')

    async def test_pause_and_explicit_resume_do_not_replay_stale_write(self):
        entered = threading.Event()
        class Slow(fixture.ScriptedProvider):
            def complete(provider, messages, tools, on_text=None):
                if entered.is_set():
                    return super().complete(messages, tools, on_text)
                entered.set()
                app.cancel_event.wait(8)
                return edit('stale', 'never', '', 'x')
        provider = Slow([fixture.response()])
        app = self.app(provider)
        async with app.run_test(size=(96, 26)) as pilot:
            await self.send_text(pilot, '/goal do it')
            await self.until(pilot, entered.is_set)
            await self.send_text(pilot, '/goal')
            self.assertIn('目标 · 执行中', app.transcript)
            await self.send_text(pilot, '/goal pause')
            await self.until(pilot, lambda: not app.busy)
            self.assertFalse((self.root / 'never').exists())
            self.assertEqual(goals.goal_state(app.messages).reason, 'cancelled')
            self.assertFalse(app.pending_tasks)
            await self.send_text(pilot, '/goal resume')
            await self.until(pilot, lambda: not app.busy and len(provider.calls) == 1)
            self.assertEqual(goals.goal_state(app.messages).runs, 2)
            self.assertNotIn('stale', json.dumps(provider.calls))
            self.assertFalse(app.goal_busy)

    async def test_enter_steering_wins_during_goal(self):
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        class Slow(fixture.ScriptedProvider):
            def complete(provider, messages, tools, on_text=None):
                if not entered.is_set():
                    entered.set()
                    release.wait(8)
                    return edit('old', 'no', '', 'not wanted')
                return super().complete(messages, tools, on_text)
        provider = Slow([fixture.response()])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            await self.send_text(pilot, '/goal implement')
            await self.until(pilot, entered.is_set)
            await self.send_text(pilot, '只解释原因')
            release.set()
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(provider.calls[-1][-1]['content'], '只解释原因')
            self.assertEqual(goals.goal_state(app.messages).steps, 2)
            self.assertFalse((self.root / 'no').exists())
            self.assertNotIn('not wanted', json.dumps(app.messages))

    async def test_no_goal_or_failed_save_retains_command_draft_and_no_false_done(self):
        provider = fixture.ScriptedProvider([fixture.response()])
        app = self.app(provider)
        async with app.run_test(size=(94, 28)) as pilot:
            editor = app.query_one('#task', TextArea)
            await self.send_text(pilot, '/goal resume')
            self.assertEqual(editor.text, '/goal resume')
            self.assertFalse(provider.calls)
            await self.send_text(pilot, '/goal read')
            await self.until(pilot, lambda: not app.busy and len(provider.calls) == 1)
            original = app.messages
            def failed(rows):
                app.messages = rows
                raise SessionError('no disk')
            with patch.object(app.agent, 'checkpoint', failed):
                await self.send_text(pilot, '/goal done')
            self.assertIs(app.messages, original)
            self.assertEqual(goals.goal_state(app.messages).status, 'review')
            self.assertEqual(editor.text, '/goal done')
            self.assertEqual(len(provider.calls), 1)
