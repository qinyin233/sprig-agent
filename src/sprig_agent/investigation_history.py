"""Bounded source observations and explicit, local read-only investigation review."""
from dataclasses import dataclass
import io
import json
import re

from .config import redact
from .message_origin import INVESTIGATION_KEY, ORIGIN, application_message, application_origin
from .tools import ToolError

IDENTITY = re.compile(r"[0-9a-f]{32}")
MAX_READS = 8
MISSING = "no complete investigation with that ID in this conversation"
USAGE = "Use /investigations [list [OFFSET] | show ID | verify ID]. Use at least 8 unique hex digits."
LOCAL = "Local read-only investigation. Use /investigations to review."


def observe(reads, result):
    """Only full physical lines with a known file revision can be compared later."""
    result.pop("read_id", None)
    digest = result.pop("sha256", None)
    if (len(reads) >= MAX_READS or not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest)
            or not result.get("content") or "error" in result or result.get("line_truncated")
            or "edit_limit_bytes" in result or "byte_offset" in result):
        return
    if "ranges" in result:
        lines = result["ranges"]
    elif "end_line" in result:
        lines = [[result["offset"], result["end_line"]]]
    elif not result.get("truncated"):
        lines = [[1, sum(1 for _ in io.StringIO(result["content"], newline=""))]]
    else:
        return
    # A fingerprint is deliberately too short to serve as an edit_file revision.
    item = {"path": result["path"], "lines": lines, "fingerprint": digest[:24]}
    if lines and item not in reads:
        reads.append(item)


@dataclass(frozen=True)
class Report:
    scope: str
    task: str
    result: dict
    private: bool = False


def local_record(scope, task, result):
    return {**application_message(LOCAL), INVESTIGATION_KEY: {"scope": scope, "task": task, "result": result}}


def validate_record(row):
    """No model messages or action identifiers are accepted in a private report."""
    if (set(row) != {"role", "content", ORIGIN, INVESTIGATION_KEY} or not application_origin(row)
            or row["content"] != LOCAL):
        raise ValueError("invalid investigation origin")
    data = row[INVESTIGATION_KEY]
    if not isinstance(data, dict) or set(data) != {"scope", "task", "result"}:
        raise ValueError("invalid investigation data")
    scope, task, result = data["scope"], data["task"], data["result"]
    if (not isinstance(scope, str) or not 1 <= len(scope.encode()) <= 4096 or "\0" in scope
            or not isinstance(task, str) or not task.strip() or "\0" in task or len(task.encode()) > 2048
            or not isinstance(result, dict)
            or set(result) - {"approved", "status", "model_calls", "investigation_id", "findings", "truncated", "source_reads"}
            or result.get("approved") is not True or result.get("status") != "complete"
            or not isinstance(result.get("investigation_id"), str) or not IDENTITY.fullmatch(result["investigation_id"])
            or type(result.get("model_calls")) is not int or not 1 <= result["model_calls"] <= 3
            or type(result.get("truncated")) is not bool
            or not isinstance(result.get("findings"), str) or not result["findings"].strip()
            or len(result["findings"]) > 4096):
        raise ValueError("invalid investigation report")
    reads = result.get("source_reads", [])
    if (not isinstance(reads, list) or len(reads) > MAX_READS or not all(map(_valid_read, reads))
            or len(json.dumps(result, ensure_ascii=False).encode()) > 4096):
        raise ValueError("invalid investigation receipts")
    return Report(scope, task, result, True)


def _reports(history, check, only=None, *, include_private=True):
    reports, calls, invalid = {}, {}, set()
    for row in history or ():
        check()
        if INVESTIGATION_KEY in row:
            calls = {}
            if include_private:
                entry = validate_record(row)
                key = entry.result["investigation_id"]
                if (only is None or key == only) and key not in invalid:
                    before = reports.pop(key, None)
                    if before and (before.scope != entry.scope or before.task != entry.task):
                        invalid.add(key)
                    else:
                        reports[key] = entry
            continue
        if row["role"] != "tool":
            calls = {call["id"]: call["function"]["arguments"] for call in row.get("tool_calls", ())
                     if call["function"]["name"] == "explore"} if row["role"] == "assistant" else {}
            continue
        call = calls.get(row["tool_call_id"])
        content = row["content"]
        if (call is None or not isinstance(content, str) or len(content) > 4096
                or only is not None and only not in content):
            continue
        try:
            result = json.loads(content)
            if (not isinstance(result, dict) or result.get("approved") is not True
                    or result.get("status") != "complete" or not isinstance(result.get("findings"), str)
                    or not result["findings"].strip()):
                continue
            identity = result.get("investigation_id")
            if (not isinstance(identity, str) or not IDENTITY.fullmatch(identity) or identity in invalid
                    or only is not None and identity != only):
                continue
            arguments = json.loads(call)
        except (ValueError, RecursionError, TypeError):
            if only is not None:
                raise ToolError(MISSING) from None
            continue
        original = reports.pop(identity, None)
        if isinstance(arguments, dict) and isinstance(arguments.get("task"), str):
            if original is None and "resume" not in arguments and isinstance(arguments.get("path", "."), str):
                reports[identity] = Report(arguments.get("path", "."), arguments["task"], result)
                continue
            if original and arguments.get("resume") == identity and "path" not in arguments:
                reports[identity] = Report(original.scope, original.task, result)
                continue
        invalid.add(identity)
    return reports


def previous_report(parent, identity, *, include_private=False):
    """Model-initiated continuation cannot retrieve the user's private reports."""
    previous = _reports(parent._current_history, parent._check_cancelled, identity,
                        include_private=include_private).get(identity)
    if previous is None:
        raise ToolError(MISSING)
    check_visibility(parent.tools, previous)
    return previous.scope, {"original_task": previous.task, "findings": previous.result["findings"],
                            "truncated": previous.result.get("truncated") is not False}


def select_report(history, check, prefix):
    if isinstance(prefix, str) and re.fullmatch(r"[0-9a-f]{8,32}", prefix):
        selected = [entry for key, entry in _reports(history, check).items() if key.startswith(prefix)]
        if len(selected) == 1:
            return selected[0]
    raise ValueError("Use a unique completed investigation ID from /investigations list.")


def _valid_read(item):
    if not isinstance(item, dict) or set(item) != {"lines", "path", "fingerprint"}:
        return False
    lines, fingerprint = item["lines"], item["fingerprint"]
    return (isinstance(item["path"], str) and isinstance(fingerprint, str)
            and re.fullmatch("[0-9a-f]{24}", fingerprint) and isinstance(lines, list) and lines
            and all(isinstance(pair, list) and len(pair) == 2 and all(type(n) is int for n in pair)
                    and 1 <= pair[0] <= pair[1] for pair in lines))


def check_visibility(tools, report):
    """Re-check source paths without reading file bodies or creating edit handles."""
    try:
        scope = tools._parts(report.scope)
        reads = report.result.get("source_reads", [])
        if not isinstance(reads, list) or len(reads) > MAX_READS or not all(map(_valid_read, reads)):
            raise ValueError
        for item in reads:
            tools._require_tool("read_file")
            parts = tools._parts(item["path"])
            if len(parts) <= len(scope) or parts[:len(scope)] != scope:
                raise ValueError
    except (ToolError, OSError, ValueError):
        raise ValueError("Investigation sources are no longer available under the current policy.") from None


def verify(tools, report):
    reads = report.result.get("source_reads", [])
    if not isinstance(reads, list) or len(reads) > MAX_READS or not all(map(_valid_read, reads)):
        raise ValueError("Invalid investigation source records.")
    files = []
    checked = {}
    for item in reads:
        path = item["path"]
        status = "unavailable"
        tools._check_cancelled()
        try:
            scope, parts = tools._parts(report.scope), tools._parts(path)
            if len(parts) > len(scope) and parts[:len(scope)] == scope:
                # Uses current read permissions, path identity and file privacy checks.
                if parts not in checked:
                    (_, _, digest), = tools.verification_stamp((path,))
                    checked[parts] = digest.hex()[:24]
                status = "same" if checked[parts] == item["fingerprint"] else "changed"
        except (ToolError, OSError, ValueError):
            pass
        files.append({"path": path, "status": status})
    return {"id": report.result["investigation_id"], "files": files, "claims_verified": False}


def lookup(history, tools, arguments):
    """No model request, edit handle, changes to history or reactivation of a task."""
    config = tools.config
    limit = min(config.max_output, 4096)

    def fits(data):
        return len(json.dumps(redact(data, config.secrets), ensure_ascii=False).encode()) <= limit

    if not arguments or arguments[0] == "list":
        reports = _reports(history, tools._check_cancelled)
        if len(arguments) > 2 or len(arguments) == 2 and not re.fullmatch("[0-9]{1,8}", arguments[1]):
            raise ValueError(USAGE)
        offset = int(arguments[1]) if len(arguments) == 2 else 0
        entries = []
        ids = list(reversed(reports))
        for index, identity in enumerate(ids[offset:offset + 10], offset):
            entry = reports[identity]
            reads = entry.result.get("source_reads")
            item = {"id": identity, "reads": len(reads) if isinstance(reads, list) else 0}
            if entry.private:
                item["private"] = True
            task = redact(entry.task, config.secrets)
            labeled = {**item, "task": task[:80] + ("…" if len(task) > 80 else "")}
            if fits({"reports": [*entries, labeled], "next_offset": index + 1}):
                item = labeled
            if not fits({"reports": [*entries, item], "next_offset": index + 1}):
                break
            entries.append(item)
        next_offset = offset + len(entries)
        if not entries and next_offset < len(ids):
            raise ValueError("Investigation ID exceeds the current output limit.")
        result = {"reports": entries, "next_offset": next_offset if next_offset < len(ids) else None}
    elif (len(arguments) == 2 and arguments[0] in {"show", "verify"}
          and re.fullmatch(r"[0-9a-f]{8,32}", arguments[1])):
        report = select_report(history, tools._check_cancelled, arguments[1])
        result = verify(tools, report) if arguments[0] == "verify" else report.result
    else:
        raise ValueError(USAGE)
    if not fits(result):
        raise ValueError("Investigation report exceeds the current output limit.")
    return redact(result, config.secrets)
