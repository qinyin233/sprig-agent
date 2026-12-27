"""Bind visible failed checks to approved edits and their follow-up observations."""

from .check_failures import complete_output
from .context import failed_checks
from .context_edits import MAX_ARGUMENT_CHARS, MAX_RECEIPT_CHARS, completed_paths
from .context_folding import historical_object
from .message_origin import application_origin
from .revisions import MAX_RESUME_MESSAGES, MAX_RESUME_READS, command_settled, valid_read_id


def _batch(messages, end):
    """Take the last complete group, preserving each call's matching receipt."""
    index = end - 1
    while index >= 0 and messages[index]["role"] == "tool":
        index -= 1
    if index < 0 or messages[index]["role"] != "assistant":
        return None, ()
    calls = messages[index].get("tool_calls", ())
    results = messages[index + 1:end]
    if (not calls or len(calls) != len(results)
            or any(row["tool_call_id"] != call["id"] for call, row in zip(calls, results))):
        return None, ()
    return index, tuple(zip(calls, results))


def _diagnostics_before(tail, end, checks, check_cancelled, *, complete=False):
    start, batch = _batch(tail, end)
    if not batch or "sprig_check" in tail[start]:
        return None
    for call, row in batch:
        check_cancelled()
        function = call["function"]
        args = historical_object(function.get("arguments"), MAX_ARGUMENT_CHARS)
        result = historical_object(row.get("content"), MAX_RECEIPT_CHARS)
        if (function["name"] != "run" or not args or args.get("background") or args.get("backup")
                or any(args.get("argv") == list(argv) and args.get("cwd", ".") == cwd for argv, cwd in checks)
                or not result or not command_settled(result) or result.get("context_elided")
                or result.get("command_changes") or not isinstance(result.get("output"), str)
                or (complete and (result.get("partial") or not complete_output(result)))):
            return None
    return start


def consecutive_diagnostics(config, messages, check_cancelled):
    """Two distinct responses with visible foreground results, never just two sibling calls."""
    tail = messages[-MAX_RESUME_MESSAGES:]
    end = len(tail)
    checks = config.fixed_checks()
    for _ in range(2):
        end = _diagnostics_before(tail, end, checks, check_cancelled, complete=True)
        if end is None:
            return False
    return True


def checked_targets(config, messages, failures, renewed, check_cancelled):
    """Require the original edit bodies, failed checks and a live renewed ID for every file."""
    tail = messages[-MAX_RESUME_MESSAGES:]
    end = len(tail)
    while end and application_origin(tail[end - 1]):
        end -= 1
    checks = config.fixed_checks()
    probes = 0
    while end and tail[end - 1]["role"] == "tool":
        end = _diagnostics_before(tail, end, checks, check_cancelled)
        if end is None:
            return ()
        probes += 1
    if not probes:
        return ()
    targets = []
    for call, row in _failed_edits(config, tail, end, failures):
        check_cancelled()
        result = _completed(call, row.get("content"), check_cancelled)
        if not result:
            return ()
        for receipt in result.get("files", [result]):
            path, digest = receipt["path"], receipt.get("sha256")
            current = renewed.get((path, digest)) if isinstance(digest, str) else None
            if not current or not valid_read_id(receipt.get("read_id")) or len(targets) >= MAX_RESUME_READS:
                return ()
            targets.append((path, digest, current[0]))
    return tuple(targets)


def reviewed_target(config, messages, failures, shown, check_cancelled):
    """A fresh local warning must have fit beside this exact single edit receipt."""
    tail = messages[-MAX_RESUME_MESSAGES:]
    edits = _failed_edits(config, tail, len(tail), failures)
    if len(edits) != 1:
        return ()
    (call, _), = edits
    original = shown.get(call["id"])
    if not original or call["function"]["name"] not in ("edit_lines", "edit_file"):
        return ()
    result = _completed(call, original, check_cancelled)
    if not result or not valid_read_id(result.get("read_id")) or not isinstance(result.get("sha256"), str):
        return ()
    return ((result["path"], result["sha256"], result["read_id"]),)


def _failed_edits(config, tail, end, failures):
    if not end or not application_origin(tail[end - 1]):
        return ()
    # The application notice follows one pair per independently approved check.
    end -= 1
    start = end - 2 * len(config.fixed_checks())
    if start < 2 or any(tail[i].get("sprig_check") != "edit-check" for i in range(start, end, 2)):
        return ()
    phase = tail[start:end]
    visible = {phase[i]["tool_call_id"] for i, _, _ in failed_checks(config, phase)}
    if not failures or visible != failures:
        return ()

    _, edits = _batch(tail, start)
    return edits


def _completed(call, content, check_cancelled):
    function = call["function"]
    name = function["name"]
    args = historical_object(function.get("arguments"), MAX_ARGUMENT_CHARS)
    result = historical_object(content, MAX_RECEIPT_CHARS)
    if not args or not result or name not in ("edit_lines", "edit_file", "patch_files"):
        return None
    if "added_line_endings" in result:
        # Accept only the precise separator adjustment shown at approval.
        # A malformed or incomplete receipt must never enable a repair.
        added = result.pop("added_line_endings")
        edits = args.get("edits")
        if (name != "edit_lines" or not isinstance(edits, list) or not isinstance(added, dict)
                or set(added) != {"eol", "edits"} or added["eol"] not in ("LF", "CRLF", "CR")
                or not isinstance(added["edits"], list) or not 1 <= len(added["edits"]) <= 32):
            return None
        previous = 0
        for number in added["edits"]:
            if type(number) is not int or not previous < number <= len(edits):
                return None
            edit = edits[number - 1]
            text = edit.get("new") if isinstance(edit, dict) else None
            if not isinstance(text, str) or not text or text.endswith(("\n", "\r")):
                return None
            previous = number
    return result if completed_paths(name, args, result, check_cancelled) else None
