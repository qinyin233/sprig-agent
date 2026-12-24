"""A proposed line separator is part of the actual interactive write review."""

from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from itertools import product
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from sprig_agent import cli
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import MAX_FILE, Tools
from sprig_agent.tui import ApprovalScreen
from tests import test_tui as ui
from tests.test_line_patch_protocols import replies
from tests.test_multi_patch import tool_result
from tests.test_native_protocols import backend


def change(new="updated", line=1):
    return {"start_line": line, "end_line": line, "new": new}


class LineEndingReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.path = self.root / "source.txt"
        self.original = b"before\r\nkeep"
        self.path.write_bytes(self.original)
        self.config = Config(self.root, "fixture", proxy="direct", max_steps=3, max_context_bytes=16384)

    def test_cli_presents_adjusted_diff_before_writing_and_needs_no_reproposal(self):
        captured = []
        prompts = []

        def approve(description):
            prompts.append(description)
            self.assertEqual(self.path.read_bytes(), self.original)
            return True

        script = replies("chat_completions", False, {"edits": [change()]})
        environment = {"HOME": str(self.root), "USERPROFILE": str(self.root)}
        if os.name == "nt":
            # CPython 3.12 initializes the Windows trust store when urllib builds its handlers.
            environment["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        with backend("chat_completions", script, captured, stream=False) as url, \
                patch.dict(os.environ, environment, clear=True), patch.object(cli, "approve", side_effect=approve), \
                redirect_stderr(StringIO()), redirect_stdout(StringIO()):
            status = cli.main(["--no-config", "--cli", "--workdir", str(self.root), "--model", "fixture",
                               "--base-url", url, "--max-steps", "3", "--proxy", "direct", "Update source.txt"])
        self.assertEqual(status, 0)
        self.assertEqual(len(prompts), 1)
        self.assertIn("Preview adds CRLF after edit 1", prompts[0])
        self.assertIn("-before\r\n+updated\r\n keep", prompts[0])
        self.assertEqual(self.path.read_bytes(), b"updated\r\nkeep")
        self.assertEqual(len(captured), 3)
        self.assertIn("added_line_endings", json.dumps(captured[-1]["body"]))

    def prepare(self, tools, *edits):
        identity = tools.read_file(self.path.name)["read_id"]
        tools.instructions.mark_served(tools.instructions.context())
        return {"path": self.path.name, "read_id": identity, "edits": list(edits or [change()])}

    def test_approval_cannot_cross_policy_owner_or_source_changes(self):
        for reason in ("policy", "owner", "expired", "external", "private", "rules", "cancel"):
            with self.subTest(reason=reason):
                self.path.write_bytes(self.original)
                cancel = threading.Event()
                prompts = []

                def approve(description):
                    prompts.append(description)
                    if reason == "policy":
                        tools.config = replace(self.config, read_only=True)
                    elif reason == "owner":
                        tools.rebind_model(self.config)
                    elif reason == "expired":
                        tools.read_versions.clear()
                    elif reason == "external":
                        self.path.write_bytes(b"new version")
                    elif reason == "private":
                        (self.root / ".sprigignore").write_bytes(b"source.txt\n")
                    elif reason == "rules":
                        (self.root / "AGENTS.md").write_bytes(b"Do not edit.\n")
                    else:
                        cancel.set()
                    return True

                with closing(Tools(self.config, approve, cancel, review_line_endings=True)) as tools:
                    args = self.prepare(tools)
                    with tools.instructions.model_action():
                        if reason == "cancel":
                            with self.assertRaises(KeyboardInterrupt):
                                tools.execute("edit_lines", args)
                        else:
                            result = tools.execute("edit_lines", args)
                            self.assertIn("error", result)
                    self.assertEqual(len(prompts), 1)
                    self.assertEqual(self.path.read_bytes(), b"new version" if reason == "external" else self.original)
                    self.assertFalse(tools.history.state["records"])
                (self.root / ".sprigignore").unlink(missing_ok=True)
                (self.root / "AGENTS.md").unlink(missing_ok=True)

    def test_plain_write_also_requires_the_original_owner_and_policy(self):
        for change_policy in (False, True):
            with self.subTest(change_policy=change_policy):
                self.path.write_bytes(self.original)

                def approve(prompt):
                    if change_policy:
                        tools.config = replace(self.config, read_only=True)
                    else:
                        tools.rebind_model(self.config)
                    return True

                with closing(Tools(self.config, approve)) as tools:
                    result = tools.execute("edit_file", {"path": self.path.name, "old": "before", "new": "after"})
                    self.assertIn("error", result)
                    self.assertEqual(self.path.read_bytes(), self.original)
                    self.assertFalse(tools.history.state["records"])

    def test_two_response_fix_with_independent_approval_over_all_protocols(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.path.write_bytes(self.original)
                captured, approvals = [], []
                script = replies(protocol, stream, {"edits": [change()]})[:2]
                check = (sys.executable, "-I", "-B", "-c",
                         "from pathlib import Path; assert Path('source.txt').read_bytes() == b'updated\\r\\nkeep'")
                with backend(protocol, script, captured, stream=stream) as url:
                    cfg = replace(self.config, base_url=url, wire_api=protocol, stream=stream, max_steps=2,
                                  checks=(check,), check_before_task=True, check_after_edit=True)
                    with closing(Tools(cfg, lambda prompt: approvals.append(prompt) or True,
                                       review_line_endings=True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        rows, done = agent.run("Update the value")
                self.assertTrue(done)
                self.assertEqual(len(captured), 2)
                self.assertTrue(all(row["bytes"] <= cfg.max_context_bytes for row in captured))
                self.assertEqual([p.split()[0] for p in approvals], ["RUN", "WRITE", "RUN"])
                self.assertIn("Preview adds CRLF", approvals[1])
                self.assertEqual(self.path.read_bytes(), b"updated\r\nkeep")
                self.assertEqual(tool_result(rows, "edit")["added_line_endings"], {"eol": "CRLF", "edits": [1]})
                call = next(row["tool_calls"][0] for row in rows if row.get("tool_calls")
                            and row["tool_calls"][0]["id"] == "edit")
                self.assertEqual(json.loads(call["function"]["arguments"])["edits"], [change()])
                self.assertEqual(rows, validate_history(rows))
                self.assertEqual(agent.runtime_snapshot()["work"]["edit_outcomes"], {"changed": 1})

    def test_multiple_edits_preserve_original_indices_bom_undo_and_eof(self):
        for ending, name in (("\n", "LF"), ("\r\n", "CRLF"), ("\r", "CR")):
            original = ("\ufeff" + ending.join(["before", "same", "keep", "last"])).encode()
            self.path.write_bytes(original)
            prompts = []
            with self.subTest(name=name), closing(Tools(
                    self.config, lambda prompt: prompts.append(prompt) or True, review_line_endings=True)) as tools:
                args = self.prepare(tools, change("替换", 3), change("EOF", 4), change("a" + ending + "b"))
                original_args = json.dumps(args)
                with tools.instructions.model_action():
                    result = tools.execute("edit_lines", args)
                self.assertEqual(result["added_line_endings"], {"eol": name, "edits": [1, 3]})
                self.assertEqual(len(prompts), 1)
                self.assertIn(f"Preview adds {name} after edits 1, 3", prompts[0])
                self.assertEqual(json.dumps(args), original_args)
                expected = ("\ufeff" + ending.join(["a", "b", "same", "替换", "EOF"])).encode()
                self.assertEqual(self.path.read_bytes(), expected)
                self.assertTrue(tools.change_action("undo")["changed"])
                self.assertEqual(self.path.read_bytes(), original)
                self.assertTrue(tools.change_action("redo")["changed"])
                self.assertEqual(self.path.read_bytes(), expected)

    def test_review_uses_physical_lines_for_cr_and_unicode_content(self):
        prompts = []
        self.path.write_bytes(b"first\rkeep\r")
        with closing(Tools(self.config, lambda p: prompts.append(p) or True, review_line_endings=True)) as tools:
            args = self.prepare(tools, change("one\u2028two"))
            with tools.instructions.model_action():
                result = tools.execute("edit_lines", args)
            self.assertTrue(result["changed"])
            self.assertIn("Preview adds CR after edit 1", prompts[0])
            self.assertIn("+one\u2028two\r", prompts[0])
            self.assertIn("\\ CR line ending", prompts[0])
            self.assertNotIn("No newline at end of file", prompts[0])
            self.assertEqual(self.path.read_bytes(), "one\u2028two\rkeep\r".encode())

    def test_no_correction_for_patches_explicit_eof_raw_text_or_injected_flags(self):
        with closing(Tools(self.config, self.fail, review_line_endings=True)) as tools:
            self.path.write_bytes(b"first\nkeep\n")
            args = self.prepare(tools)
            with tools.instructions.model_action():
                incomplete = {"path": self.path.name, "read_id": args["read_id"],
                              "patch": "@@ -1 +1 @@\n-first\n+changed\n\\ No newline at end of file"}
                result = tools.execute("edit_lines", incomplete)
                self.assertIn("error", result)
                self.assertNotIn("added_line_endings", result)
                digest = tools.read_file(self.path.name)["sha256"]
                for extra in ({}, {"read_id": args["read_id"]}, {"review_line_endings": True}):
                    literal = {"path": self.path.name, "sha256": digest, "line_edits": [change()], **extra}
                    self.assertIn("error", tools.execute("edit_file", literal))
            self.assertEqual(self.path.read_bytes(), b"first\nkeep\n")

    def test_small_receipt_keeps_version_before_optional_review_metadata(self):
        original = b"\n" * 32 + b"last"
        self.path.write_bytes(original)
        cfg = replace(self.config, max_output=256)
        with closing(Tools(cfg, lambda _: True, review_line_endings=True)) as tools:
            args = self.prepare(tools, *(change("new", n) for n in range(1, 33)))
            with tools.instructions.model_action():
                result = tools.execute("edit_lines", args)
            self.assertTrue(result["changed"])
            self.assertIn("read_id", result)
            self.assertNotIn("added_line_endings", result)
            self.assertLessEqual(len(json.dumps(result).encode()), cfg.max_output)
            self.assertEqual(self.path.read_bytes(), b"new\n" * 32 + b"last")

    def test_ambiguous_format_raw_api_stale_version_and_limits_never_prompt(self):
        with closing(Tools(self.config, self.fail, review_line_endings=True)) as tools:
            args = self.prepare(tools)
            self.assertIn("error", tools.execute("edit_lines", args))
            with tools.instructions.model_action():
                for body, edit in ((b"one\ntwo\r\nlast", change()), (self.original, change("line\nnext")),
                                   (self.original, change("tail", 3) | {"end_line": 2}),
                                   (b"unterminated", change() | {"end_line": 0}),
                                   (b"a\nb", change("x" * (MAX_FILE - 1)))):
                    self.path.write_bytes(body)
                    failed = tools.execute("edit_lines", self.prepare(tools, edit))
                    self.assertIn("error", failed)
                    self.assertNotIn("added_line_endings", failed)
                    self.assertEqual(self.path.read_bytes(), body)
                self.assertEqual(tools.execute("edit_lines", args)["edit_failure"]["reason"], "stale_revision")
                extra = {**self.prepare(tools), "review_line_endings": True}
                self.assertEqual(tools.execute("edit_lines", extra)["edit_failure"]["reason"], "edit_arguments")
                self.assertFalse(tools.history.state["records"])

    def test_combined_file_preflight_retains_one_review_and_blocks_invalid_sibling(self):
        self.path.write_bytes(b"one\ntwo\nkeep\n")
        for bad in (True, False):
            prompts = []
            with self.subTest(bad=bad), closing(Tools(
                    self.config, lambda prompt: prompts.append(prompt) or True, review_line_endings=True)) as tools:
                args = self.prepare(tools)
                next_args = {**args, "edits": [change("outside", 9) if bad else change("last", 2)]}
                requests = [("edit_lines", row, None) for row in (args, next_args)]
                with tools.instructions.model_action(), tools.edit_batch(requests) as blocked:
                    self.assertEqual(blocked is not None, bad)
                    if not bad:
                        first, second = [tools.execute(name, row) for name, row, _ in requests]
                        self.assertEqual(first["deferred_to_call"], 2)
                        self.assertEqual(second["added_line_endings"]["edits"], [1, 2])
                        self.assertIn("combined edit_lines calls 1, 2", prompts[0])
                        self.assertIn("Preview adds LF after edits 1, 2", prompts[0])
                self.assertEqual(len(prompts), 0 if bad else 1)
                self.assertEqual(self.path.read_bytes(), b"one\ntwo\nkeep\n" if bad else b"updated\nlast\nkeep\n")


class LineEndingTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    click = ui.TuiTests.click
    send_text = ui.TuiTests.send_text

    async def test_enter_opens_review_and_allows_decline_steering_or_explicit_approval(self):
        from textual.widgets import TextArea
        source = self.root / "source.txt"
        for action in ("decline", "steer", "approve"):
            source.write_bytes(b"before\nkeep\n")
            script = replies("chat_completions", True, {"edits": [change("updated\nline two")]})
            captured = []
            with self.subTest(action=action), backend("chat_completions", script, captured, stream=True) as url:
                self.config = replace(self.config, base_url=url, proxy="direct")
                app = self.app(Provider(self.config))
                async with app.run_test(size=(86, 28)) as pilot:
                    await self.send_text(pilot, "Review change")
                    await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen) or len(captured) == 3)
                    self.assertIsInstance(app.screen, ApprovalScreen)
                    await self.until(pilot, lambda: app.screen.is_mounted and app.focused is not None
                                     and app.focused.id == "reject")
                    detail = app.screen.query_one("#approval-detail", TextArea).text
                    self.assertIn("Preview adds LF after edit 1", detail)
                    self.assertIn("+updated\n+line two\n keep", detail)
                    self.assertEqual(source.read_bytes(), b"before\nkeep\n")
                    if action == "steer":
                        task = app.screen.query_one("#approval-task", TextArea)
                        task.load_text("Keep the old text")
                        task.focus()
                        await pilot.press("enter")
                    elif action == "decline":
                        await pilot.press("enter")
                    else:
                        await self.click(pilot, "#approve")
                    await self.until(pilot, lambda: not app.busy)
                    self.assertEqual(len(captured), 3)
                    result = tool_result(app.messages, "edit")
                    self.assertIs(result["approved"], action == "approve")
                    if action == "steer":
                        self.assertTrue(result["skipped"])
                        self.assertIn("Keep the old text", json.dumps(captured[-1]["body"]))
                    expected = b"updated\nline two\nkeep\n" if action == "approve" else b"before\nkeep\n"
                    self.assertEqual(source.read_bytes(), expected)
