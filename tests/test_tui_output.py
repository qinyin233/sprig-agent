"""Interact with real Textual controls, including the small-terminal layout."""
from dataclasses import replace
import unittest

from rich.cells import cell_len

from sprig_agent.tui import ApprovalScreen
from sprig_agent.tui_output import FindInput, OutputSearch, Transcript
from tests import test_tui as ui


class ReadingTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    click = ui.TuiTests.click
    send_text = ui.TuiTests.send_text

    async def test_resize_and_manual_override_leave_room_for_input(self):
        app = self.app(ui.ScriptedProvider([]))
        async with app.run_test(size=(80, 24)) as pilot:
            panel = app.query_one("#sidebar")
            self.assertFalse(panel.display)
            self.assertGreaterEqual(app.query_one(Transcript).size.height, 14)
            editor = app.query_one("#task")
            editor.load_text("不要发送")
            buttons = [app.query_one("#" + key).region for key in
                       ("send", "files", "expand-paste", "cancel", "toggle-sidebar")]
            self.assertEqual(len({r.y for r in buttons}), 1)
            self.assertTrue(all(0 <= r.x < r.right <= 80 and r.bottom <= 24 for r in buttons))
            await pilot.resize_terminal(110, 32)
            await self.until(pilot, lambda: panel.display)
            await pilot.press("ctrl+b")
            self.assertFalse(panel.display)
            await pilot.resize_terminal(140, 36)
            self.assertFalse(panel.display)
            await self.click(pilot, "#toggle-sidebar")
            self.assertTrue(panel.display)
            self.assertEqual(editor.text, "不要发送")

    async def test_small_readonly_header_preserves_safety_and_bounds_long_labels(self):
        self.config = replace(self.config, read_only=True, fast=True, model="模型" * 90,
                              base_url="https://" + "a" * 60 + ".example/v1")
        app = self.app(ui.ScriptedProvider([]))
        async with app.run_test(size=(48, 18)):
            lines = app._context_label().splitlines()
            self.assertEqual(len(lines), 2)
            self.assertTrue(all(cell_len(line) <= 46 for line in lines))
            self.assertIn("快速", lines[0])
            self.assertIn("只读模式", lines[1])
            self.assertIn("已禁用", app.transcript)
            self.assertNotIn("命令没有沙箱", app.transcript)

    async def test_held_reader_survives_new_lines_then_rejoins_stream(self):
        app = self.app(ui.ScriptedProvider([]))
        async with app.run_test(size=(80, 24)) as pilot:
            view = app.query_one(Transcript)
            app.append("".join(f"{number:04d} 信息\n" for number in range(140)))
            await self.until(pilot, lambda: view.max_scroll_y > 0 and view.is_vertical_scroll_end)
            view.scroll_to(y=20, animate=False)
            latest = app.query_one("#latest-output")
            await self.until(pilot, lambda: latest.display)
            top = view.index_at_top()
            app.append("新行\n" * 8)
            await pilot.pause()
            self.assertEqual(view.index_at_top(), top)
            self.assertFalse(view.following)
            await self.click(pilot, "#latest-output")
            await self.until(pilot, lambda: not latest.display and view.is_vertical_scroll_end)
            app.append("新行\n" * 5)
            await self.until(pilot, lambda: view.is_vertical_scroll_end)
            self.assertIs(app.focused, app.query_one("#task"))

    async def test_find_is_literal_case_insensitive_and_never_submits_the_draft(self):
        provider = ui.ScriptedProvider([])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.query_one("#task")
            editor.load_text("unsent")
            view = app.query_one(Transcript)
            app.append("a[b]*\n" + "中间\n" * 50 + "A[B]*\n" + "末尾\n" * 50)
            await pilot.press("ctrl+f")
            query = app.query_one(FindInput)
            self.assertIs(app.focused, query)
            # A focus border must not consume the only row in the search bar.
            self.assertEqual(query.content_region.height, 1)
            self.assertIn("查找当前输出", query.render_line(0).text)
            query.value = "A[b]*"
            await self.until(pilot, lambda: view.selected_text == "A[B]*")
            self.assertIn("A[b]*", query.render_line(0).text)
            self.assertEqual(str(app.query_one("#find-count").content), "2/2")
            await pilot.press("enter")
            self.assertEqual(view.selected_text, "a[b]*")
            await pilot.press("shift+enter")
            self.assertEqual(view.selected_text, "A[B]*")
            await pilot.press("ctrl+enter")
            self.assertEqual(view.selected_text, "a[b]*")
            await self.click(pilot, "#find-prev")
            await self.until(pilot, lambda: view.selected_text == "A[B]*")
            query.value = ""
            await self.until(pilot, lambda: not view.selected_text)
            await pilot.press("escape")
            self.assertIs(app.focused, editor)
            self.assertFalse(view.following)
            await pilot.press("alt+end")
            await self.until(pilot, lambda: view.following and view.is_vertical_scroll_end)
            self.assertEqual(editor.text, "unsent")
            self.assertFalse(provider.calls)

    async def test_small_stream_updates_reuse_the_cropped_transcript_document(self):
        app = self.app(ui.ScriptedProvider([]))
        app.TRANSCRIPT_LIMIT = 1200
        async with app.run_test(size=(80, 24)) as pilot:
            app._reset_output()
            view = app.query_one(Transcript)
            editor = app.query_one("#task")
            editor.load_text("保留草稿")
            marker = app.TRANSCRIPT_MARKER
            raw = ("🙂中文 one\nabc\n\n" * 100)[-app.TRANSCRIPT_LIMIT:]
            app.append(raw)
            await pilot.pause()
            document = view.document
            for chunk in ("a", "b🙂", "\n\n", "中文" * 12, "!\n", "tail\n") * 4:
                app.append(chunk)
                raw += chunk
                self.assertIs(view.document, document)
                self.assertEqual(view.text, marker + raw[-(app.TRANSCRIPT_LIMIT - len(marker)):])
                self.assertEqual(view.text, app.transcript)
            await pilot.pause()
            self.assertTrue(view.following and view.is_vertical_scroll_end)
            self.assertEqual(editor.text, "保留草稿")
            wrapped = view.wrapped_document.lines
            view.load_text(app.transcript)
            self.assertEqual(view.wrapped_document.lines, wrapped)
            app.append("x" * 1500)
            self.assertEqual(view.text, marker + "x" * (app.TRANSCRIPT_LIMIT - len(marker)))
            self.assertEqual(view.text, app.transcript)
            app.append("末尾")
            self.assertEqual(view.text, app.transcript)

    async def test_prefix_eviction_moves_anchor_and_selection_and_clears_lost_match(self):
        app = self.app(ui.ScriptedProvider([]))
        app.TRANSCRIPT_LIMIT = 1200
        async with app.run_test(size=(80, 24)) as pilot:
            view = app.query_one(Transcript)
            app.append("".join(f"{row:04d} abcdefg.\n" for row in range(140)))
            await self.click(pilot, "#find-output")
            query = app.query_one(FindInput)
            query.value = "0099"
            await self.until(pilot, lambda: view.selected_text == "0099")
            line = view.text[view.index_at_top():].splitlines()[0]
            app.append("incoming\n" * 4)
            await pilot.pause()
            self.assertEqual(view.text[view.index_at_top():].splitlines()[0], line)
            self.assertEqual(view.selected_text, "0099")
            app.append("xxxxxxxxx\n" * 100)
            await self.until(pilot, lambda: not view.selected_text)
            self.assertEqual(str(app.query_one("#find-count").content), "无匹配")
            app.append("0099 one 0099 two\n")
            await pilot.pause()
            self.assertEqual(str(app.query_one("#find-count").content), "0/2")
            self.assertFalse(view.selected_text)
            await pilot.press("enter")
            self.assertEqual(str(app.query_one("#find-count").content), "1/2")
            self.assertEqual(view.selected_text, "0099")
            query.value = "显示已裁剪"
            await self.until(pilot, lambda: str(app.query_one("#find-count").content) == "无匹配")
            self.assertEqual(view.text, app.transcript)
            self.assertEqual(len(view.text), 1200)

    async def test_rebinding_disabled_defaults_and_session_reset(self):
        self.config = replace(self.config, tui_sidebar=False, tui_keybindings=(
            ("toggle_sidebar", ("ctrl+f",)), ("find_output", ("f7",)), ("latest_output", ())))
        app = self.app(ui.ScriptedProvider([]))
        async with app.run_test(size=(125, 36)) as pilot:
            panel = app.query_one("#sidebar")
            self.assertFalse(panel.display)
            await pilot.press("ctrl+f")
            self.assertTrue(panel.display)
            self.assertFalse(app.query_one(OutputSearch).display)
            await pilot.press("f7")
            query = app.query_one(FindInput)
            query.value = "confidential term"
            await pilot.press("alt+end")
            self.assertTrue(app.query_one(OutputSearch).display)
            app._reset_output()
            await pilot.pause()
            self.assertEqual(query.value, "")
            self.assertFalse(app.query_one(OutputSearch).display)
            self.assertTrue(app.query_one(Transcript).following)
            self.assertEqual(app.query_one(Transcript).text, "")

    async def test_reading_keys_do_not_intercept_an_approval_or_grant_it(self):
        path = self.root / "a.txt"
        path.write_text("old", encoding="utf-8")
        provider = ui.ScriptedProvider([ui.call("edit", "edit_file",
            {"path": "a.txt", "old": "old", "new": "new"}), ui.response()])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            await self.send_text(pilot, "edit")
            await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen))
            await pilot.resize_terminal(110, 32)
            await pilot.press("ctrl+f", "ctrl+b", "alt+end")
            self.assertIsInstance(app.screen, ApprovalScreen)
            self.assertFalse(app.query_one(OutputSearch).display)
            self.assertEqual(len(provider.calls), 1)
            await self.click(pilot, "#reject")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(path.read_text(encoding="utf-8"), "old")
