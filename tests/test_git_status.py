"""Exercise approved status against real, independently owned Git checkouts."""

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from sprig_agent.config import Config
from sprig_agent.git_status import _empty_side_state, _side_patch, diff_arguments
from sprig_agent.tools import Tools


@unittest.skipUnless(shutil.which("git"), "requires Git")
class GitStatusTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.parent = Path(directory.name).resolve()
        self.repo = self.parent / "local 测试"
        self.repo.mkdir()
        self.env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
                        GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                        GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")
        self.git("init", "-q")
        (self.repo / "src").mkdir()
        self.put("src/example.txt", "base\n")
        self.put("other.txt", "outside scope\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.approvals = []

    def put(self, path, text):
        (self.repo / path).write_text(text, encoding="utf-8")

    def git(self, *argv, cwd=None):
        return subprocess.run([shutil.which("git"), *argv], cwd=cwd or self.repo, env=self.env,
                              check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20).stdout

    def tools(self, root=None, **changes):
        return Tools(Config(root or self.repo, "fixture", **changes),
                     lambda text: self.approvals.append(text) or True)

    def conflict(self, incoming=b"theirs\n"):
        self.git("checkout", "-qb", "incoming")
        for path in ("src/example.txt", "src/new [测试].txt", "other.txt"):
            (self.repo / path).write_bytes(incoming)
        self.git("add", ".")
        self.git("commit", "-qm", "incoming")
        self.git("checkout", "-qb", "local", "HEAD~1")
        for path in ("src/example.txt", "src/new [测试].txt"):
            (self.repo / path).write_bytes(b"ours\n")
        self.git("rm", "-q", "other.txt")
        self.git("add", ".")
        self.git("commit", "-qm", "local")
        with self.assertRaises(subprocess.CalledProcessError) as conflict:
            self.git("merge", "--no-edit", "incoming")
        self.assertEqual(conflict.exception.returncode, 1)

    def test_conflict_sides_are_literal_scoped_and_leave_real_merge_intact(self):
        self.conflict()
        before = {name: (self.repo / name).read_bytes()
                  for name in (".git/index", ".git/HEAD", ".git/MERGE_HEAD", "src/example.txt")}
        with closing(self.tools(self.repo / "src", command_sandbox="bubblewrap")) as tools:
            entries = tools.execute("git_status", {})["entries"]
            self.assertEqual([(row["path"], row["conflict_sides"]) for row in entries], [
                ("example.txt", ["base", "ours", "theirs"]), ("new [测试].txt", ["ours", "theirs"])])
            for side in ("base", "ours", "theirs"):
                result = tools.execute("git_diff", diff_arguments(f"--{side} example.txt"))
                self.assertEqual(result.get("side_state"), "different", result)
                self.assertEqual(result["side"], side)
                self.assertIn("+<<<<<<< HEAD", result["text"])
                self.assertIn(("-" if side == "base" else " ") + side, result["text"])
                self.assertNotIn("other.txt", result["text"])
                self.assertIn("--" + side, self.approvals[-1])
            self.assertEqual(len(self.approvals), 4)
            result = tools.execute("git_diff", diff_arguments("--ours new [测试].txt"))
            self.assertIn("+theirs", result.get("text", ""), result)
            self.assertIn("side=", tools.execute("git_diff", {"path": "example.txt"})["error"])
        self.assertEqual({name: (self.repo / name).read_bytes() for name in before}, before)

    def test_empty_side_requires_separate_approval_and_distinguishes_absence(self):
        self.conflict()
        with closing(self.tools()) as tools:
            for path, side, expected in (("other.txt", "ours", "absent"), ("other.txt", "theirs", "identical"),
                                         ("src/new [测试].txt", "base", "absent")):
                self.approvals.clear()
                result = tools.execute("git_diff", {"path": path, "side": side})
                self.assertEqual(result.get("side_state"), expected, result)
                self.assertEqual(result["text"], "")
                self.assertEqual(len(self.approvals), 2)
                self.assertIn("ls-files", self.approvals[1])
            tools.approve = lambda proposal: "ls-files" not in proposal
            args = {"path": "other.txt", "side": "ours"}
            self.assertEqual(tools.execute("git_diff", args), {"approved": False})

            def change_index(proposal):
                if "ls-files" in proposal:
                    self.git("add", "other.txt")
                return True

            tools.approve = change_index
            self.assertIn("error", tools.execute("git_diff", args))

    def test_conflict_argument_and_privacy_guards(self):
        args = {"path": "src/example.txt", "side": "theirs"}
        for flags in ("--base", "--ours --theirs x", "--staged --base x"):
            with self.assertRaises(ValueError):
                diff_arguments(flags)
        with closing(self.tools(read_only=True)) as tools:
            self.assertFalse(tools.execute("git_diff", args)["approved"])
        with closing(self.tools()) as tools:
            for options in ({"staged": True}, {"side": "--cached"}, {"side": []}, {"path": ".env"}):
                self.assertIn("error", tools.execute("git_diff", {**args, **options}))
            self.assertEqual(self.approvals, [])
            self.put("src/example.txt", "ordinary edit\n")
            self.assertIn("unmerged", tools.execute("git_diff", args)["error"])
            self.git("restore", "src/example.txt")
            private = "sk-" + "z" * 30
            self.conflict((private + "\n").encode())
            self.put("src/example.txt", "resolved\n")
            result = tools.execute("git_diff", args)
            self.assertIn("protected", result["error"])
            self.assertNotIn(private, json.dumps(result))
            self.put(".sprigignore", "src/\n")
            self.assertIn("excluded", tools.execute("git_diff", args)["error"])

    def test_conflict_side_rejects_replaced_index_during_first_approval(self):
        self.conflict()
        with closing(self.tools()) as tools:
            def update_index(_):
                self.git("add", "other.txt")
                return True

            tools.approve = update_index
            result = tools.execute("git_diff", {"path": "src/example.txt", "side": "base"})
            self.assertIn("error", result)
            self.assertNotIn("text", result)

    def test_empty_patch_needs_matching_blob_and_unambiguous_stage_metadata(self):
        listing = f"100644 {'a' * 40} 2\tfile\0"
        for output in (listing, listing[:-1], listing * 2, listing.replace("file", "other"),
                       listing.replace("100644", "120000")):
            with self.assertRaises(ValueError):
                _empty_side_state(output, "file", "ours", b"unverified\n")

    def test_conflict_page_is_bound_to_side_and_current_working_copy(self):
        self.conflict()
        args = {"path": "src/example.txt", "side": "ours"}
        self.put(args["path"], "merged\n" * 100)
        with closing(self.tools(max_output=512, command_output_limit=8192)) as tools:
            first = tools.execute("git_diff", args)
            self.assertIsNotNone(first.get("next_offset"), first)
            self.assertLessEqual(len(json.dumps(first).encode()), 512)
            page = dict(args, offset=first["next_offset"], snapshot=first["snapshot"])
            self.assertIn("text", tools.execute("git_diff", diff_arguments(json.dumps(page))))
            self.assertIn("reopen", tools.execute("git_diff", dict(page, side="theirs"))["error"])
            self.put(args["path"], "changed\n")
            self.assertIn("reopen", tools.execute("git_diff", page)["error"])
            (self.repo / args["path"]).unlink()
            self.assertIn("-ours", tools.execute("git_diff", args)["text"])

    def test_conflict_record_never_accepts_another_path_or_diagnostics(self):
        prefix = ":000000 100644 0000000 0000000 U\0file\0"
        change = ":100644 100644 1234567 0000000 M\0file\0"
        patch_text = "\0* Unmerged path file\ndiff --git a/file b/file\n@@ -1 +1 @@\n-a\n+b\n"
        for output in (prefix + change.replace("file", "other") + patch_text,
                       prefix.replace("file", "other") + change + patch_text,
                       prefix + change + change + patch_text, prefix + change + patch_text + "warning: private\n",
                       prefix + patch_text, prefix + change.replace("100644", "120000") + patch_text):
            with self.assertRaises(ValueError):
                _side_patch(output, "file")

    def test_streaming_agent_reviews_sides_edits_and_checks_without_staging(self):
        from sprig_agent.agent import Agent
        from sprig_agent.provider import Provider
        from tests.test_glob_protocols import answer, values
        from tests.test_native_protocols import backend

        self.conflict()
        path = "src/example.txt"
        original = (self.repo / path).read_bytes()
        before = (self.repo / ".git/index").read_bytes()
        check = (sys.executable, "-I", "-c",
                 "from pathlib import Path; assert Path('src/example.txt').read_text() == 'ours\\ntheirs\\n'")
        for protocol in ("chat_completions", "messages", "responses"):
            with self.subTest(protocol=protocol):
                (self.repo / path).write_bytes(original)
                captured = []
                self.approvals.clear()

                def compare(body):
                    sides = next(row["conflict_sides"] for row in values(body) if row.get("path") == path
                                 and "conflict_sides" in row)
                    return answer(protocol, True, calls=[
                        (side, "git_diff", {"path": path, "side": side}) for side in sides])

                def edit(body):
                    rows = list(values(body))
                    diffs = {row["side"]: row["text"] for row in rows if row.get("side_state") == "different"}
                    self.assertEqual(set(diffs), {"base", "ours", "theirs"})
                    self.assertIn("-base", diffs["base"])
                    self.assertIn("+theirs", diffs["ours"])
                    self.assertIn("+ours", diffs["theirs"])
                    read_id = next(row["read_id"] for row in rows if row.get("path") == path and "read_id" in row)
                    return answer(protocol, True, calls=[("resolve", "edit_lines", {
                        "path": path, "read_id": read_id, "edits": [{
                            "start_line": 1, "end_line": len(original.splitlines()), "new": "ours\ntheirs\n"}]})])

                replies = [answer(protocol, True, calls=[("status", "git_status", {"path": path})]), compare,
                           answer(protocol, True, calls=[("read", "read_file", {"path": path})]), edit,
                           answer(protocol, True, text="Working file edited. Index still unmerged.")]
                with backend(protocol, replies, captured, stream=True) as url:
                    with closing(self.tools(base_url=url, wire_api=protocol, stream=True, proxy="direct",
                                            max_steps=5, checks=(check,))) as tools:
                        agent = Agent(tools.config, Provider(tools.config), tools, lambda _: None)
                        _, complete = agent.run("Keep both changes in src/example.txt")
                self.assertTrue(complete)
                self.assertEqual(agent.runtime_state.outcome, "passed")
                self.assertEqual(len(self.approvals), 6)
                self.assertEqual(len(captured), 5)
                self.assertEqual((self.repo / ".git/index").read_bytes(), before)

    def test_shadow_index_status_does_not_load_original_config_or_modify_metadata(self):
        self.put(".gitattributes", "*.txt filter=external\n")
        self.put("src/example.txt", "staged\n")
        self.git("add", ".gitattributes", "src/example.txt")
        self.git("commit", "-qm", "attributes")
        self.put("src/example.txt", "staged again\n")
        self.git("add", "src/example.txt")
        self.put("src/example.txt", "different working copy\n")
        self.put(".env", "disposable private marker\n")
        self.put("src/new 测试.txt", "new\n")
        self.put("ignored.local", "ignored\n")
        home = self.parent / "home"
        attributes = home / ".config/git"
        attributes.mkdir(parents=True)
        (attributes / "ignore").write_text("src/new*\n")
        (self.repo / ".git/info/exclude").write_text("ignored.local\n")
        self.git("pack-refs", "--all")
        self.git("config", "filter.external.clean", "echo unexpected > unsafe-marker")
        config = self.repo / ".git/config"
        with config.open("ab") as stream:
            stream.write(b'\n[include]\n\tpath = invalid-config\n')
        (self.repo / ".git/invalid-config").write_bytes(b"invalid git configuration syntax\n")
        before = {name: (self.repo / ".git" / name).read_bytes() for name in ("config", "index", "HEAD")}
        with (patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}),
              closing(self.tools(command_sandbox="bubblewrap")) as tools):
            result = tools.execute("git_status", {})
        self.assertEqual(result.get("entries"), [
            {"path": "src/example.txt", "index": "M", "worktree": "M"},
            {"path": "src/new 测试.txt", "index": "?", "worktree": "?"},
        ], result)
        self.assertEqual(result["total"], 2)
        self.assertEqual(len(self.approvals), 1)
        self.assertIn("read-only host command", self.approvals[0])
        self.assertFalse((self.repo / "unsafe-marker").exists())
        self.assertEqual({name: (self.repo / ".git" / name).read_bytes() for name in before}, before)

    def test_linked_worktree_with_nested_workspace_and_literal_scope(self):
        linked = self.parent / "linked"
        self.git("worktree", "add", "-q", "--detach", str(linked), "HEAD")
        (linked / "src" / "example.txt").write_text("nested dirty\n")
        (linked / "other.txt").write_text("sibling dirty\n")
        (linked / "src" / "[literal].txt").write_text("literal bracket name\n")
        with closing(self.tools(linked / "src", command_sandbox="bubblewrap")) as tools:
            result = tools.execute("git_status", {"path": "[literal].txt"})
            full = tools.execute("git_status", {})
        self.assertEqual(result.get("entries"), [{"path": "[literal].txt", "index": "?", "worktree": "?"}], result)
        self.assertEqual([row["path"] for row in full["entries"]], ["[literal].txt", "example.txt"])
        self.assertEqual(full["head"], self.git("rev-parse", "HEAD", cwd=linked).decode().strip())

    def test_disabled_rejected_and_alternate_object_paths_never_start_git(self):
        with closing(self.tools(read_only=True)) as tools:
            self.assertIs(tools.execute("git_status", {})["approved"], False)
        with closing(self.tools(disabled_tools=("run",))) as tools:
            self.assertIs(tools.execute("git_status", {})["approved"], False)
        self.assertEqual(self.approvals, [])
        with closing(self.tools()) as tools:
            tools.approve = lambda text: "yes"
            self.assertEqual(tools.execute("git_status", {}), {"approved": False})
        (self.repo / ".git/objects/info/alternates").write_text(str(self.parent / "outside"))
        with closing(self.tools()) as tools:
            result = tools.execute("git_status", {})
        self.assertIn("alternate object", result["error"])
        self.assertEqual(self.approvals, [])

    def test_small_budget_returns_bounded_complete_records_and_total(self):
        for number in range(10):
            self.put(f"src/{number}.txt", "new\n")
        with closing(self.tools(max_output=256)) as tools:
            result = tools.execute("git_status", {})
        self.assertEqual(result["total"], 10)
        self.assertTrue(result["entries"])
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=True)), 256)

    def test_model_status_refuses_stale_workspace_instructions_before_approval(self):
        with closing(self.tools()) as tools:
            tools.instructions.mark_served(tools.instructions.context())
            self.put("AGENTS.md", "Review these updated instructions first.\n")
            with tools.instructions.model_action():
                result = tools.execute("git_status", {})
        self.assertIn("error", result)
        self.assertEqual(self.approvals, [])

    def test_diff_staged_and_worktree_separately_inside_linked_subdirectory(self):
        linked = self.parent / "linked diff"
        self.git("worktree", "add", "-q", "--detach", str(linked), "HEAD")
        item = linked / "src" / "example.txt"
        item.write_bytes(b"staged-version\n")
        self.git("add", "src/example.txt", cwd=linked)
        item.write_bytes(b"working-version\n")
        index_before = self.git("ls-files", "--stage", cwd=linked)
        with closing(self.tools(linked / "src", command_sandbox="bubblewrap")) as tools:
            staged = tools.execute("git_diff", {"path": "example.txt", "staged": True})
            live = tools.execute("git_diff", {"path": "example.txt"})
        self.assertIn("+staged-version", staged.get("text", ""), staged)
        self.assertNotIn("working-version", staged["text"])
        self.assertIn("-staged-version\n+working-version", live.get("text", ""), live)
        self.assertEqual(self.git("ls-files", "--stage", cwd=linked), index_before)
        self.assertEqual(item.read_bytes(), b"working-version\n")
        self.assertEqual(len(self.approvals), 2)

    def test_diff_pages_reassemble_and_reject_changed_snapshot(self):
        self.put("src/example.txt", "\n".join(f"{number} 中文行" for number in range(120)) + "\n")
        path = {"path": "src/example.txt"}
        with closing(self.tools()) as tools:
            complete = tools.execute("git_diff", path)
        with closing(self.tools(max_output=512)) as tools:
            page = tools.execute("git_diff", path)
            self.assertIsNotNone(page.get("next_offset"), page)
            initial = {"offset": page["next_offset"], "snapshot": page["snapshot"]}
            text = ""
            while True:
                self.assertLessEqual(len(json.dumps(page, ensure_ascii=False).encode()), 512)
                self.assertEqual(page["offset"], len(text))
                text += page["text"]
                if page["next_offset"] is None:
                    break
                page = tools.execute("git_diff", {**path, "offset": page["next_offset"], "snapshot": page["snapshot"]})
            self.assertEqual(text, complete["text"])
            self.put("src/example.txt", "changed after observation\n")
            result = tools.execute("git_diff", {**path, **initial})
            self.assertIn("reopen at offset 0", result["error"])
            self.assertNotIn("text", result)

    def test_diff_rejects_hidden_binary_and_directory_records(self):
        (self.repo / "blob.bin").write_bytes(b"\0binary fixture\0")
        self.git("add", "blob.bin")
        self.put("src/example.txt", "sk-" + "a" * 30 + "\n")
        self.git("add", "src/example.txt")
        self.git("rm", "-q", "-r", "-f", "src")
        # The now-absent directory still expands to an indexed descendant.
        with closing(self.tools()) as tools:
            for arguments in ({"path": ".env"}, {"path": "blob.bin", "staged": True}, {"path": "src", "staged": True}):
                result = tools.execute("git_diff", arguments)
                self.assertIn("error", result)
                self.assertNotIn("text", result)
            deleted = tools.execute("git_diff", {"path": "src/example.txt", "staged": True})
            self.assertIn("-base", deleted.get("text", ""), deleted)

    def test_diff_rejects_protected_patch_or_stale_file_without_disclosing_text(self):
        secret = "sk-" + "f" * 30
        self.put("src/example.txt", secret + "\n")
        self.git("add", "src/example.txt")
        with closing(self.tools()) as tools:
            result = tools.execute("git_diff", {"path": "src/example.txt", "staged": True})
            self.assertIn("protected", result["error"])
            self.assertNotIn(secret, json.dumps(result))

            def approve(_):
                self.put("src/example.txt", "changed during approval\n")
                return True

            tools.approve = approve
            result = tools.execute("git_diff", {"path": "src/example.txt"})
            self.assertIn("error", result)
            self.assertNotIn("text", result)

    def test_patch_rejects_stderr_diagnostics_after_diff_output(self):
        from sprig_agent.git_status import _patch

        combined = (":100644 100644 1234567 0000000 M\0src/example.txt\0\0"
                    "diff --git a/src/example.txt b/src/example.txt\n"
                    "--- a/src/example.txt\n+++ b/src/example.txt\n@@ -1 +1 @@\n-base\n+change\n"
                    "warning: failed to read private object location\n")
        with self.assertRaisesRegex(ValueError, "outside the text patch"):
            _patch(combined, "src/example.txt")
