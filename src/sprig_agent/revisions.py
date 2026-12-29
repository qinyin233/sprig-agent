"""Short references to validated reads; content hashes remain the write guard."""

from collections import OrderedDict
from copy import copy
import json
from pathlib import PurePosixPath
import re
import uuid

from .edit_batch import MAX_BATCH_FILES, path_key
from .grep_arguments import grep_arguments
from .message_origin import application_origin, user_request
from .search import match_read_rows, source_window_mode, source_window_rows

MAX_READ_VERSIONS = 128
READ_ID_PATTERN = r"^r[0-9a-f]{12}-[1-9][0-9]*$"
MAX_RESUME_READS = 8
MAX_RESUME_MESSAGES = 48
MAX_RESUME_RESULT_CHARS = 64 * 1024
EDIT_FORMAT_FAILURES = ("missing_line_ending", "patch_prefix", "duplicate_bom",
                        "patch_format", "patch_counts", "patch_coordinates")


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


_READ_TOOLS = frozenset({"read_file", "grep", "search", "project_map"})


def _visible_reads(function, result, retained):
    """Pair a visible version and window with the exact decoded row that owns them."""
    name = function.get("name")
    arguments = _object(function.get("arguments"), 16384)
    if name == "grep":
        arguments = grep_arguments(arguments)
        if arguments is None:
            return
    path = arguments.get("path", "." if name != "read_file" else None)
    if not isinstance(path, str):
        return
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
        if matches:
            window = None  # A match receipt is not a complete read window.
        elif mode is not None:
            window = (row, {"path": source}, "windows")
        else:
            window = (row, arguments, None if name == "read_file" else "read")
        yield (source, digest, identity), window, row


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


def _manifest_read_target(args, result):
    """A manifest rejected before preflight has no stopped_file or write receipts."""
    failure = result["edit_failure"]
    files, index = args.get("files"), failure.get("index")
    if (set(result) != {"changed", "error", "edit_failure"} or set(failure) != {"reason", "issue", "index"}
            or set(args) != {"files"} or not isinstance(files, list)
            or type(index) is not int or not 1 <= index <= len(files) <= MAX_BATCH_FILES):
        return
    paths = set()
    for i, entry in enumerate(files, 1):
        if (not isinstance(entry, dict) or entry.keys() - {"read_id"} not in
                ({"path", "edits"}, {"path", "patch"}, {"path", "replacements"})):
            return
        path = entry["path"]
        if not isinstance(path, str) or not 0 < len(path) <= 4096:
            return
        key = path_key(PurePosixPath(path).parts)
        expects_valid_id = i != index
        if key in paths or valid_read_id(entry.get("read_id")) != expects_valid_id:
            return
        paths.add(key)
    target = files[index - 1]
    issue = "read_id" if "read_id" in target else "file_entry"
    if failure["issue"] == issue:
        return target["path"]


def latest_revision_failure(messages):
    """Locate a rejected proposal in the last complete tool batch, before any write."""
    end = len(messages)
    while end and application_origin(messages[end - 1]):
        end -= 1
    start = end
    while start and messages[start - 1].get("role") == "tool":
        start -= 1
    if not start or start == end or messages[start - 1].get("role") != "assistant":
        return
    calls = messages[start - 1].get("tool_calls", ())
    if len(calls) != end - start or len(calls) > MAX_BATCH_FILES:
        return
    eligible = {"edit_lines", "edit_file", "patch_files"} if len(calls) == 1 else {"edit_lines", "edit_file"}
    failed = None
    for index, call in enumerate(calls, start):
        if call["function"]["name"] not in eligible or messages[index].get("tool_call_id") != call["id"]:
            return
        result = _object(messages[index].get("content"), MAX_RESUME_RESULT_CHARS)
        if (result.get("changed") is not False or not result.get("error")
                or any(key in result for key in ("approved", "outcome", "partial", "context_elided",
                                                 "interrupted", "cancelled"))):
            return
        if len(calls) > 1:
            # Only one failed preflight surrounded by skipped sibling edits is safe.
            if result.get("batch_writes_completed") != 0:
                return
            if result.get("skipped") is True:
                continue
            if result.get("batch_preflight") != "failed" or failed is not None:
                return
        failed = index, call["function"], result
    if failed is None:
        return
    index, function, result = failed
    failure = result.get("edit_failure")
    if result.get("skipped") or not isinstance(failure, dict):
        return
    if function["name"] == "patch_files" and failure.get("reason") == "patch_manifest":
        path = _manifest_read_target(_object(function.get("arguments"), MAX_RESUME_RESULT_CHARS), result)
        if path:
            return index, path, result
        return
    bad_arguments = (function["name"] == "edit_lines" and failure == {"reason": "edit_arguments"})
    bad_format = failure.get("source") == "read_id" and failure.get("reason") in EDIT_FORMAT_FAILURES
    bad_revision = failure.get("source") == "read_id" and failure.get("reason") in (
        "missing_revision", "invalid_revision", "unknown_read_id", "stale_revision")
    if not (bad_arguments or bad_format or bad_revision):
        return
    args = _object(function.get("arguments"), MAX_RESUME_RESULT_CHARS)
    if function["name"] == "edit_file" and (not bad_revision or not isinstance(args, dict)
            or set(args) not in ({"path", "read_id", "edits"}, {"path", "read_id", "old", "new"})):
        return
    if function["name"] == "patch_files":
        files, stopped = args.get("files"), result.get("stopped_file")
        if (result.get("changed_files") != 0 or not isinstance(files, list)
                or type(stopped) is not int or not 1 <= stopped <= len(files) <= MAX_BATCH_FILES):
            return
        args = files[stopped - 1]
    path = args.get("path") if isinstance(args, dict) else None
    if isinstance(path, str) and 0 < len(path) <= 4096:
        return index, path, result


def recent_tool_results(messages, check_cancelled):
    """Walk only closed groups after the last user request, newest observation first."""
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
        first = len(messages) - len(tail) + index + 1
        for offset in reversed(range(len(calls))):
            yield first + offset, calls[offset]["function"], results[offset]


def recent_read_results(messages, check_cancelled, *, retained=(), include_edit_results=False, since_command=False):
    """Yield versions with optional read windows from closed groups after the last user request."""
    for _, function, message in recent_tool_results(messages, check_cancelled):
        if since_command and function.get("name") == "run":
            break
        if function.get("name") in _READ_TOOLS:
            result = _object(message.get("content"), MAX_RESUME_RESULT_CHARS)
            for version, window, _ in _visible_reads(function, result, message["tool_call_id"] in retained):
                yield version, window
        elif include_edit_results:
            for version in _visible_edit_results(function, message):
                yield version, None


def rechecked_source_results(messages, current, check_cancelled):
    """Copy renewed handles into matching source metadata, never text or past proposals."""
    updates = {}
    for index, function, message in recent_tool_results(messages, check_cancelled):
        if function.get("name") not in _READ_TOOLS:
            continue
        result = _object(message.get("content"), MAX_RESUME_RESULT_CHARS)
        for (path, digest, previous), _, row in _visible_reads(function, result, False):
            identity = current.get((path, digest))
            if identity and identity != previous and not row.get("context_retained"):
                row["read_id"] = identity
                updates[index] = result
    return updates


def recent_visible_reads(messages, check_cancelled, *, retained=(), include_edit_results=False):
    """Yield observations from closed tool groups in the current request."""
    for version, _ in recent_read_results(messages, check_cancelled, retained=retained,
                                          include_edit_results=include_edit_results):
        yield version


def command_settled(result):
    """A normal test failure can still produce a reliable command result."""
    return (result.get("approved") is True and type(result.get("returncode")) is int
            and result["returncode"] >= 0 and "error" not in result
            and not any(result.get(key) for key in ("timed_out", "output_limited", "outcome",
                                                    "interrupted", "cancelled", "skipped")))


class CommandReads:
    """Remember which sources were live before a batch of foreground commands."""

    def __init__(self, tools, previous=None):
        self.config = tools.config
        self.owner = tools._conversation_version
        self.revision = tools._jobs_revision
        self.deferred = False
        earlier = previous.versions if previous and previous.current(tools) else ()
        live = tuple(version for _, version in tools.read_versions.snapshot())
        self.versions = (earlier + live)[-MAX_READ_VERSIONS:] if not tools.jobs.unsettled() else ()

    def current(self, tools):
        return (bool(self.versions) and tools.config is self.config and tools._conversation_version == self.owner
                and tools.jobs.revision == self.revision and not tools.jobs.unsettled())

    def defer(self, verified):
        """Keep only previously eligible, freshly matched digests for the next command."""
        versions = tuple(version for version in self.versions if version in verified)
        if not versions:
            return None
        pending = copy(self)
        pending.versions = versions
        pending.deferred = True
        return pending

    def eligible(self, tools):
        # New reads (including attached references) have their own live IDs.
        # Never revoke those when a replacement notice is too large to send.
        if self.deferred or not self.current(tools):
            return set()
        fresh_paths = {parts for _, (parts, _) in tools.read_versions.snapshot()}
        return {version for version in self.versions if version[0] not in fresh_paths}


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

    def projected_id_width(self, ahead):
        """Each intervening text read can allocate at most one new version."""
        return len(self._prefix) + len(str(self._sequence + ahead))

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
