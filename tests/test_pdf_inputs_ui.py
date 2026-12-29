"""Enter and approval workflows in an 80-column terminal."""
import json
import unittest

from sprig_agent.pdf_inputs import PDF_KEY, PdfSelection
from tests import test_tui as ui
from tests import test_mentions as mentions
from tests.test_pdf_inputs import sample_pdf


class PdfInputTuiTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = ui.TuiTests.asyncSetUp
    setUp = ui.TuiTests.setUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    click = ui.TuiTests.click
    send_text = ui.TuiTests.send_text
    ready_picker = mentions.MentionTuiTests.ready_picker

    async def test_page_picker_requires_separate_render_and_send_approvals(self):
        provider = ui.ScriptedProvider([ui.response()])
        (self.root / "colors.pdf").write_bytes(sample_pdf())
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.query_one("#task", ui.TextArea)
            editor.load_text("/pdf --pages 1 2 colors")
            editor.move_cursor(editor.document.end)
            editor.focus()
            await pilot.press("tab")
            await self.ready_picker(pilot)
            await pilot.press("enter")
            await self.until(pilot, lambda: editor.text.endswith(" -- "))
            self.assertEqual(editor.text, "/pdf --pages 1 2 colors.pdf -- ")
            await self.send_text(pilot, editor.text + "explain")
            await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
            first = app.screen
            self.assertIn("NOT SANDBOXED", first.description)
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen) and app.screen is not first)
            self.assertIn("page 1", app.screen.description)
            self.assertIn("page 2", app.screen.description)
            self.assertFalse(provider.calls)
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(len(provider.calls), 1, app.transcript)
            row = next(m for m in provider.calls[0] if PDF_KEY in m)
            self.assertIsNone(row[PDF_KEY].data)
            self.assertEqual(len(row[PDF_KEY].pages), 2)
            self.assertNotIn(PDF_KEY, json.dumps(app.messages))

    async def test_declined_enter_preserves_draft_second_enter_reprompts_and_history_stays_text(self):
        provider = ui.ScriptedProvider([ui.response()])
        (self.root / "colors.pdf").write_bytes(sample_pdf())
        app = self.app(provider, save_session="colors")
        async with app.run_test(size=(80, 24)) as pilot:
            command = "/pdf colors.pdf -- what colors"
            await self.send_text(pilot, command)
            await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
            self.assertIn("hidden", app.screen.description)
            self.assertFalse(provider.calls)
            await pilot.press("escape")
            await self.until(pilot, lambda: not app.busy)
            self.assertFalse(provider.calls)
            editor = app.query_one("#task", ui.TextArea)
            self.assertEqual(editor.text, command)
            editor.focus()
            await pilot.press("enter")
            await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(len(provider.calls), 1, app.transcript)
            self.assertTrue(any(PDF_KEY in row for row in provider.calls[0]))
            self.assertEqual(editor.text, "")
            history = app.store.load("colors")
            self.assertEqual([row["content"] for row in history if row["role"] == "user"], ["what colors"])
            self.assertNotIn(PDF_KEY, json.dumps(history))
            self.assertNotIn("JVBERi0", app.transcript)

    async def test_tab_only_selects_path_and_inserts_separator(self):
        provider = ui.ScriptedProvider([])
        (self.root / "colors and shapes.pdf").write_bytes(sample_pdf())
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.query_one("#task", ui.TextArea)
            editor.load_text("/pdf colors")
            editor.move_cursor(editor.document.end)
            editor.focus()
            await pilot.press("tab")
            await self.ready_picker(pilot)
            await pilot.press("enter")
            await self.until(pilot, lambda: editor.text != "/pdf colors")
            self.assertEqual(editor.text, "/pdf colors and shapes.pdf -- ")
            await pilot.press("enter")
            self.assertFalse(provider.calls)
            self.assertFalse(app.busy)

    async def test_initial_task_requires_approval_and_escape_cancels(self):
        provider = ui.ScriptedProvider([])
        (self.root / "colors.pdf").write_bytes(sample_pdf())
        app = self.app(provider, task="question", initial_pdf=PdfSelection("colors.pdf"))
        async with app.run_test(size=(80, 24)) as pilot:
            await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
            await pilot.press("escape")
            await self.until(pilot, lambda: not app.busy)
            self.assertFalse(provider.calls)
