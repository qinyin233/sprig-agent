"""Bind visible failed checks to approved edits and their follow-up observations."""

from .check_failures import complete_output
from .context import failed_checks, visible_read_ranges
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
    """Require one visible warning and complete successful receipts for the entire response."""
    tail = messages[-MAX_RESUME_MESSAGES:]
    edits = _failed_edits(config, tail, len(tail), failures)
    targets = []
    warned = False
    for call, receipt in edits:
        check_cancelled()
        # Use the exact receipt captured before request-only review annotations.
        original, clue = shown.get(call["id"], (receipt.get("content"), False))
        bound = _receipt_targets(call, original, check_cancelled)
        if not bound or len(targets) + len(bound) > MAX_RESUME_READS:
            return ()
        targets.extend(bound)
        warned |= clue
    if (not warned or len({path for path, _, _ in targets}) != len(targets)
            or len({identity for _, _, identity in targets}) != len(targets)):
        return ()
    return tuple(targets)


def cutoff_checkpoint(config, batch, history, projected, step, *, inspected, check_cancelled):
    """Caller has recognized the application cutoff notice. Never drop a call from the actual request."""
    if step != batch.step + (3 if inspected else 2):
        return (), ()
    end = len(history)
    if inspected:
        # Only pass over an identical batch of failed text inspections. Any
        # useful, ambiguous, superseded or truncated observation ends recovery.
        end, original = _batch(history, end)
        index, shown = _batch(projected, len(projected))
        if not original or len(original) != len(shown):
            return (), ()
        for (call, receipt), (visible, row) in zip(original, shown):
            check_cancelled()
            if call != visible or receipt.get("content") != row.get("content"):
                return (), ()
            result = historical_object(receipt.get("content"), MAX_RECEIPT_CHARS)
            args = historical_object(call["function"].get("arguments"), MAX_ARGUMENT_CHARS)
            if (args is None or args.get("image") or not result or not isinstance(result.get("error"), str)
                    or any(k in result for k in ("approved", "content", "read_id", "outcome", "skipped", "cancelled",
                                                 "truncated", "context_elided", "interrupted", "partial"))):
                return (), ()
        projected = projected[:index]
    failures = list(failed_checks(config, projected))
    if ({projected[i]["tool_call_id"] for i, _, _ in failures} != batch.failures
            or any(not command_settled(r) or r.get("partial") or r.get("output_truncated")
                   or r.get("output_context_truncated") for _, _, r in failures)):
        return (), ()
    # The original checkpoint must end in the failed-check notice. Exclude
    # only the cutoff notice from this bounded view of the saved history.
    return history[max(0, end - 1 - MAX_RESUME_MESSAGES):end - 1], projected


def visible_checkpoint_edits(config, history, projected, failures, check_cancelled, *, with_reads=False):
    """Join local edit links to unabridged tool calls immediately before a failed checkpoint."""
    tail = history[-MAX_RESUME_MESSAGES:]
    original = _failed_edits(config, tail, len(tail), failures)
    if not original or {projected[i]["tool_call_id"] for i, _, _ in failed_checks(config, projected)} != failures:
        return ()
    last = original[-1][1]["tool_call_id"]
    end = next((i + 1 for i in range(len(projected) - 1, max(-1, len(projected) - MAX_RESUME_MESSAGES - 1), -1)
                if projected[i].get("tool_call_id") == last), None)
    if end is None:
        return ()
    start, visible = _batch(projected, end)
    if len(original) != len(visible):
        return ()
    matches, has_read = [], False
    for i, ((call, receipt), (shown, result)) in enumerate(zip(original, visible), start + 1):
        check_cancelled()
        if call != shown:
            return ()
        actual = historical_object(receipt["content"], MAX_RECEIPT_CHARS)
        displayed = historical_object(result["content"], MAX_RECEIPT_CHARS)
        if not displayed or not actual:
            return ()
        if with_reads and call["function"]["name"] == "read_file":
            # A mixed batch may support an earlier warning only. Do not treat a
            # read as an edit or enable the restricted final repair tool set.
            if (actual != displayed or not valid_read_id(actual.get("read_id"))
                    or not isinstance(actual.get("content"), str)
                    or any(actual.get(k) for k in ("error", "skipped", "context_elided", "truncated",
                                                    "interrupted", "cancelled", "outcome"))):
                return ()
            has_read = True
            continue
        if _completed(call, receipt.get("content"), check_cancelled) is None:
            return ()
        # Only the earlier request-local Python review can differ.
        rows = displayed.get("files", [displayed])
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            return ()
        for old, new in zip(actual.get("files", [actual]), rows):
            if "python_api_review" in new:
                old["python_api_review"] = new["python_api_review"]
        if actual != displayed:
            return ()
        matches.append((i, receipt, displayed))
    return matches if has_read == with_reads else ()


def _receipt_targets(call, original, check_cancelled):
    result = _completed(call, original, check_cancelled)
    if not result:
        return ()
    rows = result.get("files", [result])
    if len(rows) > MAX_RESUME_READS or any(not valid_read_id(row.get("read_id"))
                                           or not isinstance(row.get("sha256"), str) for row in rows):
        return ()
    return tuple((row["path"], row["sha256"], row["read_id"]) for row in rows)


def _inspection_start(tail, end, check_cancelled):
    """Step over consecutive completed source-only batches, never a command or a user."""
    while end and tail[end - 1]["role"] == "tool":
        end, reads = _batch(tail, end)
        if not reads:
            return None
        for call, row in reads:
            check_cancelled()
            if call["function"]["name"] not in ("read_file", "search", "grep", "project_map"):
                return None
            data = historical_object(row["content"], MAX_RECEIPT_CHARS)
            if not data or any(key in data for key in ("error", "skipped", "context_elided", "cancelled",
                                                       "outcome", "interrupted", "approved", "partial")):
                return None
    return end


def inspected_targets(config, messages, failures, check_cancelled):
    """An unabridged failed check followed by complete new observations of the edited versions."""
    tail = messages[-MAX_RESUME_MESSAGES:]
    end = _inspection_start(tail, len(tail), check_cancelled)
    if not end or end == len(tail):
        return ()
    group = _failed_edits(config, tail, end, failures)
    if not group or any(not complete_output(row) for _, _, row in failed_checks(config, tail[:end])):
        return ()
    targets = []
    for call, row in group:
        check_cancelled()
        if not (bound := _receipt_targets(call, row["content"], check_cancelled)):
            return ()
        targets.extend(bound)
        if len(targets) > MAX_RESUME_READS:
            return ()
    windows = {version for version, spans in visible_read_ranges(tail[end:], check_cancelled) if spans}
    if not windows or windows != set(targets):
        return ()
    return tuple(targets)


def patch_retry_targets(config, messages, failures, check_cancelled):
    """A failed checkpoint, optional source inspections, then one rejected patch format.

    Treat the rejected arguments as opaque. Derive all paths and versions from
    the earlier approved receipt. Never infer an intended edit or replay it.
    """
    tail = messages[-MAX_RESUME_MESSAGES:]
    end, refused = _batch(tail, len(tail))
    if len(refused) != 1 or refused[0][0]["function"]["name"] != "patch_files":
        return ()
    result = historical_object(refused[0][1]["content"], MAX_RECEIPT_CHARS)
    if not result or result.get("changed") is not False or not result.get("error"):
        return ()
    failure = result.get("edit_failure")
    if not isinstance(failure, dict):
        return ()
    allowed = {"changed", "error", "edit_failure"}
    if failure.get("reason") == "patch_manifest":
        if failure.get("issue") not in ("files_array", "files_field", "file_entry", "patch_text"):
            return ()
    elif (failure.get("reason") == "patch_format" and failure.get("source") == "read_id"
          and failure.get("issue") in ("missing_change", "missing_anchor", "empty_hunk", "bare_cr")):
        allowed.update(("requested_files", "changed_files", "unchanged_files", "stopped_file", "detail"))
        total, changed, unchanged, stopped = (result.get(key) for key in (
            "requested_files", "changed_files", "unchanged_files", "stopped_file"))
        if (any(type(count) is not int for count in (total, changed, unchanged, stopped))
                or changed or unchanged or not 1 <= stopped <= total):
            return ()
    else:
        return ()
    if result.keys() - allowed:
        return ()
    end = _inspection_start(tail, end, check_cancelled)
    edits = _failed_edits(config, tail, end, failures)
    if len(edits) != 1:
        return ()
    (call, row), = edits
    return _receipt_targets(call, row["content"], check_cancelled)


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
