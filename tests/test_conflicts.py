"""Operate on literal marker text without running Git, a model or staged-file operations."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from sprig_agent import cli
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.completion import file_candidates
from sprig_agent.conflict_ui import ConflictScreen
from sprig_agent.conflicts import parse, request
from sprig_agent.picker import PickerScreen
from sprig_agent.tools import Tools
from sprig_agent.tui import ApprovalScreen, TaskInput
from tests import test_tui as ui


A = "<<<<<<< HEAD\nupper\n||||||| ancestor\nold\n=======\nlower\n>>>>>>> other\n"
B = "<<<<<<< move\nleft\n=======\nright\n>>>>>>> upstream\n"
BODY = "intro\n" + A + "separator\n" + B + "tail\n"
NAME = "文件 one.txt"


class ConflictTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / NAME
        self.path.write_bytes(BODY.encode())
        self.config = Config(self.root, "local")
        self.approve = Mock(return_value=True)
        self.cancel = threading.Event()

    def tools(self, **options):
        return self.enterContext(closing(Tools(replace(self.config, **options), self.approve, self.cancel)))

    def apply(self, tools, choices, page=None, path=NAME):
        if page is None:
            page = tools.change_action("resolve", target=path)
        return tools.change_action("resolve", target=f"--apply {choices} {page['snapshot']} {path}")

    def test_literal_paths_and_selection_syntax(self):
        self.assertEqual(request("-- --apply literal").path, "--apply literal")
        token = "a" * 64
        query = request(f"--show 2:17 {token} {NAME}")
        self.assertEqual((query.path, query.block, query.offset, query.snapshot), (NAME, 2, 17, token))
        for arg in (None, "", "   ", "--bad", "bad\npath", "--show 1 wrong a", f"--show 0 {token} a",
                    f"--apply 1=ours,1=theirs {token} file", f"--apply 1=both;other {token} file",
                    f"--apply 2=other {token} file", f"--apply 1=base {token}",
                    "--apply " + ",".join(f"{n}=ours" for n in range(1, 34)) + f" {token} f"):
            with self.subTest(arg=arg), self.assertRaises(ValueError):
                request(arg)

    def test_markers_width_physical_lines_empty_sides_and_bad_shapes(self):
        wide = B.replace("<" * 7, "<" * 11).replace("=" * 7, "=" * 11).replace(">" * 7, ">" * 11)
        blocks = parse("Title\n=======\n" + wide + A.replace("upper\n", "").replace("old\n", ""), lambda: None)
        self.assertEqual([(b.start, b.end) for b in blocks], [(3, 7), (8, 12)])
        self.assertEqual(blocks[1].base, "")
        self.assertEqual(blocks[1].replacement("both"), "lower\n")
        for source in (A[:25], ">>>>>>> unexpected\n", "||||||| wrong\n", A.replace("upper", B),
                       B.replace("=======", "========"), B.replace("=======", "======= payload"),
                       A.replace("old", "||||||| duplicate"), B.replace("<<<<<<<", "<" * 65), B * 129):
            with self.subTest(length=len(source)), self.assertRaises(ValueError):
                parse(source, lambda: None)

    def test_byte_exact_resolve_and_independent_undo_redo(self):
        raw = ("\ufeff" + A.replace("\n", "\r\n") + "between\r" + B.rstrip("\n")).encode()
        self.path.write_bytes(raw)
        tools = self.tools()
        with patch("subprocess.Popen", side_effect=AssertionError("no commands")):
            view = tools.change_action("resolve", target=NAME)
            self.assertEqual((view["start"], view["end"], view["total"]), (1, 7, 2))
            self.assertTrue(view["base"])
            self.approve.assert_not_called()
            result = self.apply(tools, "2=both,1=base", view)
        self.assertEqual((result["resolved"], result["remaining"]), (2, 0))
        self.assertTrue(result["approved"])
        self.approve.assert_called_once()
        self.assertIn("RESOLVE", self.approve.call_args.args[0])
        expected = "\ufeffold\r\nbetween\rleft\nright\n".encode()
        self.assertEqual(self.path.read_bytes(), expected)
        self.assertEqual(tools.change_action("resolve", target=NAME), {"total": 0})
        self.assertTrue(tools.change_action("undo")["changed"])
        self.assertEqual(self.path.read_bytes(), raw)
        self.assertIn("redo", self.apply(tools, "1=theirs")["error"])
        self.assertTrue(tools.change_action("redo")["changed"])
        self.assertEqual(self.path.read_bytes(), expected)
        self.assertEqual(self.approve.call_count, 3)

    def test_one_selection_leaves_the_other_block_and_expires_previous_read_handles(self):
        tools = self.tools()
        old = tools.read_file(NAME)["read_id"]
        initial = tools.change_action("resolve", target=NAME)
        second = tools.change_action("resolve", target=f"--show 2 {initial['snapshot']} {NAME}")
        self.assertEqual(second["text"], B)
        self.assertFalse(second["base"])
        for bad in ("3=ours", "1=ours,2=base"):
            self.assertIn("error", self.apply(tools, bad, initial))
        self.approve.assert_not_called()
        result = self.apply(tools, "1=theirs", initial)
        self.assertTrue(result["changed"])
        self.assertEqual((result["resolved"], result["remaining"]), (1, 1))
        self.assertEqual(self.path.read_text(), BODY.replace(A, "lower\n"))
        self.assertIsNone(tools.read_versions.resolve(old, (NAME,)))
        self.assertIn("snapshot", self.apply(tools, "1=ours", initial)["error"])
        self.approve.assert_called_once()
        self.assertTrue(self.apply(tools, "1=ours")["changed"])
        self.assertEqual(self.path.read_text(), BODY.replace(A, "lower\n").replace(B, "left\n"))

    def test_pagination_is_bounded_and_revalidated_and_controls_are_escaped(self):
        content = A.replace("upper", "\x1b[31m\u202e" + "中文" * 300)
        self.path.write_bytes(content.encode())
        tools = self.tools(max_output=256)
        text, target = "", NAME
        for _ in range(100):
            page = tools.change_action("resolve", target=target)
            self.assertLessEqual(len(json.dumps(page, ensure_ascii=False).encode()), 256)
            text += page["text"]
            if page["next"] is None:
                break
            self.assertGreater(page["next"], page["offset"])
            target = f"--show 1:{page['next']} {page['snapshot']} {NAME}"
        self.assertEqual(text, content.replace("\x1b", "\\u001b").replace("\u202e", "\\u202e"))
        self.path.write_bytes(BODY.encode())
        self.assertIn("snapshot", tools.change_action("resolve", target=target)["error"])
        self.approve.assert_not_called()

    def test_snapshot_is_bound_to_identity_path_jobs_and_session(self):
        tools = self.tools()
        view = tools.change_action("resolve", target=NAME)
        (self.root / "other.txt").write_bytes(BODY.encode())
        self.assertIn("snapshot", self.apply(tools, "1=both", view, "other.txt")["error"])
        (self.root / "other.txt").replace(self.path)
        self.assertIn("snapshot", self.apply(tools, "1=both", view)["error"])
        for obj, attr in ((tools.jobs, "revision"), (tools, "_conversation_version")):
            before = tools.change_action("resolve", target=NAME)
            setattr(obj, attr, getattr(obj, attr) + 1)
            self.assertIn("snapshot", self.apply(tools, "1=ours", before)["error"])
        self.approve.assert_not_called()

    def test_read_only_and_disabled_permissions_never_allow_a_write(self):
        for opts in ({"read_only": True}, {"disabled_tools": ("edit_lines",)}, {"disabled_tools": ("edit_file",)}):
            tools = self.tools(**opts)
            view = tools.change_action("resolve", target=NAME)
            self.assertEqual(view["total"], 2)
            self.assertIn("error", self.apply(tools, "2=ours", view))
        tools = self.tools(disabled_tools=("read_file",))
        self.assertIn("disabled", tools.change_action("resolve", target=NAME)["error"])
        self.approve.assert_not_called()
        self.assertEqual(self.path.read_text(), BODY)

    def test_closed_paths_hidden_suffix_and_non_text_are_refused_before_any_display(self):
        key = "private-value-for-local-test"
        tools = self.tools(api_key=key, excluded_paths=("ignored.txt",))
        for name in (".env", ".git/config", "../file", "ignored.txt", "does-not-exist.txt"):
            self.assertIn("error", tools.change_action("resolve", target=name))
        for payload in (b"\x00", b"\xff", b"x" * (512 * 1024), key.encode(), b"\n<<<<<<< incomplete\n"):
            self.path.write_bytes(BODY.encode() + payload)
            result = tools.change_action("resolve", target=NAME)
            self.assertIn("error", result)
            self.assertNotIn(key, json.dumps(result))
            self.assertNotIn("upper", json.dumps(result))
        self.approve.assert_not_called()

    def test_no_approval_or_external_change_during_approval_keeps_the_actual_file(self):
        tools = self.tools()
        self.approve.return_value = False
        self.assertFalse(self.apply(tools, "1=ours")["approved"])
        self.assertEqual(self.path.read_text(), BODY)
        self.approve.side_effect = lambda _: self.path.write_bytes(b"external\n") > 0
        self.assertIn("changed", self.apply(tools, "1=ours")["error"])
        self.assertEqual(self.path.read_bytes(), b"external\n")
        self.assertFalse(tools.history.state["records"])

    def test_job_or_cancellation_during_approval_stops_the_write(self):
        tools = self.tools()
        with patch.object(tools.jobs, "unsettled", return_value=True):
            self.assertIn("wait", tools.change_action("resolve", target=NAME)["error"])
        def start_job(_):
            tools.jobs.revision += 1
            return True
        self.approve.side_effect = start_job
        self.assertIn("snapshot", self.apply(tools, "1=both")["error"])
        self.approve.side_effect = lambda _: self.cancel.set() or True
        with self.assertRaises(KeyboardInterrupt):
            self.apply(tools, "1=ours")
        self.assertEqual(self.path.read_text(), BODY)
        self.assertFalse(tools.history.state["records"])

    def test_resolved_markers_can_still_leave_a_parser_error(self):
        tools = self.tools()
        path = "program.py"
        (self.root / path).write_bytes(B.replace("left", "def broken(:").encode())
        row = self.apply(tools, "1=ours", path=path)
        self.assertEqual(row["remaining"], 0)
        self.assertTrue(row["changed"])
        self.assertEqual(row["syntax_error"]["line"], 1)
        self.assertNotIn("broken", json.dumps(row))

    def test_incomplete_backup_after_write_is_never_reported_as_clean(self):
        tools = self.tools()
        with patch.object(tools.history, "complete", side_effect=OSError("private-path")):
            result = self.apply(tools, "1=theirs")
        self.assertTrue(result["approved"])
        self.assertFalse(result["changed"])
        self.assertEqual(result["outcome"], "uncertain")
        self.assertNotIn("private-path", result["error"])
        self.assertIn("pending", self.apply(tools, "1=theirs")["error"])
        self.approve.assert_called_once()

    def test_malformed_markers_and_exclusion_changed_at_approval_are_rejected(self):
        tools = self.tools()
        self.path.write_bytes((A + "<<<<<<< incomplete\n").encode())
        self.assertIn("error", tools.change_action("resolve", target=NAME))
        self.approve.assert_not_called()
        self.path.write_bytes(A.encode())
        self.approve.side_effect = lambda _: (self.root / ".sprigignore").write_bytes(b"*.txt\n") > 0
        self.assertIn("error", self.apply(tools, "1=theirs"))
        self.assertEqual(self.path.read_bytes(), A.encode())

    def test_cli_local_views_and_changes_never_send_content_or_call_the_provider(self):
        tools = self.tools()
        provider, emitted = Mock(), []
        agent = Agent(self.config, provider, tools, emitted.append)
        history = [{"role": "user", "content": "Before"}]
        def commands():
            yield "/resolve " + NAME
            page = next(json.loads(line) for line in emitted if line.startswith("{") and "snapshot" in line)
            yield "/resolve --apply 1=ours " + page["snapshot"] + " " + NAME
            yield "/exit"
        with patch("builtins.input", side_effect=commands()):
            status = cli.chat(agent, None, history, emitted.append, autostart=False)
        self.assertEqual(status, 2)
        provider.complete.assert_not_called()
        self.assertEqual(self.path.read_text(), BODY.replace(A, "upper\n"))
        self.assertIn("resolve", history[-1]["content"])
        self.assertNotIn("upper", str(history))
        self.assertNotIn("lower", str(history))
        self.assertTrue(all(item["function"]["name"] != "resolve" for item in agent.schemas))
        self.assertIn("error", tools.execute("resolve", {"target": NAME}))

    @unittest.skipUnless(shutil.which("git"), "Git required to prepare conflict markers")
    def test_real_git_conflict_keeps_the_unmerged_index_and_never_stages(self):
        from tests.test_worktrees import git, init_repo

        parent = init_repo(self.root)
        target = self.root / "base.txt"
        git(self.root, "checkout", "-qb", "incoming-fixture")
        target.write_bytes(b"incoming version\n")
        git(self.root, "commit", "-qam", "incoming")
        git(self.root, "checkout", "-qb", "current-fixture", parent)
        target.write_bytes(b"local version\n")
        (self.root / ".gitattributes").write_bytes(b"base.txt conflict-marker-size=11\n")
        git(self.root, "add", "--", ".gitattributes")
        git(self.root, "commit", "-qam", "current")
        git(self.root, "config", "merge.conflictStyle", "diff3")
        with self.assertRaises(AssertionError):
            git(self.root, "merge", "--no-edit", "incoming-fixture")
        stages = git(self.root, "ls-files", "-u", "--", "base.txt")
        self.assertEqual(len(stages.splitlines()), 3)
        original = target.read_bytes()
        self.assertTrue(original.startswith(b"<" * 11))
        tools = self.tools()
        page = tools.change_action("resolve", target="base.txt")
        self.assertTrue(page["base"])
        self.assertTrue(self.apply(tools, "1=both", page, "base.txt")["changed"])
        self.assertEqual(target.read_bytes(), b"local version\nincoming version\n")
        self.assertEqual(git(self.root, "ls-files", "-u", "--", "base.txt"), stages)
        self.assertTrue(tools.change_action("undo")["changed"])
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(git(self.root, "ls-files", "-u", "--", "base.txt"), stages)


class ConflictTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    click = ui.TuiTests.click
    send = ui.TuiTests.send_text

    async def test_tab_picks_a_literal_flag_like_path_without_opening_or_editing_it(self):
        provider = ui.ScriptedProvider([])
        name = "--apply notes.txt"
        (self.root / name).write_bytes(BODY.encode())
        app = self.app(provider)
        with patch("sprig_agent.picker.file_candidates", side_effect=lambda *args: file_candidates(*args, seconds=5)):
            async with app.run_test(size=(80, 24)) as pilot:
                editor = app.query_one("#task", TaskInput)
                editor.load_text("/resolve notes")
                editor.focus()
                await pilot.press("tab")
                await self.until(pilot, lambda: isinstance(app.screen, PickerScreen) and name in app.screen.values)
                await pilot.press("enter")
                await self.until(pilot, lambda: not isinstance(app.screen, PickerScreen))
                self.assertEqual(editor.text, "/resolve -- " + name)
                self.assertFalse(app.busy)
                self.assertFalse(provider.calls)
                self.assertFalse(app.tools.history.state["records"])

    async def test_enter_opens_review_and_only_the_complete_approved_diff_writes(self):
        provider = ui.ScriptedProvider([])
        path = self.root / NAME
        path.write_bytes(BODY.encode())
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            await self.send(pilot, "/resolve " + NAME)
            await self.until(pilot, lambda: not app.busy and isinstance(app.screen, ConflictScreen))
            screen = app.screen
            self.assertIn("upper", screen.query_one("#conflict-text").text)
            await pilot.press("3", "alt+right")
            await self.until(pilot, lambda: not app.busy and screen.page["block"] == 2)
            self.assertEqual(screen.chosen, {1: "base"})
            self.assertTrue(screen.query_one("#conflict-base").disabled)
            await self.click(pilot, "#conflict-both")
            self.assertEqual(screen.chosen, {1: "base", 2: "both"})
            await pilot.press("v")
            self.assertEqual(screen.query_one("#conflict-text").text, "left\nright\n")
            await pilot.press("v")
            self.assertIn("=======", screen.query_one("#conflict-text").text)
            self.assertEqual(path.read_bytes(), BODY.encode())
            await pilot.press("ctrl+enter")
            await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen))
            self.assertIn("RESOLVE", app.screen.description)
            self.assertIn("upper", app.screen.description)
            self.assertIn("right", app.screen.description)
            self.assertEqual(path.read_bytes(), BODY.encode())
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(path.read_text(), BODY.replace(A, "old\n").replace(B, "left\nright\n"))
            self.assertEqual(len(app.tools.history.state["records"]), 1)
            self.assertFalse(provider.calls)
            self.assertNotIn("upper", str(app.messages))
            self.assertEqual(app.last_status, 2)

    async def test_stale_page_drops_selections_and_escape_preserves_a_draft(self):
        self.config = replace(self.config, max_output=256)
        provider = ui.ScriptedProvider([])
        path = self.root / NAME
        path.write_bytes(BODY.replace("upper", "upper" * 100).encode())
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.query_one("#task", TaskInput)
            editor.load_text("retain this draft")
            app.start(local=("conflict-review", {"target": NAME}))
            await self.until(pilot, lambda: not app.busy and isinstance(app.screen, ConflictScreen))
            screen = app.screen
            await pilot.press("1")
            await self.click(pilot, "#conflict-more")
            await self.until(pilot, lambda: not app.busy and screen.page["offset"] > 0)
            self.assertTrue(screen.chosen)
            path.write_bytes(B.encode())
            await self.click(pilot, "#conflict-back")
            await self.until(pilot, lambda: not app.busy and screen.page is None)
            self.assertFalse(screen.chosen)
            self.assertFalse(screen.query_one("#conflict-text").text)
            self.assertTrue(screen.query_one("#conflict-review").disabled)
            await self.click(pilot, "#conflict-refresh")
            await self.until(pilot, lambda: not app.busy and screen.page and screen.page["total"] == 1)
            await pilot.press("escape")
            await self.until(pilot, lambda: not isinstance(app.screen, ConflictScreen))
            self.assertEqual(editor.text, "retain this draft")
            self.assertFalse(provider.calls)
            self.assertEqual(path.read_bytes(), B.encode())

    async def test_read_only_has_no_live_choice_or_approval(self):
        self.config = replace(self.config, read_only=True)
        provider = ui.ScriptedProvider([])
        (self.root / NAME).write_bytes(BODY.encode())
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            await self.send(pilot, "/resolve " + NAME)
            await self.until(pilot, lambda: not app.busy and isinstance(app.screen, ConflictScreen))
            await pilot.press("1", "ctrl+enter")
            self.assertTrue(app.screen.query_one("#conflict-review").disabled)
            self.assertFalse(app.screen.chosen)
            await pilot.press("escape")
            self.assertFalse(app.tools.history.state["records"])
            self.assertFalse(provider.calls)
