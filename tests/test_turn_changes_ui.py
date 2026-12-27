"""Interactive turn recovery in a small terminal, with no automatic replay."""
from unittest.mock import patch
import unittest

from textual.widgets import Button, TextArea

from sprig_agent.change_review_ui import ChangeReviewScreen
from sprig_agent.picker import PickerScreen
from sprig_agent.tui import ApprovalScreen
from tests import test_tui as fixture
from tests.test_requirement_edits import edit


class TurnChangesUI(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.TuiTests.setUp
    asyncSetUp = fixture.TuiTests.asyncSetUp
    app = fixture.TuiTests.app
    until = fixture.TuiTests.until
    click = fixture.TuiTests.click
    send_text = fixture.TuiTests.send_text

    async def create(self, app, pilot):
        with patch.object(app.tools, 'approve', return_value=True):
            await self.send_text(pilot, '新建两份文件')
            await self.until(pilot, lambda: not app.busy and len(app.messages) >= 7)
        self.assertEqual(len(app.agent.provider.calls), 3)

    def provider(self):
        return fixture.ScriptedProvider([edit('a', 'a', '', 'hello'), edit('b', 'b', '', 'world'), fixture.response()])

    async def test_picker_review_two_fresh_approvals_and_explicit_redo_keep_draft(self):
        provider = self.provider()
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            await self.create(app, pilot)
            editor = app.query_one('#task', TextArea)
            editor.load_text('DO NOT SEND')
            await self.click(pilot, '#rewind')
            await self.until(pilot, lambda: not app.busy and isinstance(app.screen, PickerScreen))
            await pilot.press('enter')
            await self.until(pilot, lambda: not app.busy and isinstance(app.screen, ChangeReviewScreen))
            screen = app.screen
            self.assertEqual((screen.turn, screen.counts), (2, (2, 0)))
            self.assertIn('+world', screen.query_one('#review-text', TextArea).text)
            self.assertTrue(screen.query_one('#review-redo', Button).disabled)
            self.assertFalse(screen.query_one('#review-undo', Button).disabled)
            await self.click(pilot, '#review-undo')
            await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen))
            self.assertTrue((self.root / 'b').exists())
            await self.click(pilot, '#approve')
            await self.until(pilot, lambda: not (self.root / 'b').exists() and isinstance(app.screen, ApprovalScreen))
            self.assertTrue((self.root / 'a').exists())
            await self.click(pilot, '#approve')
            await self.until(pilot, lambda: not app.busy)
            self.assertFalse((self.root / 'a').exists())
            self.assertEqual(editor.text, 'DO NOT SEND')
            self.assertIn('undo-turn', app.messages[-1]['content'])
            self.assertEqual(app.task_status, 2)
            await self.send_text(pilot, '/rewind 2')
            await self.until(pilot, lambda: not app.busy and isinstance(app.screen, ChangeReviewScreen))
            self.assertEqual(app.screen.counts, (0, 2))
            await self.click(pilot, '#review-redo')
            for name in ('a', 'b'):
                await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen))
                await self.click(pilot, '#approve')
                await self.until(pilot, lambda: (self.root / name).exists())
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual((self.root / 'a').read_bytes(), b'hello')
            self.assertEqual((self.root / 'b').read_bytes(), b'world')
            self.assertEqual(len(provider.calls), 3)

    async def test_external_change_disables_buttons_and_blocks_direct_undo(self):
        provider = self.provider()
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            await self.create(app, pilot)
            (self.root / 'a').write_bytes(b'outside')
            await self.send_text(pilot, '/rewind 2')
            await self.until(pilot, lambda: not app.busy and isinstance(app.screen, ChangeReviewScreen))
            screen = app.screen
            self.assertTrue(screen.query_one('#review-undo', Button).disabled)
            self.assertTrue(screen.query_one('#review-redo', Button).disabled)
            await pilot.press('escape')
            await self.until(pilot, lambda: not isinstance(app.screen, ChangeReviewScreen))
            with patch.object(app.tools, 'approve', return_value=True) as approve:
                await self.send_text(pilot, '/rewind undo 2')
                await self.until(pilot, lambda: not app.busy)
                approve.assert_not_called()
            self.assertEqual((self.root / 'a').read_bytes(), b'outside')
            self.assertEqual((self.root / 'b').read_bytes(), b'world')
            self.assertEqual(len(provider.calls), 3)
