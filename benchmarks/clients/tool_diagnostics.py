"""Numeric and allowlisted status diagnostics; raw arguments and output stay private."""

import hashlib
import json
from pathlib import Path, PurePosixPath
import re

from sprig_agent.grep_arguments import grep_arguments


_GREP_FIELDS = {
    "scope": {"dir_path"}, "filter": {"include_pattern", "include"}, "exclusion": {"exclude_pattern", "exclude"},
    "numbers": {"line_numbers", "-n"}, "mode": {"regex", "names_only"},
    "case": {"caseSensitive", "case_sensitive", "-i"}, "context": {"-C", "context_lines"},
    "bounds": {"total_max_matches", "head_limit", "max_matches_per_file"},
    "asymmetric": {"-A", "-B", "before_context", "after_context"}, "ambiguous": {"lines", "query"},
}


def _entry_shape(arguments, index):
    """Identify the rejected layout without exporting a field name or a value."""
    files = arguments.get("files") if isinstance(arguments, dict) else None
    if not isinstance(files, list) or type(index) is not int or not 1 <= index <= len(files) <= 16:
        return None
    entry = files[index - 1]
    if not isinstance(entry, dict):
        return "not_object"
    if "path" not in entry:
        return "missing_path"
    if "read_id" not in entry:
        return "missing_revision"
    if "old" in entry or "new" in entry:
        return "direct_pair"
    fields = {"edits", "patch", "replacements"}.intersection(entry)
    if len(fields) != 1:
        return "multiple_forms" if fields else "missing_change"
    if len(entry) != 3:
        return "extra_fields"
    changes = entry[next(iter(fields))]
    if not isinstance(changes, list):
        return "not_array"
    if not changes:
        return "empty_array"
    if "edits" in entry and any(isinstance(e, dict) and "old" in e for e in changes[:32]):
        return "pairs_in_edits"
    return "invalid_item"


class ToolDiagnostics:
    limit = 128

    def __init__(self):
        self._recent = {}
        self._request = 0
        self._handles = {}

    @staticmethod
    def _digest(text):
        return hashlib.sha256(text.encode("utf-8")).digest()

    def begin_request(self, versions):
        """Observe the live registry, not the prompt or any file contents."""
        self._request += 1
        for identity, (parts, _) in versions:
            key = self._digest(identity)
            self._handles.pop(key, None)
            self._handles[key] = self._request, self._digest("/".join(parts))
            if len(self._handles) > self.limit:
                self._handles.pop(next(iter(self._handles)))

    def _handle_history(self, name, arguments, result):
        if not self._request or not isinstance(arguments, dict):
            return None
        if name == "patch_files":
            files, index = arguments.get("files"), result.get("stopped_file")
            if not isinstance(files, list) or type(index) is not int or not 1 <= index <= len(files) <= 16:
                return None
            arguments = files[index - 1]
        elif name not in ("edit_lines", "edit_file"):
            return None
        if not isinstance(arguments, dict):
            return None
        path, identity = arguments.get("path"), arguments.get("read_id")
        if (not isinstance(path, str) or not 0 < len(path) <= 4096 or not isinstance(identity, str)
                or len(identity) > 64 or not re.fullmatch(r"r[0-9a-f]{12}-[1-9][0-9]*", identity)):
            return None
        entry = self._handles.get(self._digest(identity))
        if entry is None:
            return "unobserved"
        when, target = entry
        prefix = "current_request" if when == self._request else "earlier_request"
        return prefix + ("_same_path" if target == self._digest("/".join(PurePosixPath(path).parts)) else "_other_path")

    def record(self, name, arguments, result):
        summary = {"error": "error" in result}
        for field in ("approved", "timed_out", "output_limited", "truncated", "line_truncated", "range_complete",
                      "eof_clipped"):
            if type(result.get(field)) is bool:
                summary[field] = result[field]
        for field in ("returncode", "files_read", "bytes_read", "entries_scanned", "skipped_files", "skipped_entries"):
            if type(result.get(field)) is int:
                summary[field] = result[field]
        search_read = name in {"grep", "search"} and result.get("output_mode") == "read"
        if name == "read_file" and isinstance(arguments, dict):
            if (result.get("range_complete") is False and result.get("truncated") is True
                    and isinstance(result.get("next_ranges"), list) and 1 <= len(result["next_ranges"]) <= 8):
                summary["remaining_ranges"] = len(result["next_ranges"])
            bounds = int("start_line" in arguments) + int("end_line" in arguments)
            if bounds:
                summary["line_bounds"] = "pair" if bounds == 2 else "partial"
            if result.get("argument_issue") == "fields":
                summary["binding_error"] = "missing_path" if "path" not in arguments else "fields"
        if name in {"search", "grep"}:
            if name == "grep" and isinstance(arguments, dict):
                fields = sorted(kind for kind, keys in _GREP_FIELDS.items() if not keys.isdisjoint(arguments))
                if fields:
                    summary["grep_options"] = fields
                canonical = grep_arguments(arguments)
                if result.get("argument_issue") == "fields":
                    summary["binding_error"] = ("missing_pattern" if "pattern" not in arguments else
                                                "conflict" if canonical is None else "fields")
                arguments = canonical
            if isinstance(result.get("matches"), list):
                summary["matched_lines"] = len(result["matches"])
                if type(result.get("limited_files")) is int:
                    summary["limited_files"] = result["limited_files"]
                if isinstance(result.get("match_reads"), list):
                    summary["versioned_match_files"] = len(result["match_reads"])
            elif result.get("output_mode") in ("files", "count") and isinstance(result.get("files"), list):
                summary["output_mode"] = result["output_mode"]
                summary["matched_files"] = len(result["files"])
                if result["output_mode"] == "count" and all(isinstance(row, dict) and type(row.get("count")) is int
                                                          and row["count"] > 0 for row in result["files"]):
                    summary["matched_lines"] = sum(row["count"] for row in result["files"])
            elif search_read and type(result.get("matched_lines")) is int:
                summary["output_mode"] = "read"
                summary["matched_lines"] = result["matched_lines"]
            flag = "literal" if name == "grep" else "regex"
            if isinstance(arguments, dict) and type(arguments.get(flag, False)) is bool:
                summary["regex"] = not arguments.get(flag, False) if name == "grep" else arguments.get(flag, False)
        if (name == "read_file" or search_read) and isinstance(result.get("content"), str):
            summary["content_bytes"] = len(result["content"].encode("utf-8"))
            digest = result.get("sha256")
            read_id = result.get("read_id")
            summary["revision_available"] = isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None
            summary["read_id_available"] = (isinstance(read_id, str) and len(read_id) <= 64
                                            and re.fullmatch(r"r[0-9a-f]{12}-[1-9][0-9]*", read_id) is not None)
        failure = result.get("edit_failure")
        if (name == "edit_lines" and result.get("approved") is True and result.get("changed") is True
                and not summary["error"]):
            detail = result.get("added_line_endings")
            indices = detail.get("edits") if isinstance(detail, dict) else None
            if (isinstance(indices, list) and 1 <= len(indices) <= 32
                    and all(type(i) is int and 1 <= i <= 32 for i in indices)):
                summary["added_line_endings"] = len(indices)
        if name == "patch_files":
            if isinstance(failure, dict) and failure.get("reason") == "patch_manifest":
                summary["edit_failure_reason"] = "patch_manifest"
                issue = failure.get("issue")
                if isinstance(issue, str) and issue in {
                        "files_field", "files_array", "empty_files", "single_file", "too_many_files",
                        "file_entry", "file_path", "read_id", "patch_text", "duplicate_path"}:
                    summary["patch_manifest_issue"] = issue
                    if issue == "files_array" and isinstance(arguments, dict) and "files" in arguments:
                        value = arguments["files"]
                        if isinstance(value, str):
                            shape = "array_text" if value.lstrip(" \r\n\t").startswith("[") else "string"
                        elif isinstance(value, dict):
                            shape = "object"
                        else:
                            shape = "other"
                        summary["patch_files_shape"] = shape
                    if type(failure.get("index")) is int and 1 <= failure["index"] <= 16:
                        summary["patch_manifest_index"] = failure["index"]
                    if issue == "file_entry" and (shape := _entry_shape(arguments, failure.get("index"))):
                        summary["patch_entry_shape"] = shape
            for key in ("requested_files", "changed_files", "unchanged_files", "stopped_file"):
                if type(result.get(key)) is int and 0 <= result[key] <= 16:
                    summary[key] = result[key]
        if name in {"edit_file", "edit_lines", "patch_files"} and isinstance(failure, dict):
            if isinstance(failure.get("reason"), str) and failure["reason"] in {
                    "edit_arguments", "missing_line_ending", "duplicate_bom",
                    "syntax_guard", "python_binding", "ambiguous", "not_found", "empty_old", "line_endings_mismatch",
                    "missing_revision", "invalid_revision", "unknown_read_id",
                    "stale_revision", "patch_ambiguous",
                    "patch_not_found", "patch_mismatch", "patch_counts", "patch_prefix", "patch_coordinates", "patch_format"}:
                summary["edit_failure_reason"] = failure["reason"]
            if (name == "edit_lines" and summary.get("edit_failure_reason") == "edit_arguments"
                    and result.get("changed") is False and summary["error"]
                    and isinstance(result.get("argument_shape"), str) and result["argument_shape"] in {
                        "path", "both", "neither", "extra", "nested_fields", "patches", "patch_text", "edits_array"}):
                summary["argument_shape"] = result["argument_shape"]
            if isinstance(failure.get("source"), str) and failure["source"] in {"sha256", "read_id"}:
                summary["revision_source"] = failure["source"]
            if (summary.get("edit_failure_reason") == "unknown_read_id" and summary.get("revision_source") == "read_id"
                    and summary["error"]):
                if category := self._handle_history(name, arguments, result):
                    summary["read_id_history"] = category
            if summary.get("edit_failure_reason") == "patch_format":
                issue = failure.get("issue")
                if isinstance(issue, str) and issue in {"empty_hunk", "missing_anchor", "missing_change", "bare_cr"}:
                    summary["patch_format_issue"] = issue
        if name == "list_files" and isinstance(result.get("entries"), list):
            summary["listed_entries"] = len(result["entries"])
        if name == "project_map" and isinstance(result.get("files"), list):
            summary["mapped_files"] = len(result["files"])
        if name == "glob" and isinstance(result.get("files"), list):
            summary["matched_files"] = len(result["files"])
        if name == "update_plan" and result.get("plan_updated") is True and isinstance(result.get("plan"), list):
            summary["planned_steps"] = len(result["plan"])
            for status in ("pending", "in_progress", "completed"):
                summary["plan_" + status] = sum(isinstance(step, dict) and step.get("status") == status for step in result["plan"])
        if name in {"read_file", "search", "grep", "list_files", "glob", "project_map"} and not summary["error"]:
            # Equality of bounded tool output does not imply a complete or
            # unchanged workspace. Never cache or skip the actual inspection.
            inspected = {key: value for key, value in result.items() if key != "read_id"}
            if name in {"grep", "search"} and isinstance(inspected.get("match_reads"), list):
                inspected["match_reads"] = [
                    {key: value for key, value in row.items() if key != "read_id"} if isinstance(row, dict) else row
                    for row in inspected["match_reads"]]
            digest = hashlib.sha256(json.dumps([name, arguments, inspected], sort_keys=True,
                                               ensure_ascii=True).encode()).digest()
            repeats = self._recent.pop(digest, 0)
            summary["same_output_repeats"] = repeats
            self._recent[digest] = repeats + 1
            if len(self._recent) > self.limit:
                self._recent.pop(next(iter(self._recent)))
        return summary

    def metadata(self):
        return {"source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "recent_inspection_limit": self.limit,
                "read_id_history_limit": self.limit,
                "scope": "numeric and fixed-status tool results; repeats require identical arguments/output apart from read_id within the retained window; no inspection skipped"}
