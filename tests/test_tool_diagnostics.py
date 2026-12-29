"""Private, bounded diagnostics that distinguish misses from incomplete scans."""

import importlib.util
import json
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location("tool_diagnostics_tested", Path(__file__).resolve().parents[1] / "benchmarks/clients/tool_diagnostics.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class ToolDiagnosticsTests(unittest.TestCase):
    def test_rejected_patch_layouts_and_pagination_preserve_only_categories_and_counts(self):
        diag = module.ToolDiagnostics()
        hidden = "untrusted-private-marker"
        failure = {"reason": "patch_manifest", "issue": "file_entry", "index": 2}
        pair = {"old": hidden, "new": hidden}
        version = {"path": hidden, "read_id": hidden}
        for row, shape in ((hidden, "not_object"), (pair, "missing_path"), ({"path": hidden}, "missing_revision"),
                           ({**version, **pair}, "direct_pair"), ({**version, "edits": [pair]}, "pairs_in_edits"),
                           ({**version, "patch": hidden, "edits": []}, "multiple_forms"),
                           ({**version, hidden: hidden, "edits": [pair]}, "extra_fields"),
                           ({**version, "edits": hidden}, "not_array"), (version, "missing_change"),
                           ({**version, "edits": []}, "empty_array"), ({**version, "replacements": [{}]}, "invalid_item")):
            record = diag.record("patch_files", {"files": [hidden, row]}, {"error": hidden, "edit_failure": failure})
            self.assertEqual(record["patch_entry_shape"], shape)
            self.assertNotIn(hidden, json.dumps(record))
        for bad in (0, True, 3, 2.0, hidden):
            record = diag.record("patch_files", {"files": [{}, {}]}, {"edit_failure": {**failure, "index": bad}})
            self.assertNotIn("patch_entry_shape", record)
        record = diag.record("read_file", {"path": hidden}, {"range_complete": False, "truncated": True,
                                                             "next_ranges": [[2, 5], [101, 103]]})
        self.assertEqual(record["remaining_ranges"], 2)
        self.assertNotIn(hidden, json.dumps(record))

    def test_read_bounds_do_not_publish_field_names_paths_or_values(self):
        diag = module.ToolDiagnostics()
        private = "operation-private"
        for args, expected in (({"start_line": 2}, {"line_bounds": "partial", "binding_error": "missing_path"}),
                               ({"path": private, "end_line": 3, "start_line": 5},
                                {"line_bounds": "pair", "binding_error": "fields"})):
            record = diag.record("read_file", {**args, private: private}, {"argument_issue": "fields", "error": private})
            self.assertEqual(record, {"error": True, **expected})
        self.assertNotIn("binding_error", diag.record("read_file", {}, {"argument_issue": private}))

    def test_line_argument_issues_have_a_closed_vocabulary_and_never_include_argument_text(self):
        for value in ("path", "both", "neither", "extra", "nested_fields", "patches", "patch_text",
                      "edits_array", "private", ["private"], {"path": "private"}):
            result = {"changed": False, "error": "private", "argument_shape": value,
                      "edit_failure": {"reason": "edit_arguments"}}
            record = module.ToolDiagnostics().record("edit_lines", {"path": "private"}, result)
            expected = value if isinstance(value, str) and value != "private" else None
            self.assertEqual(record.get("argument_shape"), expected)
            self.assertNotIn("private", json.dumps(record))
            self.assertNotIn("argument_shape", module.ToolDiagnostics().record("edit_file", {}, result))

    def test_read_id_history_is_bounded_and_does_not_serialize_identifiers_or_paths(self):
        tracker = module.ToolDiagnostics()
        tracker.limit = 2
        first, second, third = ("r123456789abc-" + str(n) for n in range(1, 4))
        args = {"path": "./src/private.txt", "read_id": first}
        failed = {"error": "not available", "edit_failure": {"reason": "unknown_read_id", "source": "read_id"}}
        self.assertNotIn("read_id_history", tracker.record("edit_lines", args, failed))
        tracker.begin_request(((first, (("src", "private.txt"), "private-digest")),))
        self.assertEqual(tracker.record("edit_lines", args, failed)["read_id_history"], "current_request_same_path")
        tracker.begin_request(((second, (("src", "other.txt"), "private-digest")),))
        invalid = {**args, "read_id": second}
        patch = {"files": [invalid, args]}
        for index, reason in ((1, "current_request_other_path"), (2, "earlier_request_same_path")):
            row = tracker.record("patch_files", patch, {**failed, "stopped_file": index})
            self.assertEqual(row["read_id_history"], reason)
        for index in (0, True, 3, None):
            row = tracker.record("patch_files", patch, {**failed, "stopped_file": index})
            self.assertNotIn("read_id_history", row)
        tracker.begin_request(((third, (("src", "private.txt"), "private-digest")),))
        info = tracker.record("edit_lines", args, failed)
        self.assertEqual(info["read_id_history"], "unobserved")
        combined = repr([info, tracker.metadata(), vars(tracker)])
        for value in (first, second, third, "private", "other.txt"):
            self.assertNotIn(value, combined)

    def test_preflight_reason_and_manifest_index_are_bounded_and_do_not_retain_details(self):
        tracker = module.ToolDiagnostics()
        for reason in ("syntax_guard", "line_endings_mismatch", "not_found", "ambiguous", "empty_old"):
            row = tracker.record("patch_files", {}, {"changed": False, "detail": "private",
                                   "error": "private", "edit_failure": {"reason": reason, "text": "private"}})
            self.assertEqual(row, {"edit_failure_reason": reason, "error": True})
        for index in (1, 16, 17, 0, True, "private"):
            row = tracker.record("patch_files", {}, {"changed": False, "error": "private",
                                 "edit_failure": {"reason": "patch_manifest", "index": index, "issue": "read_id"}})
            valid = type(index) is int and 1 <= index <= 16
            self.assertEqual(row.get("patch_manifest_index"), index if valid else None)
            self.assertNotIn("private", repr(row))

    def test_patch_manifest_issues_are_allowlisted_and_scoped(self):
        issues = ("files_field", "files_array", "empty_files", "single_file", "too_many_files",
                  "file_entry", "file_path", "read_id", "patch_text", "duplicate_path")
        tracker = module.ToolDiagnostics()
        for issue in (*issues, "private-text", {}, []):
            result = {"error": "private-error", "edit_failure": {
                "reason": "patch_manifest", "issue": issue, "extra": "private-source"}}
            row = tracker.record("patch_files", {"files": "private-files"}, result)
            expected = {"error": True, "edit_failure_reason": "patch_manifest"}
            if issue in issues:
                expected["patch_manifest_issue"] = issue
                if issue == "files_array":
                    expected["patch_files_shape"] = "string"
            self.assertEqual(row, expected)
            self.assertEqual(tracker.record("edit_lines", {}, result), {"error": True})

    def test_files_shape_has_fixed_categories_even_for_invalid_or_private_text(self):
        tracker = module.ToolDiagnostics()
        result = {"error": "private", "edit_failure": {"reason": "patch_manifest", "issue": "files_array"}}
        for value, expected in ((" \n[private", "array_text"), ("private", "string"), ({"private": 1}, "object"),
                                (None, "other"), (0, "other"), (False, "other")):
            record = tracker.record("patch_files", {"files": value}, result)
            self.assertEqual(record["patch_files_shape"], expected)
            self.assertNotIn("private", repr(record))
        self.assertNotIn("patch_files_shape", tracker.record("patch_files", {}, result))

    def test_grep_default_regex_literal_and_legacy_diagnostics_do_not_publish_patterns(self):
        tracker = module.ToolDiagnostics()
        result = {"matches": [], "truncated": False, "timed_out": False}
        self.assertTrue(tracker.record("grep", {"pattern": "private"}, result)["regex"])
        self.assertFalse(tracker.record("grep", {"pattern": "private", "literal": True}, result)["regex"])
        self.assertFalse(tracker.record("search", {"query": "private"}, result)["regex"])
        report = tracker.record("grep", {"pattern": "private"}, result)
        self.assertEqual(report["same_output_repeats"], 1)
        self.assertNotIn("private", json.dumps(report))
        self.assertNotIn("regex", tracker.record("grep", {"literal": 1}, result))

    def test_grep_parameter_summary_reports_only_fixed_categories(self):
        tracker = module.ToolDiagnostics()
        hidden = "private-data"
        error = {"argument_issue": "fields", "error": hidden}
        problems = [({"query": hidden}, "missing_pattern"),
                    ({"pattern": hidden, "include": hidden, "glob": hidden}, "conflict"),
                    ({"pattern": hidden, hidden: hidden}, "fields")]
        for args, expected in problems:
            summary = tracker.record("grep", args, error)
            self.assertEqual(summary["binding_error"], expected)
            self.assertNotIn(hidden, json.dumps(summary))
        summary = tracker.record("grep", {"pattern": hidden, "dir_path": hidden, "include_pattern": hidden,
                                          "-n": True, "regex": False}, {"matches": []})
        self.assertEqual(summary["grep_options"], ["filter", "mode", "numbers", "scope"])
        self.assertFalse(summary["regex"])
        self.assertNotIn(hidden, json.dumps(summary))
        self.assertNotIn("binding_error", summary)
        self.assertNotIn("grep_options", tracker.record("grep", {"pattern": hidden}, {"matches": []}))

    def test_search_counts_and_coverage_do_not_publish_private_text(self):
        tracker = module.ToolDiagnostics()
        result = {"matches": [{"path": "private-path", "text": "private-content"}],
                  "files_read": 2, "bytes_read": 77, "entries_scanned": 3, "skipped_files": 1,
                  "truncated": True, "timed_out": False}
        report = tracker.record("search", {"query": "private-query", "path": "private-path", "regex": True}, result)
        self.assertEqual(report["matched_lines"], 1)
        self.assertEqual(report["files_read"], 2)
        self.assertEqual(report["skipped_files"], 1)
        self.assertTrue(report["truncated"])
        self.assertTrue(report["regex"])
        self.assertNotIn("private", json.dumps(report))
        result["matches"] = []
        missed = tracker.record("search", {}, result)
        self.assertEqual(missed["matched_lines"], 0)
        self.assertTrue(missed["truncated"])
        self.assertFalse(missed["regex"])

    def test_repeats_require_same_arguments_and_output_and_never_replay_actions(self):
        tracker = module.ToolDiagnostics()
        args = {"path": "a", "offset": 1}
        output = {"content": "before", "truncated": True}
        self.assertEqual(tracker.record("read_file", args, output)["same_output_repeats"], 0)
        self.assertEqual(tracker.record("read_file", dict(reversed(list(args.items()))), output)["same_output_repeats"], 1)
        self.assertEqual(tracker.record("read_file", args, {"content": "after"})["same_output_repeats"], 0)
        self.assertEqual(tracker.record("read_file", {"path": "b"}, output)["same_output_repeats"], 0)
        self.assertNotIn("same_output_repeats", tracker.record("run", args, {"approved": False}))
        self.assertNotIn("same_output_repeats", tracker.record("read_file", args, {"error": "private"}))

    def test_compact_search_diagnostics_distinguish_files_from_line_counts(self):
        tracker = module.ToolDiagnostics()
        files = {"files": [{"path": "private-path"}], "output_mode": "files"}
        found = tracker.record("search", {"query": "private-query"}, files)
        self.assertEqual(found["matched_files"], 1)
        self.assertNotIn("matched_lines", found)
        counted = tracker.record("search", {}, {"files": [{"path": "private-path", "count": 12}], "output_mode": "count"})
        self.assertEqual(counted["matched_lines"], 12)
        self.assertEqual(counted["matched_files"], 1)
        for invalid in (True, -1, "private-count"):
            report = tracker.record("search", {}, {"files": [{"count": invalid}], "output_mode": "count"})
            self.assertNotIn("matched_lines", report)
        self.assertNotIn("private", json.dumps([found, counted]))

    def test_range_completeness_is_a_boolean_diagnostic_without_source_or_identifiers(self):
        tracker = module.ToolDiagnostics()
        for flag in (True, False):
            report = tracker.record("read_file", {"path": "private"}, {"range_complete": flag, "content": "private"})
            self.assertIs(report["range_complete"], flag)
            self.assertNotIn("private", json.dumps(report))
        for flag in (1, "private", None):
            self.assertNotIn("range_complete", tracker.record("read_file", {}, {"range_complete": flag}))

    def test_search_read_reports_match_and_revision_counts_without_private_source(self):
        tracker = module.ToolDiagnostics()
        args = {"path": "private-file", "pattern": "private-query", "output_mode": "read"}
        result = {"output_mode": "read", "matched_lines": 2, "range_complete": True,
                  "content": "private-source", "sha256": "a" * 64, "read_id": "r0123456789ab-1"}
        report = tracker.record("grep", args, result)
        self.assertEqual((report["output_mode"], report["matched_lines"]), ("read", 2))
        self.assertTrue(report["read_id_available"] and report["revision_available"])
        self.assertNotIn("private", json.dumps(report))
        self.assertEqual(tracker.record("grep", args, {**result, "read_id": "r0123456789ab-2"})["same_output_repeats"], 1)

    def test_retained_window_is_bounded_and_non_numeric_results_cannot_leak(self):
        tracker = module.ToolDiagnostics()
        for index in range(129):
            tracker.record("list_files", {"path": str(index)}, {"entries": []})
        self.assertEqual(len(tracker._recent), 128)
        self.assertEqual(tracker.record("list_files", {"path": "0"}, {"entries": []})["same_output_repeats"], 0)
        invalid = {"approved": "private", "returncode": "private", "files_read": True,
                   "truncated": {"private": "content"}, "error": "private"}
        self.assertEqual(tracker.record("run", {}, invalid), {"error": True})

    def test_plan_reports_counts_without_descriptions_or_acceptance(self):
        tracker = module.ToolDiagnostics()
        result = {"plan_updated": True, "plan": [{"step": "private-description", "status": "in_progress"},
                  {"step": "private-done", "status": "completed"}], "explanation": "private-reason"}
        report = tracker.record("update_plan", {"plan": result["plan"]}, result)
        self.assertEqual(report, {"error": False, "planned_steps": 2, "plan_pending": 0,
                                  "plan_in_progress": 1, "plan_completed": 1})
        self.assertNotIn("private", json.dumps(report))
        self.assertNotIn("acceptance_passed", report)

    def test_revision_diagnostics_are_allowlisted_without_publishing_identifiers(self):
        tracker = module.ToolDiagnostics()
        arguments = {"path": "private-file", "read_id": "r0123456789ab-1"}
        result = {"content": "private-content", "sha256": "a" * 64, "read_id": "r0123456789ab-1"}
        first = tracker.record("read_file", arguments, result)
        second = tracker.record("read_file", arguments, {**result, "read_id": "r0123456789ab-2"})
        self.assertTrue(first["revision_available"])
        self.assertTrue(first["read_id_available"])
        self.assertEqual(second["same_output_repeats"], 1)
        report = tracker.record("edit_lines", arguments, {"error": "private-error", "edit_failure": {
            "reason": "stale_revision", "source": "read_id"}})
        self.assertEqual(report, {"error": True, "edit_failure_reason": "stale_revision", "revision_source": "read_id"})
        malformed = tracker.record("edit_lines", {**arguments, "private": "text"}, {
            "error": "private", "edit_failure": {"reason": "edit_arguments"}})
        self.assertEqual(malformed, {"error": True, "edit_failure_reason": "edit_arguments"})
        for private in ("private", "r0123456789ab", "a" * 64):
            self.assertNotIn(private, json.dumps([first, second, report]))
        for malformed in ({"reason": [], "source": {}}, {"reason": "private", "source": "private"}):
            self.assertEqual(tracker.record("edit_file", {}, {"error": "private", "edit_failure": malformed}), {"error": True})
        invalid = tracker.record("read_file", {}, {"content": "", "sha256": "x" * 64, "read_id": "private"})
        self.assertFalse(invalid["revision_available"])
        self.assertFalse(invalid["read_id_available"])

    def test_patch_report_omits_locations_and_invalid_file_counts(self):
        result = {"error": "private", "requested_files": 2, "stopped_file": 2, "changed_files": False,
                  "unchanged_files": 1000, "edit_failure": {"reason": "patch_ambiguous", "hunk": 7,
                  "first_matches": [3, 10], "read_ranges": [[1, 5], [8, 12]], "source": "private"}}
        self.assertEqual(module.ToolDiagnostics().record("patch_files", {"files": ["private"]}, result),
                         {"error": True, "requested_files": 2, "stopped_file": 2, "edit_failure_reason": "patch_ambiguous"})


if __name__ == "__main__":
    unittest.main()
