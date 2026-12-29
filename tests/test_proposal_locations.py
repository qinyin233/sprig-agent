"""Connect a parser position to one proposed edit without echoing the source."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from sprig_agent.config import Config
from sprig_agent.edit_match import proposal_position
from sprig_agent.tools import Tools


class ProposalLocations(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder).resolve()
        self.path = self.root / "file.py"
        self.data = "\ufefflabel = '🍵'\r\ndef f(x):\r\n    if x:\r\n        return 3\r\n    return 4\r\n".encode()
        self.path.write_bytes(self.data)
        self.approve = Mock(return_value=True)
        self.config = Config(self.root, "local", syntax_guard=True)
        self.tools = self.enterContext(closing(Tools(self.config, self.approve, review_line_endings=True)))
        self.read_id = self.tools.read_file("file.py")["read_id"]
        self.tools.instructions.mark_served(self.tools.instructions.context())

    def tearDown(self):
        self.approve.assert_not_called()
        self.assertEqual(self.path.read_bytes(), self.data)
        self.assertEqual(len(self.tools.history.state["records"]), 0)

    def failure(self, row):
        self.assertFalse(row["changed"])
        self.assertEqual(row["edit_failure"]["reason"], "syntax_guard")
        for sensitive in ("label", "return", "🍵", "private_name", "private_value"):
            self.assertNotIn(sensitive, json.dumps(row, ensure_ascii=False))
        return row["edit_failure"]

    def file(self, *edits):
        return {"path": "file.py", "read_id": self.read_id, "edits": list(edits)}

    def test_copied_line_after_deletion_maps_to_original_row_not_the_error_row(self):
        args = self.file({"start_line": 4, "end_line": 4, "lines": []})
        result = self.tools.edit_lines(**args)
        self.assertIn("line 4, column 5", result["error"])
        detail = self.failure(result)
        self.assertEqual(detail["diagnostic"], "expected_indented_block")
        self.assertEqual(detail["position"], {"original_line": 5, "nearest_edit": 1})

    def test_preserves_unsorted_edit_numbers_across_an_earlier_insertion_and_auto_ending(self):
        args = self.file({"start_line": 4, "end_line": 4, "new": "        z = 2\r\n        private_name = ("},
                         {"start_line": 1, "end_line": 0, "lines": ["# 1", "# 2"]})
        with self.tools.instructions.model_action():
            result = self.tools.execute("patch_files", {"files": [args]})
        self.assertIn("line 7", result["detail"])
        detail = self.failure(result)
        self.assertEqual(detail["diagnostic"], "unclosed_delimiter")
        self.assertEqual(detail["position"], {"edit": 1, "replacement_line": 2})

    def test_unique_replacements_count_lone_cr_and_non_bmp_before_the_error(self):
        args = self.file({"old": "return 3", "new": "v = '🍵'\r        private_name = ("},
                         {"old": "label", "new": "private_value"})
        result = self.tools.edit_file(**args)
        detail = self.failure(result)
        self.assertEqual(detail["position"], {"edit": 1, "replacement_line": 2})
        self.assertEqual(detail["diagnostic"], "unclosed_delimiter")

    def test_hunk_identifier_and_line_are_relative_to_the_rendered_hunk_including_context(self):
        result = self.tools.edit_lines("file.py", self.read_id,
            patch="@@ -3,2 +3,2 @@\n     if x:\n-        return 3\n+        private_name = (\n")
        detail = self.failure(result)
        self.assertEqual(detail["position"], {"hunk": 1, "replacement_line": 2})

    def test_group_location_refers_to_original_call_and_its_local_edit_index(self):
        edits = [self.file({"start_line": 4, "end_line": 4, "new": "        private_value = (\r\n"}),
                 self.file({"start_line": 1, "end_line": 1, "lines": ["pass"]})]
        with self.tools.edit_batch([("edit_lines", e, None) for e in edits]) as blocked:
            detail = self.failure(blocked[1])
        self.assertEqual(detail["position"], {"call": 1, "edit": 1, "replacement_line": 1})

    def test_missing_colon_and_unexpected_indent_use_only_known_codes(self):
        for text, code in [("    if x", "expected_colon"), ("    if x:\n         pass\n          pass", "unexpected_indent")]:
            with self.subTest(code=code):
                row = self.tools.edit_lines(**self.file({"start_line": 3, "end_line": 3, "new": text + "\n"}))
                self.assertEqual(self.failure(row)["diagnostic"], code)

    def test_new_file_syntax_error_never_quotes_interpreter_message(self):
        result = self.tools.edit_file("new.py", "", "if private_name = private_value:\n    pass\n")
        self.assertNotIn("position", self.failure(result))
        self.assertFalse((self.root / "new.py").exists())

    def test_no_read_permission_excludes_error_class_and_location(self):
        with closing(Tools(replace(self.config, disabled_tools=("read_file",)), self.approve)) as tools:
            result = tools.edit_file("file.py", "return 3", "private_value = (")
        self.assertEqual(self.failure(result), {"reason": "syntax_guard"})
        self.assertNotIn("line", result["error"])

    def test_javascript_parser_diagnostic_does_not_count_multibyte_text_as_columns(self):
        (self.root / "view.js").write_bytes("const a = '🍵'; const b = 1;\r\n".encode())
        result = self.tools.edit_file("view.js", "b = 1", "b = ")
        self.assertEqual(self.failure(result)["position"], {"edit": 1, "replacement_line": 1})

    def test_report_after_last_character_in_unterminated_replacement_stays_in_that_edit(self):
        result = proposal_position("x\n", "a\nb", [(1, 2, 0, 3)], {"line": 2, "column": 2}, self.fail)
        self.assertEqual(result, {"edit": 1, "replacement_line": 2})

    def test_scanning_to_error_in_long_file_can_be_cancelled(self):
        def stop():
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            proposal_position("x\n", "a\n" * 500, [(1, 2, 0, 1000)], {"line": 500, "column": 1}, stop)

    def test_brief_failure_preserves_parser_position_when_diagnostic_will_not_fit(self):
        with closing(Tools(replace(self.config, max_output=256), self.approve)) as tools:
            args = self.file({"start_line": 4, "end_line": 4, "lines": []})
            args["read_id"] = tools.read_file("file.py", limit=1)["read_id"]
            result = tools.execute("patch_files", {"files": [args]})
        self.assertLessEqual(len(json.dumps(result).encode()), 256)
        self.assertIn("line 4, column 5", result["detail"])
        self.assertNotIn("position", result.get("edit_failure", {}))
