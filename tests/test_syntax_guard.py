"""Proposed edits cannot bypass ordinary approval or be mistaken for acceptance."""

from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.syntax import IndexUnavailable
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


SOURCE = "def suggest(items):\n    if not items:\n        return None\n    return items[0]\n"
FIX = "        return 'missing'\n"


def edit(path, identity, line, new):
    return {"path": path, "read_id": identity, "edits": [{"start_line": line, "end_line": line, "new": new}]}


class SyntaxGuardTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.config = Config(self.root, "fixture", syntax_guard=True, api_key="fixture-parse-test")
        self.approve = Mock(return_value=True)
        self.reset()

    def reset(self):
        (self.root / "target.py").write_bytes(SOURCE.encode())
        (self.root / "extra.py").write_bytes(b"value = 1\n")

    def tools(self, **options):
        return self.enterContext(closing(Tools(replace(self.config, **options), self.approve)))

    def manifest(self, tools):
        return [edit("extra.py", tools.read_file("extra.py")["read_id"], 1, "value = 2\n"),
                edit("target.py", tools.read_file("target.py")["read_id"], 3, "")]

    def test_rejection_reports_the_proposal_without_leaking_source_or_creating_history(self):
        tools = self.tools()
        for path, old, new in (("target.py", "        return None\n", ""),
                               ("new.py", "", "if True:\n"),
                               ("new.js", "", "let value = ;")):
            result = tools.execute("edit_file", {"path": path, "old": old, "new": new})
            self.assertFalse(result["changed"])
            self.assertIn("Syntax guard:", result["error"])
            self.assertEqual(result["edit_failure"]["reason"], "syntax_guard")
            self.assertIn("line ", result["error"])
            self.assertNotIn("return", json.dumps(result))
        self.approve.assert_not_called()
        self.assertFalse(tools.history.state["records"])
        self.assertIsNone(tools.history.state["pending"])
        self.assertEqual((self.root / "target.py").read_bytes(), SOURCE.encode())
        self.assertFalse((self.root / "new.py").exists())
        self.assertFalse((self.root / "new.js").exists())
        with self.assertRaisesRegex(ValueError, "agent.syntax_guard"):
            replace(self.config, syntax_guard=1)

    def test_patch_does_not_write_a_valid_prefix_can_retry_same_reads_and_must_get_approval(self):
        for budget in (256, 16000):
            with self.subTest(budget=budget):
                self.reset()
                self.approve.reset_mock()
                tools = self.tools(max_output=budget)
                files = self.manifest(tools)
                result = tools.execute("patch_files", {"files": files})
                self.assertEqual(result["stopped_file"], 2)
                self.assertFalse(result["changed"])
                self.assertIn("line 3, column 5", result["detail"])
                if budget > 256:
                    self.assertEqual(result["edit_failure"]["reason"], "syntax_guard")
                self.assertLessEqual(len(json.dumps(result).encode()), budget)
                self.assertEqual((self.root / "extra.py").read_bytes(), b"value = 1\n")
                self.approve.assert_not_called()
                files[1]["edits"][0]["new"] = FIX
                success = tools.execute("patch_files", {"files": files})
                self.assertEqual(success["changed_files"], 2)
                self.assertNotIn("syntax_errors", success)
                self.assertEqual(self.approve.call_count, 2)
                self.assertIn(FIX, (self.root / "target.py").read_text())

    def test_one_broken_fragment_is_allowed_only_when_the_final_file_parses(self):
        tools = self.tools()
        identity = tools.read_file("target.py")["read_id"]
        calls = [("edit_lines", edit("target.py", identity, 3, ""), None),
                 ("edit_lines", edit("target.py", identity, 4, FIX), None)]
        with tools.edit_batch(calls, model_action=False) as blocked:
            self.assertIsNone(blocked)
            rows = [tools.execute(name, arguments) for name, arguments, _ in calls]
        self.assertEqual(rows[0]["deferred_to_call"], 2)
        self.assertTrue(rows[1]["changed"])
        self.approve.assert_called_once()
        self.assertTrue((self.root / "target.py").read_text().endswith(FIX))

    def test_separate_edit_calls_stop_and_a_later_batch_is_not_in_preview_mode(self):
        tools = self.tools()
        calls = [("edit_lines", item, None) for item in self.manifest(tools)]
        with tools.edit_batch(calls, model_action=False) as blocked:
            self.assertTrue(blocked[0]["skipped"])
            self.assertEqual(blocked[1]["batch_preflight"], "failed")
            self.assertIn("Syntax guard", blocked[1]["error"])
        self.approve.assert_not_called()
        self.assertFalse(tools._edit_preview)
        self.approve.return_value = False
        self.assertFalse(tools.execute(*calls[0][:2])["approved"])
        self.approve.assert_called_once()
        self.assertFalse(tools.history.state["records"])

    def test_partial_repair_and_parser_unavailability_neither_block_nor_grant_approval(self):
        tools = self.tools()
        path = self.root / "broken.py"
        path.write_bytes(b"def f(:\n    x = (\n")
        result = tools.edit_file("broken.py", "f(:", "f():")
        self.assertEqual(result["syntax"]["before"]["status"], "parse_error")
        self.assertEqual(result["syntax"]["after"]["status"], "parse_error")
        with patch.object(tools.index.syntax, "diagnostics", side_effect=IndexUnavailable("private")):
            result = tools.edit_file("broken.py", "x = (", "x = 1")
        self.assertTrue(result["changed"])
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(result["syntax"]["after"]["status"], "unavailable")
        self.assertTrue(tools.edit_file("note.txt", "", "def f(:")["changed"])
        self.assertEqual(self.approve.call_count, 3)

    def test_cancelled_parser_and_read_restriction_do_not_offer_a_write(self):
        tools = self.tools(disabled_tools=("read_file",))
        result = tools.edit_file("target.py", "return None", "return (")
        self.assertFalse(result["changed"])
        self.assertNotIn("line", result["error"])
        with patch.object(tools.index.syntax, "diagnostics", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                tools.edit_file("target.py", "return None", "return False")
        self.approve.assert_not_called()
        self.assertEqual((self.root / "target.py").read_bytes(), SOURCE.encode())

    def test_default_keeps_the_approved_patch_error_even_at_the_minimum_budget(self):
        for budget in (256, 16000):
            with self.subTest(budget=budget):
                self.reset()
                tools = self.tools(syntax_guard=False, max_output=budget)
                row = tools.execute("patch_files", {"files": self.manifest(tools)})
                self.assertEqual(row["changed_files"], 2)
                issue, = row["syntax_errors"]
                self.assertEqual((issue["file"], issue["line"], issue["column"]), (2, 3, 5))
                self.assertNotIn("items", json.dumps(issue))
                self.assertLessEqual(len(json.dumps(row).encode()), budget)
                if budget > 256:
                    self.assertEqual((issue["before"], issue["language"]), ("parsed", "python"))
                    self.assertIn("read_id", row["files"][1])

    def test_many_diagnostics_report_any_omission_and_preserve_counts(self):
        tools = self.tools(syntax_guard=False, max_output=384)
        files = []
        for number in range(7):
            path = f"file{number}.py"
            (self.root / path).write_bytes(SOURCE.encode())
            files.append(edit(path, tools.read_file(path)["read_id"], 3, ""))
        row = tools.execute("patch_files", {"files": files})
        self.assertLessEqual(len(json.dumps(row).encode()), 384)
        self.assertEqual(row["changed_files"], len(files))
        self.assertEqual(row["syntax_errors"][0]["line"], 3)
        self.assertEqual(len(row["syntax_errors"]) + row["syntax_errors_omitted"], len(files))

    def test_user_refusal_preserves_prior_parse_error_and_only_the_written_prefix(self):
        tools = self.tools(syntax_guard=False)
        self.approve.side_effect = [True, False]
        result = tools.execute("patch_files", {"files": self.manifest(tools)[::-1]})
        self.assertEqual((result["changed_files"], result["stopped_file"]), (1, 2))
        self.assertTrue(result["partial"])
        self.assertEqual(result["syntax_errors"][0]["file"], 1)
        self.assertEqual((self.root / "extra.py").read_bytes(), b"value = 1\n")
        self.assertEqual(len(tools.history.state["records"]), 1)

    def test_protocols_deliver_rejection_then_accept_only_a_fresh_corrected_call(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.reset()
                captured, approvals, events, proposals = [], [], [], []
                reads = [(f"read{i}", "read_file", {"path": path})
                         for i, path in enumerate(("extra.py", "target.py"))]

                def propose(payload):
                    ids = {row["path"]: row["read_id"] for row in values(payload)
                           if "content" in row and "read_id" in row}
                    proposals.extend([edit("extra.py", ids["extra.py"], 1, "value = 2\n"),
                                      edit("target.py", ids["target.py"], 3, "")])
                    return answer(protocol, stream, calls=[("bad", "patch_files", {"files": proposals})])

                def revise(payload):
                    self.assertEqual(approvals, [])
                    self.assertEqual((self.root / "extra.py").read_bytes(), b"value = 1\n")
                    failure, = [row for row in values(payload) if row.get("stopped_file")]
                    self.assertEqual((failure["stopped_file"], failure["changed_files"]), (2, 0))
                    self.assertIn("line 3, column 5", failure["detail"])
                    self.assertEqual(failure["edit_failure"]["position"], {"original_line": 4, "nearest_edit": 1})
                    repaired = edit("target.py", proposals[1]["read_id"], 3, FIX)
                    return answer(protocol, stream, calls=[("fix", "patch_files", {"files": [proposals[0], repaired]})])

                replies = [answer(protocol, stream, calls=reads), propose, revise, answer(protocol, stream, text="done")]
                with backend(protocol, replies, captured, stream=stream) as url:
                    config = replace(self.config, base_url=url, wire_api=protocol, stream=stream, max_steps=4,
                                     proxy="direct", max_context_bytes=32768)
                    with closing(Tools(config, lambda diff: approvals.append(diff) or True)) as tools:
                        agent = Agent(config, Provider(config), tools, events.append)
                        _, done = agent.run("Update the fallback and the extra value")
                        self.assertEqual(len(tools.history.state["records"]), 2)
                self.assertTrue(done)
                self.assertEqual(len(approvals), 2)
                self.assertTrue(any("patch file 2" in event and "line 3" in event for event in events))
                self.assertTrue(any("[syntax]" in event and "expected_indented_block" in event
                                    and '"original_line": 4' in event for event in events))
                self.assertEqual(agent.work_progress.first_change_step, 3)
                self.assertIn(FIX, (self.root / "target.py").read_text())
                self.assertEqual((self.root / "extra.py").read_bytes(), b"value = 2\n")
