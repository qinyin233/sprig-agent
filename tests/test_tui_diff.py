import unittest

from sprig_agent.config import terminal_text
from sprig_agent.tools import Tools
from sprig_agent.tui import ApprovalScreen
from sprig_agent.tui_diff import DiffArea, Hunk, diff_hunks
from tests import test_tui as ui


def write_preview(before, after):
    return terminal_text('WRITE "demo.txt"\n' + Tools._diff("demo.txt", before, after))


class DiffTextTests(unittest.TestCase):
    def test_single_line_unicode_replacement_and_trailing_spaces_keep_literal_text(self):
        before = "[red]城市 北京[/red]  \n"
        after = "[link]城市 南京[/link] \n"
        view = DiffArea(write_preview(before, after), approval=True)
        self.assertEqual(view.hunks, (Hunk(3, 6, 1, 1),))
        self.assertEqual(view.get_line(4).plain, "-" + before.rstrip("\n"))
        self.assertEqual(view.get_line(5).plain, "+" + after.rstrip("\n"))
        self.assertTrue(any(str(span.style) == "reverse" for span in view.get_line(4).spans))
        data = write_preview("城市 北京。\n", "城市 南京。\n")
        view.load_text(data)
        change = next(span for span in view.get_line(4).spans if str(span.style) == "bold underline")
        self.assertEqual(view.get_line(4).plain[change.start:change.end], "北")
        self.assertEqual(view.text, data)
        view.load_text("plain\n+no style\n")
        self.assertFalse(view.get_line(1).spans)
        self.assertFalse(view.headers)

    def test_preserve_markers_and_do_not_parse_edited_content_as_another_hunk(self):
        data = write_preview("-- old\n++ new\n@@ -1 +1 @@\nold", "new\rnext\r")
        view = DiffArea(data, approval=True)
        self.assertEqual(len(view.hunks), 1)
        self.assertEqual((view.hunks[0].deleted, view.hunks[0].added), (4, 2))
        self.assertIn("\\ No newline at end of file", view.text)
        self.assertIn("\\ CR line ending", view.text)
        self.assertIn("\\u000d", view.text)
        self.assertEqual(view.text, data)

    def test_new_file_deletion_zero_counts_and_unpaired_lines(self):
        text = "A\nB\nC\n"
        for old, new, expected in ((None, text, (3, 0)), (text, None, (0, 3)), ("A\nB\n", "C\n", (1, 2))):
            view = DiffArea(write_preview(old, new), approval=True)
            part, = view.hunks
            self.assertEqual((part.added, part.deleted), expected)
            for row in range(part.header + 1, part.end):
                self.assertFalse(any(str(span.style) == "bold underline" for span in view.get_line(row).spans))

    def test_only_complete_file_hunks_get_controls(self):
        valid = write_preview("first\n", "second\n")
        for text in ("COMMAND\n" + valid, "WEB GET example\n" + valid,
                     valid.replace("@@ -1", "@@ -1,80"), valid.replace("+second", "?foo"),
                     valid.replace("@@ -1", "@@ -" + "1" * 7000), valid.replace("--- ", "unknown ")):
            self.assertFalse(diff_hunks(text, approval=True))
        scoped = "User-selected edit scope is test (revision 2).\n" + valid
        self.assertEqual(diff_hunks(scoped, approval=True)[0].header, 4)
        self.assertEqual(len(diff_hunks("记录 ID 10\n" + valid, approval=False)), 1)
        self.assertFalse(diff_hunks(valid[:valid.index("+second")], approval=False))


class ReviewNavigationTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    click = ui.TuiTests.click
    send_text = ui.TuiTests.send_text

    async def pending(self, pilot):
        path = self.root / "review.txt"
        path.write_text(self.old, encoding="utf-8", newline="\n")
        await self.send_text(pilot, "review the change")
        await self.until(pilot, lambda: isinstance(pilot.app.screen, ApprovalScreen))
        return path, pilot.app.screen, pilot.app.screen.query_one("#approval-detail")

    def prepared(self):
        self.old = "".join(f"line {i}\n" for i in range(110))
        self.new = self.old.replace("line 3\n", "line 3 updated   \n").replace("line 102\n", "line 102 updated\n")
        self.provider = ui.ScriptedProvider([ui.call("edit", "edit_file",
            {"path": "review.txt", "old": self.old, "new": self.new}), ui.response()])
        return self.app(self.provider)

    async def test_navigation_keeps_default_denial_even_after_moving_off_approve(self):
        app = self.prepared()
        async with app.run_test(size=(80, 24)) as pilot:
            path, screen, detail = await self.pending(pilot)
            self.assertGreaterEqual(detail.content_size.height, 12)
            self.assertEqual(len(detail.hunks), 2)
            self.assertEqual(screen.focused.id, "reject")
            self.assertIn("+2 −2", str(screen.query_one("#hunk-count").content))
            self.assertEqual(detail.text, screen.description)
            screen.query_one("#approve").focus()
            await self.until(pilot, lambda: screen.focused.id == "approve")
            await pilot.press("alt+p")
            self.assertEqual(screen.focused.id, "reject")
            self.assertGreater(detail.scroll_y, 5)
            self.assertIn("2/2", str(screen.query_one("#hunk-count").content))
            await pilot.press("alt+n")
            self.assertLessEqual(detail.scroll_y, 5)
            self.assertEqual(len(self.provider.calls), 1)
            await pilot.press("enter")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(path.read_bytes(), self.old.encode())

    async def test_pointer_navigation_neither_writes_nor_dismisses_then_fresh_approval_writes(self):
        app = self.prepared()
        async with app.run_test(size=(80, 24)) as pilot:
            path, screen, detail = await self.pending(pilot)
            await self.click(pilot, "#prev-hunk")
            await self.until(pilot, lambda: detail.scroll_y > 5)
            await self.click(pilot, "#next-hunk")
            await self.until(pilot, lambda: detail.scroll_y <= 5)
            self.assertIs(app.screen, screen)
            self.assertEqual(path.read_bytes(), self.old.encode())
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(path.read_bytes(), self.new.encode())

    async def test_guidance_keeps_focus_and_cancels_a_reviewed_edit(self):
        app = self.prepared()
        async with app.run_test(size=(80, 24)) as pilot:
            path, screen, detail = await self.pending(pilot)
            editor = screen.query_one("#approval-task")
            editor.focus()
            editor.load_text("请只解释，不修改")
            await pilot.press("alt+p")
            self.assertIs(screen.focused, editor)
            self.assertGreater(detail.scroll_y, 5)
            await pilot.press("enter")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(path.read_bytes(), self.old.encode())
            self.assertIn("请只解释，不修改", str(self.provider.calls[-1]))
