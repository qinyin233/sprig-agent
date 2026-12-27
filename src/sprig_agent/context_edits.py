"""Project completed edits on overflow while keeping original receipts and protocol state."""
import json
from pathlib import PurePosixPath

from .config import redact
from .context_folding import historical_object
from .edit_batch import MAX_BATCH_FILES, deferred_result
from .json_budget import JSON_OPTIONS
from .model_json import OMITTED_ARGUMENTS_KEY, matches_argument_error
from .multi_patch import patch_action, patch_set
from .revisions import valid_read_id
from .tool_feedback import rejected_unknown_call

MAX_ARGUMENT_CHARS = 2 * 1024 * 1024
MAX_RECEIPT_CHARS = 65536
EDIT_RECEIPT = {"approved", "changed", "path", "read_id", "sha256", "syntax"}
PATCH_RECEIPT = {"approved", "changed", "batch_id", "requested_files", "changed_files", "unchanged_files", "files"}


def edit_path(value, *, by_line=False, check_cancelled=None):
    if not isinstance(value, dict) or not isinstance(value.get("path"), str) or not 1 <= len(value["path"]) <= 4096:
        return None
    try:
        value["path"].encode("utf-8")
    except UnicodeError:
        return None
    if not by_line and "read_id" in value:
        if (not valid_read_id(value["read_id"]) or set(value) not in (
                {"path", "read_id", "edits"}, {"path", "read_id", "old", "new"})
                or ("old" in value and not value["old"])):
            return None
        value = {k: v for k, v in value.items() if k != "read_id"}
    if by_line:
        if not valid_read_id(value.get("read_id")):
            return None
        if set(value) == {"path", "read_id", "patch"}:
            from .line_patch import HEADER
            patch = value["patch"]
            if not isinstance(patch, str) or not patch or len(patch) > 512 * 1024:
                return None
            header, _, body = patch.partition('\n')
            header = header.removesuffix('\r')
            if (header != "@@" and not HEADER.fullmatch(header)) or not body.startswith((" ", "+", "-")):
                return None
            try:
                if len(patch.encode('utf-8')) > 512 * 1024:
                    return None
            except UnicodeError:
                return None
        elif set(value) == {"path", "read_id", "edits"}:
            from .line_edits import validate_edits
            try:
                validate_edits(value["edits"], 512 * 1024, check_cancelled or (lambda: None))
            except (ValueError, TypeError):
                return None
        else:
            return None
    elif set(value) == {"path", "old", "new"}:
        if not all(isinstance(value[key], str) for key in ("old", "new")) or value["old"] == value["new"]:
            return None
    elif set(value) == {"path", "edits"}:
        edits = value["edits"]
        if (not isinstance(edits, list) or not 1 <= len(edits) <= 32
                or any(not isinstance(edit, dict) or set(edit) != {"old", "new"}
                       or not all(isinstance(edit[key], str) for key in ("old", "new")) for edit in edits)):
            return None
    elif set(value) == {"path", "sha256", "line_edits"}:
        from .line_edits import validate_edits
        digest = value["sha256"]
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            return None
        try:
            validate_edits(value["line_edits"], 512 * 1024, check_cancelled or (lambda: None))
        except (ValueError, TypeError):
            return None
    else:
        return None
    return value["path"]


def completed_paths(name, arguments, result, check_cancelled):
    # Unknown receipt fields may signal a new failure mode. Leave them intact.
    allowed = PATCH_RECEIPT if name == "patch_files" else EDIT_RECEIPT
    if (not arguments or not result or result.get("approved") is not True or result.get("changed") is not True
            or result.keys() - allowed):
        return None
    if name != "patch_files":
        path = edit_path(arguments, by_line=name == "edit_lines", check_cancelled=check_cancelled)
        if path and result.get("path") == path:
            return {"path": path}
        return None
    if set(arguments) != {"files"} or not isinstance(result.get("files"), list):
        return None
    try:
        files = patch_set(arguments["files"])
    except ValueError:
        return None
    # Require an individual, matching receipt for every path. A completed
    # prefix, an omitted row or a no-op must not hide the rest of a patch.
    total = len(files)
    counts = (result.get("requested_files"), result.get("changed_files"), result.get("unchanged_files"))
    if len(result["files"]) != total or any(type(n) is not int for n in counts) or counts != (total, total, 0):
        return None
    paths = []
    for number, (entry, row) in enumerate(zip(files, result["files"]), 1):
        action, arguments = patch_action(entry)
        path = edit_path(arguments, by_line=action == "edit_lines", check_cancelled=check_cancelled)
        if (not path or not isinstance(row, dict) or type(row.get("file")) is not int
                or row["file"] != number or row.get("path") != path
                or row.get("changed") is not True or not valid_read_id(row.get("read_id"))
                or set(row) - {"file", "path", "changed", "read_id", "sha256"}):
            return None
        paths.append(path)
    return {"paths": paths}


def combined_edit_path(messages, index, position, ambiguous, check_cancelled, *, cutoff=None):
    """A deferral alone proves nothing. Follow it only inside a closed, ordered tool group."""
    batch = messages[index]["tool_calls"]
    end = index + 1 + len(batch)
    if not 1 <= position < len(batch) <= MAX_BATCH_FILES or end > (len(messages) if cutoff is None else cutoff):
        return None
    results = messages[index + 1:end]
    if any(call["id"] in ambiguous or row.get("role") != "tool" or row.get("tool_call_id") != call["id"]
           for call, row in zip(batch, results)):
        return None
    marker = historical_object(results[position - 1].get("content"), MAX_RECEIPT_CHARS)
    target = marker.get("deferred_to_call") if marker else None
    if (type(target) is not int or not position < target <= len(batch)
            or marker.get("changed") is not False or marker != deferred_result(target)):
        return None
    first, last = (batch[i - 1]["function"] for i in (position, target))
    if first["name"] != "edit_lines" or last["name"] != "edit_lines":
        return None
    original = historical_object(first.get("arguments"), MAX_ARGUMENT_CHARS)
    final = historical_object(last.get("arguments"), MAX_ARGUMENT_CHARS)
    receipt = historical_object(results[target - 1].get("content"), MAX_RECEIPT_CHARS)
    path = edit_path(original, by_line=True, check_cancelled=check_cancelled)
    if (path and completed_paths("edit_lines", final, receipt, check_cancelled)
            and original["read_id"] == final["read_id"] and PurePosixPath(path) == PurePosixPath(final["path"])):
        return path


def _project(intent, replacements):
    """Mirror the canonical change into its validated native block, retaining opaque reasoning."""
    calls = []
    for call in intent["tool_calls"]:
        if call["id"] in replacements:
            _, encoded = replacements[call["id"]]
            call = {**call, "function": {**call["function"], "arguments": encoded}}
        calls.append(call)
    projected = {**intent, "tool_calls": calls}
    if intent.get("native_state") is not None:
        state = intent["native_state"]
        blocks = []
        for block in state["output"]:
            if block["type"] == "tool_use" and block["id"] in replacements:
                block = {**block, "input": replacements[block["id"]][0]}
            elif block["type"] == "function_call" and block["call_id"] in replacements:
                block = {**block, "arguments": replacements[block["call_id"]][1]}
            blocks.append(block)
        projected["native_state"] = {**state, "output": blocks}
    return projected


def omit_invalid_arguments(messages, check_cancelled=None):
    """Keep the call and receipt without replaying invalid or oversized unknown inputs."""
    if not any(row.get("role") == "tool" and isinstance(value := row.get("content"), str)
               and len(value) <= 256 and ('"argument_error"' in value or '"unknown tool' in value)
               for row in messages):
        return messages
    from .native_protocols import validate_state

    projected = list(messages)
    seen, completed, ambiguous = set(), set(), set()
    for row in messages:
        if row.get("role") == "tool":
            identity = row.get("tool_call_id")
            if identity in completed:
                ambiguous.add(identity)
            completed.add(identity)
        for call in row.get("tool_calls", ()):
            if call["id"] in seen:
                ambiguous.add(call["id"])
            seen.add(call["id"])
    for index, intent in enumerate(messages):
        if check_cancelled:
            check_cancelled()
        calls = intent.get("tool_calls")
        if not calls or intent.get("role") != "assistant" or "sprig_check" in intent:
            continue
        results = messages[index + 1:index + 1 + len(calls)]
        if len(results) != len(calls) or any(
                row.get("role") != "tool" or row.get("tool_call_id") != call["id"] or call["id"] in ambiguous
                for row, call in zip(results, calls)):
            continue
        replacements = {}
        for row, call in zip(results, calls):
            content = row.get("content")
            if not isinstance(content, str) or len(content) > 256:
                continue
            if '"argument_error"' in content:
                # A receipt alone must not hide valid arguments.
                batch = len(calls) > 1 and all(item["function"]["name"] in ("edit_file", "edit_lines") for item in calls)
                if not matches_argument_error(call["function"], content, batch=batch):
                    continue
            elif not rejected_unknown_call(call["function"], content):
                continue
            marker = {OMITTED_ARGUMENTS_KEY: True}
            replacements[call["id"]] = marker, json.dumps(marker, **JSON_OPTIONS)
        if replacements:
            if "native_state" in intent:
                validate_state(intent["native_state"], intent)
            projected[index] = _project(intent, replacements)
    return projected


def fit_edit_bodies(config, messages, calls, ambiguous, excess, wire_size, check_cancelled):
    """Offer only enough additional savings to fit. The caller rechecks the entire wire request."""
    candidates = []
    for index, intent in enumerate(messages):
        if check_cancelled:
            check_cancelled()
        if intent.get("role") != "assistant" or "sprig_check" in intent:
            continue
        batch = intent.get("tool_calls", [])
        results = messages[index + 1:index + 1 + len(batch)]
        if len(results) != len(batch) or any(
                row.get("role") != "tool" or row.get("tool_call_id") != call.get("id")
                for call, row in zip(batch, results)):
            continue
        for position, (call, row) in enumerate(zip(batch, results), 1):
            identity, function = call["id"], call["function"]
            name = function["name"]
            if (identity in ambiguous or identity not in calls
                    or name not in {"edit_file", "edit_lines", "patch_files"}):
                continue
            if check_cancelled:
                check_cancelled()
            raw = function.get("arguments")
            if not isinstance(raw, str) or len(raw) < 128:
                continue
            args = historical_object(raw, MAX_ARGUMENT_CHARS)
            receipt = historical_object(row.get("content"), MAX_RECEIPT_CHARS)
            paths = completed_paths(name, args, receipt, check_cancelled)
            if name == "edit_lines" and receipt and "deferred_to_call" in receipt:
                path = combined_edit_path(messages, index, position, ambiguous, check_cancelled)
                paths = {"path": path} if path else None
            if not paths or "[REDACTED]" in json.dumps(paths):
                continue
            marker = {**paths, "context_elided": True, "note": (
                "Approved edit completed. Body omitted to fit this request. Read current files before editing again.")}
            if redact(marker, config.secrets) != marker:
                continue
            encoded = json.dumps(marker, **JSON_OPTIONS)
            # Messages sends a JSON object. The other protocols send an encoded string.
            old, new = (args, marker) if config.wire_api == "messages" else (raw, encoded)
            before, after = wire_size(old), wire_size(new)
            if before - after >= 128:
                candidates.append((before - after, index, identity, marker, encoded, before, after))
    changes, replacements = [], {}
    for savings, index, identity, marker, encoded, before, after in sorted(candidates, key=lambda row: -row[0]):
        replacements.setdefault(index, {})[identity] = marker, encoded
        changes.append({"message": calls[identity][0], "tool_call_id": identity, "fields": ["arguments"],
                        "operation": "compact_completed_edit", "before_bytes": before, "after_bytes": after})
        excess -= savings
        if excess <= 0:
            break
    selected = messages[:]
    for index, group in replacements.items():
        selected[index] = _project(messages[index], group)
    return selected, changes
