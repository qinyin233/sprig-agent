"""Locate a visible failed checkpoint followed only by settled foreground probes."""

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


def checked_targets(config, messages, failures, renewed, check_cancelled):
    """Require the original edit bodies, failed checks and a live renewed ID for every file."""
    tail = messages[-MAX_RESUME_MESSAGES:]
    end = len(tail)
    while end and application_origin(tail[end - 1]):
        end -= 1
    checks = config.fixed_checks()
    probes = 0
    while end and tail[end - 1]["role"] == "tool":
        end, batch = _batch(tail, end)
        if not batch or "sprig_check" in tail[end]:
            return ()
        for call, row in batch:
            check_cancelled()
            function = call["function"]
            args = historical_object(function.get("arguments"), MAX_ARGUMENT_CHARS)
            result = historical_object(row.get("content"), MAX_RECEIPT_CHARS)
            if (function["name"] != "run" or not args or args.get("background") or args.get("backup")
                    or any(args.get("argv") == list(argv) and args.get("cwd", ".") == cwd for argv, cwd in checks)
                    or not result or not command_settled(result) or result.get("context_elided")
                    or result.get("command_changes") or not isinstance(result.get("output"), str)):
                return ()
            probes += 1
    if not probes or not end or not application_origin(tail[end - 1]):
        return ()
    # The application notice follows one pair per independently approved check.
    end -= 1
    start = end - 2 * len(checks)
    if start < 2 or any(tail[i].get("sprig_check") != "edit-check" for i in range(start, end, 2)):
        return ()
    phase = tail[start:end]
    visible = {phase[i]["tool_call_id"] for i, _, _ in failed_checks(config, phase)}
    if not failures or visible != failures:
        return ()

    _, edits = _batch(tail, start)
    targets = []
    for call, row in edits:
        check_cancelled()
        function = call["function"]
        name = function["name"]
        args = historical_object(function.get("arguments"), MAX_ARGUMENT_CHARS)
        result = historical_object(row.get("content"), MAX_RECEIPT_CHARS)
        if name not in ("edit_lines", "edit_file", "patch_files") or not completed_paths(
                name, args, result, check_cancelled):
            return ()
        for receipt in result.get("files", [result]):
            path, digest = receipt["path"], receipt.get("sha256")
            current = renewed.get((path, digest)) if isinstance(digest, str) else None
            if not current or not valid_read_id(receipt.get("read_id")) or len(targets) >= MAX_RESUME_READS:
                return ()
            targets.append((path, digest, current[0]))
    return tuple(targets)
