"""Fast-forward delivery from disposable Git worktrees."""

from dataclasses import replace
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import os
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

from sprig_agent import cli
from sprig_agent.config import Config
from sprig_agent.worktrees import worktree_action
from tests.test_worktrees import command, git, init_repo


class WorktreeIntegrationTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name).resolve() / "源 repo"
        self.root.mkdir()
        self.base = init_repo(self.root)
        self.source = self.root.parent / "完成 worktree"
        git(self.root, "worktree", "add", "--detach", str(self.source), self.base)
        (self.source / "base.txt").write_bytes(b"next\n")
        (self.source / "extra.txt").write_bytes(b"added\n")
        git(self.source, "add", "--", "base.txt", "extra.txt")
        git(self.source, "-c", "commit.gpgsign=false", "commit", "-qm", "task result")
        self.tip = git(self.source, "rev-parse", "HEAD")
        self.config = Config(self.root, "fixture", max_output=16000, timeout=15)

    def integrate(self, approve=lambda _: True):
        return worktree_action(self.config, approve, path=self.source, integrate=True)

    def node(self):
        return git(self.root, "rev-parse", "HEAD")

    def test_fast_forward_keeps_unrelated_local_files_and_source_edits(self):
        (self.root / "local.txt").write_bytes(b"keep destination\n")
        (self.source / "base.txt").write_bytes(b"keep source draft\n")
        approvals = []
        branch = git(self.root, "symbolic-ref", "HEAD")
        result = self.integrate(lambda prompt: approvals.append(prompt) or True)
        self.assertTrue(result.get("verified"), result)
        self.assertEqual((result["head"], result["previous_head"], result["branch"]), (self.tip, self.base, branch))
        self.assertEqual(self.node(), self.tip)
        self.assertEqual(git(self.root, "symbolic-ref", "HEAD"), branch)
        self.assertEqual(git(self.root, "status", "--porcelain", "--untracked-files=no"), "")
        self.assertEqual((self.root / "base.txt").read_bytes(), b"next\n")
        self.assertEqual((self.root / "extra.txt").read_bytes(), b"added\n")
        self.assertEqual((self.root / "local.txt").read_bytes(), b"keep destination\n")
        self.assertEqual((self.source / "base.txt").read_bytes(), b"keep source draft\n")
        self.assertEqual(result["commands_approved"], len(approvals))
        merge = next(prompt for prompt in approvals if "merge" in command(prompt))
        self.assertIn("A extra.txt", merge)
        self.assertIn("M base.txt", merge)
        self.assertEqual(command(merge)[-1], self.tip)
        self.assertTrue(self.integrate().get("up_to_date"))

    def test_refusal_and_same_timestamp_edit_keep_destination_head(self):
        denied = self.integrate(lambda prompt: "merge" not in command(prompt))
        self.assertFalse(denied["integrated"], denied)
        self.assertEqual(self.node(), self.base)
        path = self.root / "base.txt"
        info = path.stat()

        def approve(prompt):
            if "merge" in command(prompt):
                path.write_bytes(b"user\n")
                os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
            return True

        stopped = self.integrate(approve)
        self.assertFalse(stopped["integrated"], stopped)
        self.assertIn("changed during approval", stopped["error"])
        self.assertEqual(self.node(), self.base)
        self.assertEqual(path.read_bytes(), b"user\n")

    def test_dirty_hidden_and_ignored_collisions_stop_before_merge_approval(self):
        path = self.root / "base.txt"
        approvals = []

        def no_merge(prompt):
            self.assertNotIn("merge", command(prompt))
            approvals.append(prompt)
            return True

        path.write_bytes(b"unsaved\n")
        self.assertIn("staged or modified", self.integrate(no_merge)["error"])
        git(self.root, "update-index", "--assume-unchanged", "base.txt")
        self.assertIn("hidden", self.integrate(no_merge)["error"])
        git(self.root, "update-index", "--no-assume-unchanged", "base.txt")
        path.write_bytes(b"base\n")
        (self.root / ".git" / "info" / "exclude").write_text("extra.txt\n", encoding="utf-8")
        (self.root / "extra.txt").write_bytes(b"ignored local file\n")
        self.assertIn("collides", self.integrate(no_merge)["error"])
        self.assertEqual(self.node(), self.base)
        self.assertEqual((self.root / "extra.txt").read_bytes(), b"ignored local file\n")
        self.assertTrue(approvals)

    def test_diverged_history_keeps_both_commits(self):
        (self.root / "base.txt").write_bytes(b"different\n")
        git(self.root, "commit", "-qam", "concurrent change")
        head = self.node()
        prompts = []
        response = self.integrate(lambda note: prompts.append(note) or True)
        self.assertIn("diverged", response["error"])
        self.assertTrue(all("merge" not in command(note) for note in prompts))
        self.assertEqual(self.node(), head)
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), self.tip)
        self.assertFalse((self.root / ".git" / "MERGE_HEAD").exists())

    def test_refused_verification_keeps_uncertain_result_after_approved_merge(self):
        merged = False

        def approve(prompt):
            nonlocal merged
            if merged:
                return False
            merged = "merge" in command(prompt)
            return True

        result = self.integrate(approve)
        self.assertIsNone(result["integrated"], result)
        self.assertEqual(result["outcome"], "uncertain")
        self.assertEqual(self.node(), self.tip)

    def test_fast_forward_respects_builtin_line_endings_without_executing_filters(self):
        (self.source / ".gitattributes").write_text("base.txt filter=fixture text eol=crlf\n", encoding="utf-8")
        git(self.source, "add", ".gitattributes")
        git(self.source, "-c", "commit.gpgsign=false", "commit", "-qm", "text attributes")
        marker = self.root.parent / "filter-marker"
        script = self.root.parent / "filter.py"
        script.write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('executed')\n", encoding="utf-8")
        argv = shlex.quote(sys.executable) + " " + shlex.quote(str(script))
        git(self.root, "config", "filter.fixture.smudge", argv)
        git(self.root, "config", "filter.fixture.clean", argv)
        result = self.integrate()
        self.assertTrue(result.get("verified"), result)
        self.assertEqual((self.root / "base.txt").read_bytes(), b"next\r\n")
        self.assertFalse(marker.exists())

    def test_read_only_cannot_begin_integration(self):
        self.config = replace(self.config, read_only=True)
        self.assertFalse(self.integrate(self.fail)["approved"])
        self.assertEqual(self.node(), self.base)

    def test_one_shot_cli_needs_only_local_approval(self):
        output = io.StringIO()
        with (patch.object(cli, "approve", return_value=True), patch.object(cli, "Provider", side_effect=AssertionError),
              redirect_stdout(output)):
            status = cli.main(["--no-config", "--workdir", str(self.root), "--integrate-worktree", str(self.source)])
        self.assertEqual(status, 0, output.getvalue())
        self.assertEqual(json.loads(output.getvalue())["head"], self.tip)
