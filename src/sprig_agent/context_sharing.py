"""Reference repeated source lines in one outgoing request, with intact later evidence."""

from collections import Counter
import io
import json
from typing import NamedTuple

from .config import redact
from .context_folding import MAX_ARGUMENT_CHARS, historical_object
from .json_budget import JSON_OPTIONS
from .revisions import MAX_RESUME_RESULT_CHARS, recent_tool_results
from .text_tail import MAX_TAIL_LINES

_WHOLE = {"path", "sha256", "read_id", "content", "truncated"}
_PAGE = _WHOLE | {"offset", "end_line", "total_lines", "line_truncated", "next_offset", "range_complete", "line_numbers"}
_INSPECTIONS = {"list_files", "glob", "grep", "search", "project_map"}
_MAX_LINES = 32768
_MAX_TARGETS = 8


class _Window(NamedTuple):
    identity: str
    version: tuple
    start: int
    end: int
    lines: list


def _window(function, message, complete, remaining, check):
    args = historical_object(function.get("arguments"), MAX_ARGUMENT_CHARS)
    result = historical_object(message.get("content"), MAX_RESUME_RESULT_CHARS)
    if (not args or not result or set(args) - {"path", "offset", "limit", "line_numbers"}
            or not isinstance(args.get("path"), str) or not 0 < len(args["path"]) <= 4096
            or not complete(result, args) or "[REDACTED]" in result["content"]
            or "[REDACTED]" in args["path"] or "[REDACTED]" in message["tool_call_id"]):
        return None
    page = "offset" in result
    offset = args.get("offset", 1)
    if type(offset) is not int or not offset or not -MAX_TAIL_LINES <= offset <= 1000000:
        return None
    numbered = args.get("line_numbers", args.get("offset", 1) != 1 or "limit" in args)
    if (type(numbered) is not bool or result.get("line_numbers", False) is not numbered
            or set(result) - (_PAGE if page else _WHOLE)
            or page != (numbered or "limit" in args or args.get("offset", 1) != 1)):
        return None
    try:
        # A literal escaped surrogate in old JSON need not be valid UTF-8
        # when the new receipt is encoded without ASCII escapes.
        result["path"].encode("utf-8")
        result["content"].encode("utf-8")
    except UnicodeEncodeError:
        return None
    start = result.get("offset", 1)
    lines = []
    for number, line in enumerate(io.StringIO(result["content"], newline=""), start):
        if len(lines) % 256 == 0:
            check()
        if len(lines) >= remaining or (numbered and not line.startswith(f"{number}: ")):
            return None
        lines.append(line)
    end = start + len(lines) - 1
    total = result.get("total_lines", end)
    if page and (end != result["end_line"] or result.get("range_complete") is not True
                 or result.get("truncated") is not (end < total)
                 or result.get("next_offset") != (end + 1 if end < total else None)
                 or (end < total and not lines[-1].endswith(("\n", "\r")))):
        return None
    version = (result["path"], result["sha256"], result["read_id"], numbered, total)
    return _Window(message["tool_call_id"], version, start, end, lines)


def _overlap(older, later):
    start, end = max(older.start, later.start), min(older.end, later.end)
    if (end < start or older.lines[start - older.start:end + 1 - older.start]
            != later.lines[start - later.start:end + 1 - later.start]):
        return None
    return start, end, later.identity


def _cover(matches):
    """Cover the union once. At each uncovered line prefer the farthest intact page."""
    pending = sorted(matches, key=lambda row: row[0])
    result = []
    cursor = i = 0
    while i < len(pending):
        start, end, identity = pending[i]
        cursor = max(cursor, start)
        i += 1
        while i < len(pending) and pending[i][0] <= cursor:
            if pending[i][1] > end:
                _, end, identity = pending[i]
            i += 1
        if end >= cursor:
            result.append((cursor, end, identity))
            cursor = end + 1
    return result


def _reference(older, matches):
    path, digest, _, numbered, _ = older.version
    marker = {"path": path, "sha256": digest, "context_elided": True, "line_numbers": numbered}
    references = [{"tool_call_id": identity, "start_line": start, "end_line": end}
                  for start, end, identity in matches]
    if len(references) == 1:
        marker["shared_lines"] = references[0]
    else:
        marker["shared_ranges"] = references
    cursor = older.start
    for start, end, _ in (*matches, (older.end + 1, older.end, None)):
        if cursor < start:
            marker.setdefault("unique_lines", []).append({
                "start_line": cursor, "end_line": start - 1,
                "content": "".join(older.lines[cursor - older.start:start - older.start])})
        cursor = end + 1
    return json.dumps(marker, **JSON_OPTIONS)


def _best_reference(window, candidates, before, secrets, wire_size, check):
    matches, best = [], None
    for later in candidates:
        check()
        overlap = _overlap(window, later)
        if overlap is None:
            continue
        matches.append(overlap)
        marker = _reference(window, [overlap])
        if redact(marker, secrets) != marker:
            continue
        after = wire_size(marker)
        if before - after >= 128 and (best is None or after < best[0]):
            best = after, marker
    if len(matches) > 1:
        spans = _cover(matches)
        if 2 <= len(spans) <= _MAX_TARGETS:
            check()
            marker = _reference(window, spans)
            if redact(marker, secrets) == marker:
                after = wire_size(marker)
                # More references cost attention. Require additional savings
                # over the best one-page representation, not just the original.
                if (best[0] if best else before) - after >= 128:
                    return after, marker
    return best


def share_read_lines(messages, config, complete, wire_size, check_cancelled):
    """Shorten only older receipts. A shortened receipt never becomes another reference's target."""
    check = check_cancelled or (lambda: None)
    cutoff = len(messages) - config.context_keep_recent_messages
    if cutoff < 2:
        return messages, []
    calls, results = Counter(), Counter()
    for row in messages:
        check()
        calls.update(call.get("id") for call in row.get("tool_calls") or ())
        if row.get("role") == "tool":
            results[row.get("tool_call_id")] += 1
    selected, changes = list(messages), []
    anchors, remaining = {}, _MAX_LINES
    for index, function, message in recent_tool_results(messages, check):
        name = function.get("name")
        if name in _INSPECTIONS:
            continue
        identity = message["tool_call_id"]
        if (name != "read_file" or not isinstance(identity, str) or not 0 < len(identity) <= 256
                or calls[identity] != 1 or results[identity] != 1
                or set(message) != {"role", "tool_call_id", "content"}):
            break
        window = _window(function, message, complete, remaining, check)
        if not window:
            break
        remaining -= len(window.lines)
        path = window.version[0]
        candidates = anchors.setdefault(path, [])
        if candidates and candidates[0].version != window.version:
            candidates.clear()
        best = None
        if index < cutoff and candidates:
            before = wire_size(message["content"])
            best = _best_reference(window, candidates, before, config.secrets, wire_size, check)
        if best is None:
            candidates.append(window)
            continue
        after, marker = best
        selected[index] = {**message, "content": marker}
        changes.append({"message": index, "tool_call_id": identity, "operation": "share_read_lines",
                        "fields": ["content"], "before_bytes": before, "after_bytes": after})
    return selected, changes
