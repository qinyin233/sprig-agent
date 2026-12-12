"""Short references to validated reads; content hashes remain the write guard."""

from collections import OrderedDict
import json
import re
import uuid

from .edit_batch import MAX_BATCH_FILES
from .message_origin import user_request
from .search import match_read_rows, source_window_mode, source_window_rows

MAX_READ_VERSIONS = 128
READ_ID_PATTERN = r"^r[0-9a-f]{12}-[1-9][0-9]*$"
MAX_RESUME_READS = 8
MAX_RESUME_MESSAGES = 48
MAX_RESUME_RESULT_CHARS = 64 * 1024


def valid_read_id(value):
    return isinstance(value, str) and len(value) <= 64 and re.fullmatch(READ_ID_PATTERN, value) is not None


def _object(text, limit):
    if not isinstance(text, str) or len(text) > limit:
        return {}
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _visible_reads(function, message, retained):
    name = function.get("name")
    if name not in {"read_file", "grep", "search", "project_map"}:
        return
    arguments = _object(function.get("arguments"), 16384)
    path = arguments.get("path", "." if name != "read_file" else None)
    if not isinstance(path, str):
        return
    result = _object(message.get("content"), MAX_RESUME_RESULT_CHARS)
    if (any(key in result for key in ("error", "approved", "outcome", "returncode"))
            or any(result.get(flag) for flag in ("context_elided", "timed_out", "skipped", "interrupted", "output_limited"))):
        return
    mode = source_window_mode(name, arguments)
    matches = mode is None and name in {"grep", "search"} and "match_reads" in result
    if mode is not None:
        rows = source_window_rows(arguments, result, mode)
    elif matches:
        rows = match_read_rows(arguments, result)
    elif name == "read_file" or (name in {"grep", "search"}
                                 and arguments.get("output_mode") == result.get("output_mode") == "read"):
        rows = [result]
    else:
        return
    for row in rows:
        if not isinstance(row, dict) or (not matches and (not isinstance(row.get("content"), str) or not row["content"])):
            continue
        source, digest, identity = (row.get(key) for key in ("path", "sha256", "read_id"))
        # Only this projection's retention report can identify a selected
        # historical snapshot whose former handle was deliberately removed.
        snapshot = (not matches and retained and row.get("context_retained") is True and "read_id" not in row)
        if (row.get("line_truncated") or row.get("context_elided") or row.get("window_omitted")
                or not isinstance(source, str) or not (snapshot or valid_read_id(identity))
                or not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None):
            continue
        if not matches and (row.get("range_complete") is not True if mode is not None else source != path):
            continue
        yield source, digest, identity


def _visible_edit_results(function, message):
    name = function.get("name")
    if name not in {"edit_file", "edit_lines", "patch_files"}:
        return
    result = _object(message.get("content"), MAX_RESUME_RESULT_CHARS)
    if (result.get("changed") is not True or "outcome" in result
            or any(result.get(flag) for flag in ("context_elided", "cancelled", "interrupted", "skipped"))):
        return
    rows = result.get("files") if name == "patch_files" else [result]
    if not isinstance(rows, list):
        return
    if name == "patch_files" and result.get("partial") is True:
        # A refusal or failure at the next target does not erase the prior writes.
        requested, stopped, changed, unchanged, omitted = (
            result.get("requested_files"), result.get("stopped_file"), result.get("changed_files"),
            result.get("unchanged_files"), result.get("files_omitted", 0))
        if (any(type(count) is not int for count in (requested, stopped, changed, unchanged, omitted))
                or not 0 < changed <= changed + unchanged == stopped - 1 < requested <= MAX_BATCH_FILES
                or not 0 <= omitted <= stopped - 1 or len(rows) + omitted != stopped - 1
                or any(not isinstance(row, dict) or type(row.get("file")) is not int or row["file"] != index
                       or type(row.get("changed")) is not bool
                       for index, row in enumerate(rows, 1))):
            return
        visible_changes = sum(row["changed"] for row in rows)
        if not visible_changes <= changed <= visible_changes + omitted:
            return
    elif result.get("approved") is not True or "error" in result or result.get("partial"):
        return
    for row in rows:
        if not isinstance(row, dict) or row.get("changed") is not True:
            continue
        source, digest, identity = (row.get(key) for key in ("path", "sha256", "read_id"))
        if (isinstance(source, str) and source and valid_read_id(identity)
                and (digest is None or isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest))):
            yield source, digest, identity


def recent_visible_reads(messages, check_cancelled, *, retained=(), include_edit_results=False):
    """Yield observations from closed tool groups in the current request."""
    tail = messages[-MAX_RESUME_MESSAGES:]
    for index in range(len(tail) - 1, -1, -1):
        check_cancelled()
        row = tail[index]
        if user_request(row):
            break
        calls = row.get("tool_calls", ()) if row.get("role") == "assistant" else ()
        if not calls:
            continue
        results = tail[index + 1:index + 1 + len(calls)]
        if len(results) != len(calls) or any(
                result.get("role") != "tool" or result.get("tool_call_id") != call["id"]
                for call, result in zip(calls, results)):
            continue
        for call, result in reversed(list(zip(calls, results))):
            yield from _visible_reads(call["function"], result, call["id"] in retained)
            if include_edit_results:
                yield from _visible_edit_results(call["function"], result)


class ReadVersions:
    def __init__(self):
        self._entries = OrderedDict()
        self._prefix = "r" + uuid.uuid4().hex[:12] + "-"
        self._sequence = 0

    def clear(self):
        # Do not reuse identifiers after a new task, command or session reset.
        self._entries.clear()

    def discard(self, parts):
        for identity, (path, _) in list(self._entries.items()):
            if path == tuple(parts):
                del self._entries[identity]

    def forget(self, identity):
        self._entries.pop(identity, None)

    def snapshot(self):
        return tuple(self._entries.items())

    def restore_verified(self, entries):
        if not self._entries:
            self._entries.update(entries)

    def remember(self, parts, digest, *, validate=None):
        path = tuple(parts)
        for identity, recorded in list(self._entries.items()):
            if recorded == (path, digest):
                if validate is not None:
                    validate(identity)
                self._entries.move_to_end(identity)
                return identity
        identity = self._prefix + str(self._sequence + 1)
        if validate is not None:
            validate(identity)
        self._sequence += 1
        self._entries[identity] = (path, digest)
        if len(self._entries) > MAX_READ_VERSIONS:
            self._entries.popitem(last=False)
        return identity

    def resolve(self, identity, parts):
        value = self._entries.get(identity)
        if value is None or value[0] != tuple(parts):
            return None
        self._entries.move_to_end(identity)
        return value[1]
