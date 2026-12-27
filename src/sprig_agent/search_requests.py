"""Compact, reversible search results for provider requests only."""

from collections import Counter
import json

from .config import redact
from .context_folding import MAX_ARGUMENT_CHARS, MAX_GROUP_CALLS, historical_object
from .json_budget import JSON_OPTIONS, encoded_size

_MAX_RESULT_CHARS = 65536
_COUNTERS = ("entries_scanned", "files_read", "bytes_read", "skipped_files")
_FIELDS = {"matches", "truncated", *_COUNTERS, "match_reads", "match_symbols", "match_locations",
           "shared_context", "context_limited_to", "limited_files", "over_file_limit", "file_limit_bytes",
           "timed_out", "output_mode"}


def search_indices(messages, check_cancelled=None):
    """Select unambiguous content searches in complete tool batches."""
    intents, results, batches = Counter(), Counter(), []
    for index, message in enumerate(messages):
        if check_cancelled:
            check_cancelled()
        if message.get("role") == "tool" and isinstance(message.get("tool_call_id"), str):
            results[message.get("tool_call_id")] += 1
        if message.get("role") != "assistant":
            continue
        calls = message.get("tool_calls") or ()
        intents.update(call["id"] for call in calls if isinstance(call.get("id"), str))
        if 1 <= len(calls) <= MAX_GROUP_CALLS and any(
                call.get("function", {}).get("name") in ("grep", "search") for call in calls):
            batches.append((index + 1, calls))
    for start, calls in batches:
        if check_cancelled:
            check_cancelled()
        if start + len(calls) > len(messages):
            continue
        rows = messages[start:start + len(calls)]
        if any(not isinstance(call.get("id"), str) or not call["id"] or call.get("type") != "function"
               or intents[call["id"]] != 1 or results[call["id"]] != 1
               or row.get("role") != "tool" or row.get("tool_call_id") != call["id"]
               for call, row in zip(calls, rows)):
            continue
        for index, call in enumerate(calls, start):
            function = call.get("function", {})
            if function.get("name") not in ("grep", "search"):
                continue
            args = historical_object(function.get("arguments"), MAX_ARGUMENT_CHARS)
            key = "pattern" if function["name"] == "grep" else "query"
            if (args and isinstance(args.get(key), str) and args[key]
                    and args.get("output_mode", "content") == "content"):
                yield index


def pack_matches(content, secrets, check_cancelled=None):
    """Return a smaller wire string and its exact savings, or the unchanged original."""
    unchanged = content, 0
    if (not isinstance(content, str) or not 128 <= len(content) <= _MAX_RESULT_CHARS
            or '"matches"' not in content or "[REDACTED]" in content or redact(content, secrets) != content):
        return unchanged
    data = historical_object(content, _MAX_RESULT_CHARS)
    if (not data or data.keys() - _FIELDS or data.get("output_mode", "content") != "content"
            or type(data.get("truncated")) is not bool or data.get("timed_out", False) is not False
            or any(type(data.get(key)) is not int or data[key] < 0 for key in _COUNTERS)):
        return unchanged
    hits = data.get("matches")
    if not isinstance(hits, list) or not 2 <= len(hits) <= 1000 or not isinstance(hits[0], dict):
        return unchanged
    columns = ["line", "text"]
    if "before" in hits[0]:
        columns.extend(("before", "after"))
    fields = {"path", *columns}
    groups = []
    for hit in hits:
        if check_cancelled:
            check_cancelled()
        if (not isinstance(hit, dict) or hit.keys() != fields
                or not isinstance(hit["path"], str) or not hit["path"]
                or type(hit["line"]) is not int or hit["line"] < 1 or not isinstance(hit["text"], str)
                or any(not isinstance(hit[key], list) or not all(isinstance(line, str) for line in hit[key])
                       for key in columns[2:])):
            return unchanged
        if not groups or groups[-1]["path"] != hit["path"]:
            groups.append({"path": hit["path"], "rows": []})
        groups[-1]["rows"].append([hit[key] for key in columns])
    if len(groups) == len(hits):
        return unchanged
    try:
        wire = json.dumps({"match_columns": columns, **data, "matches": groups}, allow_nan=False, **JSON_OPTIONS)
        if "[REDACTED]" in wire or redact(wire, secrets) != wire:
            return unchanged
        saved = encoded_size(content) - encoded_size(wire)
    except (ValueError, RecursionError):
        return unchanged
    return (wire, saved) if saved >= 128 else unchanged


def packed_searches(messages, secrets, check_cancelled=None):
    for index in search_indices(messages, check_cancelled):
        wire, saved = pack_matches(messages[index].get("content"), secrets, check_cancelled)
        if saved:
            yield index, wire, saved
