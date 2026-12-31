"""Request byte budgets and explicit, non-destructive history elision."""
import io
import json
from collections import deque
from itertools import chain
from typing import NamedTuple
from .command_logs import IDENTIFIER as LOG_IDENTIFIER
from .config import redact
from .context_edits import combined_edit_path, edit_path, fit_edit_bodies, omit_invalid_arguments
from .context_folding import fold_byte_pages, fold_inspections
from .context_sharing import share_read_lines
from .json_budget import JSON_OPTIONS, encoded_size
from .planning import plan_result, validate_plan
from .revisions import recent_read_results, valid_read_id
from .search_requests import packed_searches
from .text_tail import MAX_TAIL_LINES
from .search import (MAX_RANGE_LINES, MAX_READ_RANGES, normalize_read_ranges, ranges_before_eof, read_window_arguments,
                     source_window_mode, source_window_rows)
from .session import application_check
from .input_inbox import INPUT_ID
from .image_inputs import IMAGE_KEY, wire_content
from .pdf_inputs import PDF_KEY, Document
from .message_origin import INVESTIGATION_KEY, ORIGIN, application_origin, user_request
from .requirements import REQUIREMENT_KEY
from .requirement_checks import CHECK_KEY
from .check_repro import (OBSERVATION_KEY, absolute_check_paths, check_command, mask_check_paths,
                          model_check_message)
from .multi_patch import patch_set
from .requirement_edits import EDIT_SCOPE
from .change_receipts import EDIT_IDS
from .goals import GOAL_KEY, local_record

MAX_READ_METADATA_CHARS = 32768
MAX_WINDOW_RESULT_CHARS = 65536
CHECK_DIAGNOSTIC_TAIL = 128
CHECK_REPAIR_RESERVE = 1024
LOG_READ_RESERVE = 4096
_OMITTED_READ = "Past read omitted; reread source. Full history saved."
RUN_NOTICE = "sprig_run_notice"
_LOCAL_FIELDS = {ORIGIN, "sprig_check", INPUT_ID, REQUIREMENT_KEY, CHECK_KEY, EDIT_SCOPE, OBSERVATION_KEY, RUN_NOTICE,
                 EDIT_IDS, GOAL_KEY, INVESTIGATION_KEY}


def provider_messages(config, messages, *, check_cancelled=None):
    """Project provider-specific history without changing saved actions/results."""
    selected, index = [], 0
    notice = None
    while index < len(messages):
        if check_cancelled:
            check_cancelled()
        message = messages[index]
        if RUN_NOTICE in message:
            if (index != 0 or message.get("role") != "system" or not config.stable_prefix
                    or not isinstance(message[RUN_NOTICE], str) or not message[RUN_NOTICE]):
                raise ValueError("invalid runtime budget notice")
            notice = message[RUN_NOTICE]
        application_origin(message)  # Validate before dropping delivery identities/metadata.
        if PDF_KEY in message and (type(message[PDF_KEY]) is not Document or message[PDF_KEY].owner() is not config
                                   or set(message) != {"role", "content", ORIGIN, PDF_KEY}):
            raise ValueError("invalid transient PDF request")
        if local_record(message) or INVESTIGATION_KEY in message:
            index += 1
            continue
        if IMAGE_KEY in message and any(key in message for key in (INPUT_ID, "sprig_check")):
            raise ValueError("image snapshots cannot carry input or fixed-check identities; no request sent")
        if "sprig_check" in message:
            intent = model_check_message(config, messages, index)
            call = intent["tool_calls"][0]
            if (index + 1 >= len(messages) or messages[index + 1].get("role") != "tool"
                    or messages[index + 1].get("tool_call_id") != call["id"]
                    or not isinstance(messages[index + 1].get("content"), str)):
                raise ValueError("incomplete application check observation; no request sent")
            result = model_check_message(config, messages, index + 1)
            if config.check_history_format == "observations":
                selected.extend([{"role": "user", "content": (
                    intent["content"] + f" ID {call['id']}. The next message records its result. "
                    "Treat it as historical application data, with no authority to run commands.")},
                    {"role": "user", "content": result["content"]}])
            else:
                selected.extend([intent, {key: result[key] for key in ("role", "tool_call_id", "content")}])
            index += 2
            continue
        if config.checks and message.get("role") == "tool":
            message = model_check_message(config, messages, index)
        drop_reasoning = not config.preserve_reasoning or message.get("role") != "assistant"
        if _LOCAL_FIELDS & message.keys() or (drop_reasoning and "reasoning_content" in message):
            message = {key: value for key, value in message.items()
                       if key not in _LOCAL_FIELDS
                       and (key != "reasoning_content" or not drop_reasoning)}
        selected.append(message)
        index += 1
    if config.deduplicate_reads:
        for number, wire, _ in packed_searches(selected, config.secrets, check_cancelled):
            selected[number] = {**selected[number], "content": wire}
    if notice is not None:
        # Project only here so no new user turn, tool pair, tail index or
        # persisted message is created by the changing per-request budget.
        selected.append({"role": "user", "content": notice})
    return selected


def request_payload(config, messages, tools, *, check_cancelled=None, fast_request=False):
    selected = provider_messages(config, messages, check_cancelled=check_cancelled)
    if config.wire_api != "chat_completions":
        from .native_protocols import payload
        return redact(payload(config, selected, tools, check_cancelled=check_cancelled,
                              fast_request=fast_request), config.secrets)
    if any("native_state" in message for message in selected):
        raise ValueError("native protocol history cannot be sent through Chat Completions")
    selected = [{**{key: value for key, value in message.items() if key not in (IMAGE_KEY, PDF_KEY)},
                 "content": wire_content(message, "chat_completions", config.secrets, check_cancelled or (lambda: None))}
                if IMAGE_KEY in message or PDF_KEY in message else message for message in selected]
    payload = {"model": config.model, "messages": redact(selected, config.secrets)}
    if tools:
        payload.update(tools=tools, tool_choice="auto")
    payload.update(config.generation_options(fast_request=fast_request))
    if config.stream:
        payload["stream"] = True
        if config.request_usage:
            payload["stream_options"] = {"include_usage": True}
    return payload


def request_body(config, messages, tools, *, max_bytes=None, check_cancelled=None, fast_request=False):
    try:
        payload = request_payload(config, messages, tools, check_cancelled=check_cancelled, fast_request=fast_request)
        if max_bytes is not None:
            encoded_size(payload, max_bytes=max_bytes, check_cancelled=check_cancelled)
        return json.dumps(payload, **JSON_OPTIONS).encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("request contains invalid Unicode; no request sent") from None


def request_size(config, messages, tools, *, check_cancelled=None, fast_request=False):
    try:
        payload = request_payload(config, messages, tools, check_cancelled=check_cancelled, fast_request=fast_request)
        return encoded_size(payload, check_cancelled=check_cancelled)
    except UnicodeEncodeError:
        raise ValueError("request contains invalid Unicode; no request sent") from None


def request_breakdown(config, messages, tools, *, check_cancelled=None):
    """Attribute the prepared wire request's bytes without returning its contents."""
    payload = request_payload(config, messages, tools, check_cancelled=check_cancelled)

    def size(value):
        return encoded_size(value, check_cancelled=check_cancelled)

    # Native encoding redacts keys as well as text. Account for those actual
    # wire keys even when a short configured secret matches protocol syntax.
    secret = config.secrets
    keys = {key: redact(key, secret) for key in ("role", "type", "tools", "system", "messages", "input", "content")}
    native = config.wire_api != "chat_completions"

    def field(row, key, default=None):
        return row.get(keys[key] if native else key, default)

    counts = dict.fromkeys(("system", "user", "assistant", "tool_results", "tool_schemas"), 0)
    definitions = field(payload, "tools")
    if definitions is not None:
        counts["tool_schemas"] = size(definitions)
    roles = {redact(role, secret): role for role in ("system", "user", "assistant", "tool")}
    if config.wire_api == "messages":
        counts["system"] = size(field(payload, "system", []))
        tool_result = redact("tool_result", secret)
        for message in field(payload, "messages", []):
            role = roles.get(field(message, "role"), "assistant")
            for block in field(message, "content", []):
                category = "tool_results" if field(block, "type") == tool_result else role
                counts[category] += size(block)
    else:
        response_output = redact("function_call_output", secret)
        for message in field(payload, "input" if config.wire_api == "responses" else "messages", []):
            role = roles.get(message.get(keys["role"]), "assistant")
            if role == "tool" or field(message, "type") == response_output:
                role = "tool_results"
            elif role not in {"user", "system"}:
                role = "assistant"
            counts[role] += size(message)
    counts["request_overhead"] = size(payload) - sum(counts.values())
    return counts


def _result(content):
    try:
        value = json.loads(content)
    except (ValueError, TypeError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _successful(result):
    return (result is not None and "error" not in result and result.get("approved") is not False
            and not any(result.get(flag) for flag in (
                "timed_out", "output_limited", "skipped", "cancelled", "interrupted", "outcome"))
            and result.get("returncode", 0) == 0)


def _check_target(config, function):
    name = function.get("name")
    if not config.checks or name not in {"run", "run_check"}:
        return None
    arguments = _result(function.get("arguments"))
    if arguments is None:
        return None
    index = None
    if name == "run_check":
        index = arguments.get("index")
        if set(arguments) != {"index"} or type(index) is not int or not 1 <= index <= len(config.checks):
            return None
        command = config.fixed_checks()[index - 1]
    else:
        command = check_command(arguments)
        if arguments.get("cwd") == "." or command not in config.fixed_checks():
            return None
    return command, index


def _fixed_result(command, index, content):
    """Only complete approved observations of a configured command and directory."""
    result = _result(content)
    if (result is None or "error" in result or result.get("approved") is not True
            or type(result.get("returncode")) is not int or result["returncode"] < 0
            or not isinstance(result.get("output"), str) or result.get("context_elided")
            or any(result.get(flag, False) is not False for flag in (
                "timed_out", "output_limited", "skipped", "cancelled", "interrupted", "outcome"))):
        return None
    if index is not None and (type(result.get("check")) is not int or result["check"] != index
                              or result.get("overall_acceptance") is not False or result.get("cwd", ".") != command[1]):
        return None
    return result


def _fixed_check(config, function, content):
    target = _check_target(config, function)
    if target and _fixed_result(*target, content) is not None:
        return target[0]
    return None


def failed_checks(config, messages):
    """Most recent result per command and cwd in the final check phase or model batch."""
    results, seen = {}, set()
    phase = None
    for index in range(len(messages) - 1, max(-1, len(messages) - 65), -1):
        message = messages[index]
        if application_origin(message):
            if phase:
                break
            continue
        if message["role"] == "tool":
            results[message["tool_call_id"]] = index
            continue
        if message["role"] != "assistant":
            break
        current = application_check(message)
        if phase and phase != current:
            break
        phase = current
        for call in reversed(message.get("tool_calls", [])):
            if not phase and call["function"]["name"] != "run_check":
                continue
            target = _check_target(config, call["function"])
            if not target or target[0] in seen:
                continue
            # A later success or incomplete attempt also supersedes an earlier failure.
            seen.add(target[0])
            position = results.get(call["id"])
            if position is not None:
                result = _fixed_result(*target, messages[position]["content"])
                if result and result["returncode"] != 0:
                    yield position, target[0], result
        if not phase:
            break


def latest_failed_check(config, messages):
    return next(failed_checks(config, messages), None)


def _read_digest(result, path):
    """Recognize a reliable historical version, not current edit authority."""
    if not _successful(result) or result.get("path") != path or not isinstance(result.get("content"), str):
        return None
    digest = result.get("sha256")
    if (result.get("context_elided") or not isinstance(digest, str) or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
            or any(result.get(flag, False) is not False for flag in (
                "timed_out", "output_limited", "skipped", "cancelled", "interrupted", "outcome"))
            or ("approved" in result and result["approved"] is not True)
            or ("returncode" in result and (type(result["returncode"]) is not int or result["returncode"] != 0))):
        return None
    return digest


def _valid_ranges(ranges, *, max_line=None):
    if not isinstance(ranges, list) or not 1 <= len(ranges) <= MAX_READ_RANGES:
        return False
    previous = count = 0
    for pair in ranges:
        if (not isinstance(pair, list) or len(pair) != 2 or any(type(line) is not int for line in pair)
                or not previous < pair[0] <= pair[1] or (max_line is not None and pair[1] > max_line)):
            return False
        start, previous = pair
        count += previous - start + 1
    return count <= MAX_RANGE_LINES


def _complete_read(result, arguments, *, mode=None):
    """A complete observed window, never a prefix or an unvalidated byte page."""
    if mode is None:
        arguments = read_window_arguments(arguments)
        if arguments is None:
            return False
    anchored = "symbol_line" in arguments or "symbol_line" in result
    if anchored and (mode or "ranges" in arguments or "offset" not in result
                     or type(arguments.get("offset", 1)) is not int or arguments.get("offset", 1) != 1):
        return False
    if (not _read_digest(result, arguments.get("path")) or not result["content"]
            or not valid_read_id(result.get("read_id"))
            or result.get("line_truncated", False) is not False):
        return False
    if mode == "read" and result.get("output_mode") != mode:
        return False
    if mode or "ranges" in arguments:
        ranges = result.get("ranges")
        if (result.get("range_complete") is not True or result.get("line_numbers") is not True
                or not _valid_ranges(ranges, max_line=None if mode else 1000000) or "offset" in result):
            return False
        if mode is not None:
            return True
        try:
            expected = normalize_read_ranges(arguments["ranges"])
        except ValueError:
            return False
        if result.get("eof_clipped") is True:
            total = result.get("total_lines")
            if arguments.get("clip_eof") is not True or type(total) is not int or not 0 < total < expected[-1][1]:
                return False
            expected = ranges_before_eof(expected, total)
        return "cursor" not in arguments and ranges == expected
    if "cursor" in arguments or "ranges" in result:
        return False
    if "offset" not in result:
        return ("symbol" not in arguments and "limit" not in arguments
                and arguments.get("offset", 1) == 1 and not arguments.get("line_numbers")
                and result.get("truncated") is False)
    # Older saved reads predate range_complete. Verify their exact requested
    # range from the original call and the returned physical-line metadata.
    offset, end, total = (result.get(name) for name in ("offset", "end_line", "total_lines"))
    if not (all(type(value) is int for value in (offset, end, total)) and 1 <= offset <= end <= total):
        return False
    if "symbol" in arguments or anchored:
        start, stop = result.get("symbol_start_line"), result.get("symbol_end_line")
        requested, limit = arguments.get("offset", 1), arguments.get("limit", 10000)
        if (type(requested) is not int or requested not in (1, offset)
                or type(limit) is not int or not end - offset + 1 <= limit <= 10000):
            return False
        if anchored:
            line = arguments.get("symbol_line")
            if (type(line) is not int or type(result.get("symbol_line")) is not int
                    or result["symbol_line"] != line or not offset <= line <= end):
                return False
        return (result.get("symbol_complete") is True and isinstance(result.get("symbol"), str) and bool(result["symbol"])
                and ("symbol" not in arguments or result["symbol"] == arguments["symbol"])
                and type(start) is int and type(stop) is int and (start, stop) == (offset, end))
    limit = arguments.get("limit", 2000)
    requested = arguments.get("offset", 1)
    if type(requested) is int and -MAX_TAIL_LINES <= requested < 0:
        requested = max(1, total + requested + 1)
    return (all(type(value) is int for value in (offset, end, total, limit))
            and type(requested) is int and offset == requested and offset >= 1 and total >= end >= offset
            and 1 <= limit <= 10000 and result.get("line_truncated") is False
            and result.get("range_complete", True) is True
            and end == min(total, offset + limit - 1))


def _read_spans(result):
    if "ranges" in result:
        return tuple(tuple(pair) for pair in result["ranges"])
    if "offset" in result:
        return ((result["offset"], result["end_line"]),)
    return (None,)  # Entire observed file.


def distinct_read_prefix(recent, page, limit, check_cancelled):
    """Only shorten a clipped prefix when one protected read covers the entire suffix."""
    version = page["path"], page["sha256"], page["read_id"]
    start, end = page["offset"], page["end_line"]
    requested = min(start + limit - 1, page["total_lines"])
    for observed, window in recent_read_results(recent, check_cancelled):
        if observed != version or window is None:
            continue
        earlier, arguments, mode = window
        if (mode or "offset" not in earlier or earlier.get("line_numbers") != page.get("line_numbers")
                or not _complete_read(earlier, arguments)
                or not start < earlier["offset"] <= end < requested <= earlier["end_line"]):
            continue
        cut = earlier["offset"]
        lines = list(io.StringIO(page["content"], newline=""))
        old = list(io.StringIO(earlier["content"], newline=""))
        if (len(lines) != end - start + 1 or len(old) != earlier["end_line"] - cut + 1
                or lines[cut - start:] != old[:end - cut + 1]):
            continue
        return {**page, "content": "".join(lines[:cut - start]), "end_line": cut - 1, "next_offset": cut,
                "previous_read_range": [cut, earlier["end_line"]]}


def visible_read_ranges(messages, check_cancelled, *, since_command=False):
    """Index complete, still visible line ranges by version, newest reads first."""
    ranges = {}
    for version, window in recent_read_results(messages, check_cancelled, since_command=since_command):
        if window is None:
            continue
        row, arguments, mode = window
        if row.get("context_retained") or not _complete_read(row, arguments, mode=mode):
            continue
        # Count physical lines like the reader, including an unterminated last line.
        count = sum(1 for _ in io.StringIO(row["content"], newline=""))
        spans = _read_spans(row)
        if spans == (None,):
            spans = ((1, count),)
        elif sum(end - start + 1 for start, end in spans) != count:
            continue
        ranges.setdefault(version, []).extend(spans)
    for version, spans in ranges.items():
        merged = []
        for start, end in sorted(spans):
            if merged and start <= merged[-1][1] + 1:
                merged[-1][1] = max(end, merged[-1][1])
            else:
                merged.append([start, end])
        yield version, merged[:MAX_READ_RANGES]


def _window_snapshot(result, retained):
    """Keep only selected whole windows and preserve scan-level status."""
    return {**result, "files": [retained[index] for index in sorted(retained)],
            "truncated": result.get("truncated", False) or len(retained) < len(result["files"])}


def _read_snapshot(original, window, previous, available, wire_size):
    """Build a bounded historical result, without live handles or cursors."""
    result = _result(original)
    snapshot = result if window is None else result["files"][window]
    if len(snapshot["content"]) > available or wire_size(snapshot["content"]) > available:
        return None
    fields = ["read_id"]
    if "next_cursor" in snapshot:
        fields.append("next_cursor")
    for field in fields:
        del snapshot[field]
    snapshot.update(context_retained=True,
        note="Historical read snapshot; may be stale. Obtain a current read_id before editing.")
    if window is not None:
        previous = {**previous, window: snapshot}
        snapshot = _window_snapshot(result, previous)
        fields = ["files"]
    if wire_size(snapshot) > available:
        return None  # Bound the complete object before allocating the inner JSON.
    content = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
    size = wire_size(content)
    return (content, size, fields, previous) if size <= available else None


def _covered(span, windows):
    if None in windows:
        return True
    if span is None:
        return False
    cursor = span[0]
    for start, end in sorted(windows):
        if start > cursor:
            break
        cursor = max(cursor, end + 1)
    return cursor > span[1]


def _overlaps(span, windows):
    return any(span is None or window is None or span[0] <= window[1] and window[0] <= span[1]
               for window in windows)


def _plain_file_read(arguments):
    return (set(arguments) <= {"path", "offset", "line_numbers", "image", "clip_eof"}
            and type(arguments.get("offset", 1)) is int and arguments.get("offset", 1) == 1
            and all(arguments.get(key, False) is False for key in ("line_numbers", "image", "clip_eof")))


def _continued_byte_pages(messages, calls, results, ambiguous, pending_byte_call, check_cancelled):
    """Find pages the model explicitly advanced past in the current turn."""
    last_user = next((index for index in range(len(messages) - 1, -1, -1) if user_request(messages[index])), -1)
    # Find actual continuation requests first. A large ordinary read in the
    # protected tail should never need decoding just to discover its type.
    reads, latest = [], {}
    for identity, (index, content) in results.items():
        if check_cancelled:
            check_cancelled()
        call_index, call = calls.get(identity, (-1, {}))
        function = call.get("function", {})
        if identity in ambiguous or not last_user < call_index < index or function.get("name") != "read_file":
            continue
        arguments = _result(function.get("arguments")) or {}
        path, cursor = arguments.get("path"), arguments.get("cursor")
        if not isinstance(path, str):
            continue
        if isinstance(cursor, str):
            if cursor not in ("start", "end"):
                latest[path] = call_index
        elif not _plain_file_read(arguments):
            continue
        reads.append((identity, index, call_index, content, path, cursor))

    pages, continued = {}, set()
    for identity, index, call_index, content, path, cursor in reads:
        if check_cancelled:
            check_cancelled()
        previous = pages.get((path, cursor))
        if previous is not None and previous[0] >= call_index:
            previous = None  # Calls in a single model response have not seen their siblings' results.
        if previous is None and index >= latest.get(path, -1):
            continue
        if identity == pending_byte_call:
            if previous is not None:
                continued.add(previous[0])  # Only used to size the possible successful next page.
            continue
        # Only the automatic byte fallback can link a plain read to a later
        # cursor. Confirm the actual fields and version after this cheap filter.
        if cursor is None and (not isinstance(content, str) or '"next_cursor"' not in content or '"byte_offset"' not in content):
            continue
        page = _result(content)
        if (not _successful(page) or page.get("path") != path or "read_id" in page
                or not isinstance(page.get("content"), str) or not page["content"]):
            continue
        start, end, total, digest, next_cursor = (page.get(key) for key in
            ("byte_offset", "end_byte_offset", "total_bytes", "sha256", "next_cursor"))
        if (any(type(position) is not int for position in (start, end, total)) or not 0 <= start < end <= total
                or not isinstance(digest, str) or len(digest) != 64):
            continue
        backward = page.get("direction") == "backward"
        if "direction" in page and not backward:
            continue
        if (cursor in (None, "start") and (backward or start != 0)
                or cursor == "end" and (not backward or end != total)):
            continue
        if previous is not None and (end if backward else start, total, digest, backward) == previous[1:]:
            continued.add(previous[0])
        if isinstance(next_cursor, str) and (start > 0 if backward else end < total):
            pages[path, next_cursor] = (index, start if backward else end, total, digest, backward)
    return continued


def _logged_preview(function, result):
    """Only resize an already sampled foreground preview, never a full failure."""
    arguments = _result(function.get("arguments")) or {}
    argv = arguments.get("argv")
    log = result.get("log")
    return (arguments.get("background", False) is False and isinstance(argv, list) and bool(argv)
            and all(isinstance(arg, str) for arg in argv)
            and result.get("approved") is True and type(result.get("returncode")) is int
            and isinstance(result.get("output"), str) and result.get("output_truncated") is True
            and type(result.get("output_omitted_bytes")) is int and result["output_omitted_bytes"] > 0
            and type(result.get("timed_out")) is bool and type(result.get("output_limited")) is bool
            and not any(key in result for key in ("error", "outcome", "interrupted", "cancelled", "skipped",
                                                  "context_elided", "output_context_truncated", "job_id"))
            and isinstance(log, dict) and isinstance(log.get("log_id"), str) and LOG_IDENTIFIER.fullmatch(log["log_id"])
            and (log.get("saved") is True or log.get("storage") == "memory"))


def _shortened_diagnostic(result, characters, preview):
    output = result["output"]
    head = characters // 3 if preview else max(0, (characters - CHECK_DIAGNOSTIC_TAIL) // 4)
    label = "command preview" if preview else "fixed check output"
    sampled = output[:head] + f"\n[... {label} shortened for this request ...]\n" + output[-(characters - head):]
    return {**result, "output": sampled, "output_context_truncated": True}


def _diagnostic_sample(result, characters, preview):
    return json.dumps(_shortened_diagnostic(result, characters, preview), **JSON_OPTIONS)


def _mask_before_clipping(config, result):
    # A new slice boundary can otherwise split an absolute check argument
    # before the provider's path masking sees it.
    hidden = absolute_check_paths(chain.from_iterable(config.checks))
    text = mask_check_paths(result["output"], hidden, plain_text=True)
    return {**result, "output": text}


def check_source_preview(config, result, spare):
    """Make room for a hint and a small excerpt only in an already shortened result."""
    if not (result.get("output_context_truncated") or result.get("output_truncated")):
        return result
    result = _mask_before_clipping(config, result)
    maximum = config.max_output
    size = len(json.dumps(result, ensure_ascii=False).encode())
    reserve = 2048 if config.check_source_paths else 512
    allowance = min(maximum, size + spare) - min(reserve, maximum // 2)
    text = result["output"]
    if size <= allowance or len(text) <= CHECK_DIAGNOSTIC_TAIL:
        return result
    # Keep the final diagnostic even if the hint itself proves too large.
    low, high = CHECK_DIAGNOSTIC_TAIL, len(text) - 1
    best = _shortened_diagnostic(result, low, False)
    while low <= high:
        middle = (low + high) // 2
        candidate = _shortened_diagnostic(result, middle, False)
        if len(json.dumps(candidate, ensure_ascii=False).encode()) <= allowance:
            best, low = candidate, middle + 1
        else:
            high = middle - 1
    return best if len(best["output"]) < len(text) else result


class _Diagnostic(NamedTuple):
    index: int
    identity: str
    result: dict
    original_bytes: int
    floor: str
    floor_bytes: int
    floor_chars: int
    preview: bool


def _fit_diagnostics(config, messages, tools, size, ambiguous, wire_size, check_cancelled, *, compact):
    """Fit command previews and opted-in fixed checks without rewriting their history."""
    last_user = next((index for index in range(len(messages) - 1, -1, -1) if user_request(messages[index])), -1)
    candidates = []
    calls = {}
    for index in range(last_user + 1, len(messages)):
        if check_cancelled:
            check_cancelled()
        message = messages[index]
        if message.get("role") == "assistant":
            phase = application_check(message)
            for call in message.get("tool_calls", []):
                function = call["function"]
                if phase is None and function.get("name") == "run" and config.tool_enabled("read_log"):
                    calls[call["id"]] = (function, True)
                elif compact and (phase in {"baseline", "edit-check", "acceptance"} or function.get("name") == "run_check"):
                    calls[call["id"]] = (function, False)
            continue
        identity = message.get("tool_call_id")
        if message.get("role") != "tool" or identity in ambiguous or identity not in calls:
            continue
        content = message.get("content")
        function, preview = calls[identity]
        result = _result(content)
        if result is None:
            continue
        if preview:
            if not _logged_preview(function, result):
                continue
        elif _fixed_check(config, function, content) is None:
            continue
        result = redact(result, config.secrets)
        if not preview:
            result = _mask_before_clipping(config, result)
        output = result["output"]
        if len(output) <= CHECK_DIAGNOSTIC_TAIL:
            continue
        final_line = output.rstrip("\r\n")
        line_start = max(final_line.rfind("\r"), final_line.rfind("\n")) + 1
        floor_chars = CHECK_DIAGNOSTIC_TAIL if preview else min(CHECK_DIAGNOSTIC_TAIL, len(output) - line_start)
        floor = _diagnostic_sample(result, floor_chars, preview)
        original_bytes, floor_bytes = wire_size(content), wire_size(floor)
        if floor_bytes < original_bytes:
            candidates.append(_Diagnostic(index, identity, result, original_bytes, floor, floor_bytes, floor_chars, preview))
    available = config.max_context_bytes - size + sum(row.original_bytes - row.floor_bytes for row in candidates)
    if not candidates or available < 0:
        return messages, size, []
    # Leave room for a repair proposal or a read_log query and its next page.
    reserve = LOG_READ_RESERVE if any(row.preview for row in candidates) else CHECK_REPAIR_RESERVE
    available -= min(reserve, available // 2)
    selected, changes = messages[:], []
    for number, row in enumerate(candidates):
        allowance = row.floor_bytes + available // (len(candidates) - number)
        if row.original_bytes <= allowance:
            available -= row.original_bytes - row.floor_bytes
            continue
        low, high = row.floor_chars + 1, len(row.result["output"]) - 1
        content, measured = row.floor, row.floor_bytes
        while low <= high:
            middle = (low + high) // 2
            candidate = _diagnostic_sample(row.result, middle, row.preview)
            candidate_bytes = wire_size(candidate)
            if candidate_bytes <= allowance:
                content, measured, low = candidate, candidate_bytes, middle + 1
            else:
                high = middle - 1
        available -= measured - row.floor_bytes
        selected[row.index] = {**messages[row.index], "content": content}
        operation = "fit_command_preview" if row.preview else "fit_fixed_check_output"
        changes.append({"message": row.index, "tool_call_id": row.identity, "fields": ["output"],
                        "operation": operation, "before_bytes": row.original_bytes, "after_bytes": measured})
    measured_size = request_size(config, selected, tools, check_cancelled=check_cancelled)
    if measured_size > config.max_context_bytes:
        return messages, size, []
    return selected, measured_size, changes


def _native_segment_size(config, segment, following, check_cancelled):
    # Count just the native wire items, without the duplicate canonical intent.
    # Both alternatives start with an assistant. The last role can differ, so
    # include the right boundary when Messages will merge adjacent blocks.
    tail = []
    if config.wire_api == "messages" and following:
        assistant = following["role"] == "assistant" and not (
            "sprig_check" in following and config.check_history_format == "observations")
        tail = [{"role": "assistant" if assistant else "user", "content": "."}]
    return (request_size(config, segment + tail, [], check_cancelled=check_cancelled)
            - request_size(config, tail, [], check_cancelled=check_cancelled))


def _reserve_read_batches(messages, calls, candidates, visible, versions, coverage, spare, keep_bytes,
                          wire_size, segment_size):
    """Estimate which closed batches can stay intact for the normal snapshot selection."""
    reserved = set()
    covered = {path: list(spans) for path, spans in coverage.items()}
    for index, identity, original, path, digest, spans, _, window in sorted(
            candidates, key=lambda item: (not item[6], -item[0])):
        if (identity in visible or versions.get(path) != digest
                or all(_covered(span, covered[path]) for span in spans)):
            continue
        start = calls[identity][0]
        if start in reserved:
            continue
        snapshot = _read_snapshot(original, window, {}, min(spare, keep_bytes), wire_size)
        if snapshot is None:
            continue
        # Charge the complete batch, including siblings. The final projection
        # measures both the actual protocol and the escaped snapshot again.
        body = snapshot[1]
        end = start + 1 + len(messages[start]["tool_calls"])
        cost = body + segment_size(messages[start:end], None) - wire_size(messages[index]["content"])
        if cost <= spare:
            reserved.add(start)
            spare -= cost
            keep_bytes -= body
            covered[path].extend(spans)
    return reserved


def _share_read_notice(messages, elisions, wire_size, check_cancelled):
    """Retain all calls and coverage flags, including in reasoning histories."""
    seen = False
    for message in messages:
        if check_cancelled:
            check_cancelled()
        if message["role"] != "tool":
            continue
        change = elisions.get(message["tool_call_id"])
        if not change:
            continue
        if not seen:
            seen = True
            continue
        result = _result(message["content"])
        del result["note"]
        message["content"] = json.dumps(result, **JSON_OPTIONS)
        change["after_bytes"] = wire_size(message["content"])


def refill_focused_reads(config, original, messages, report, schemas, check_cancelled):
    """Spend space released by the final tool selection on whole historical reads."""
    if (not report["compaction_triggered"] or not report["within_budget"] or report["folded_inspections"]
            or report["budget_bytes"] != config.max_context_bytes
            or report["after_bytes"] + 256 > report["budget_bytes"]
            or report["retained_read_bytes"] >= report["keep_read_bytes"]):
        return messages, report
    # Only application-elided, unambiguous file results qualify. Reuse the
    # normal version, overlap, redaction and retention policy with the final
    # prompt and tools. Never treat the saved read_id as a new edit grant.
    omitted = {row["tool_call_id"] for row in report["changes"]
               if "sha256" in row["fields"] and "content" in row["fields"] and not row.get("retained_read")}
    if not omitted:
        return messages, report
    source = [messages[0], *original[1:]]
    repeated = next((row for row in report["changes"] if row.get("operation") == "fold_repeated_read"), None)
    if repeated:
        # The last page already shares a suffix with another protected read.
        # Keep that exact projection and its provenance, including any gap.
        if len(source) != len(messages) or source[-1].get("tool_call_id") != repeated["tool_call_id"]:
            return messages, report
        source[-1] = messages[-1]
    candidate, updated = prepare_context(
        config, source, schemas, compact=True, force=True,
        compact_recent_edits=report["compact_recent_edits"], check_cancelled=check_cancelled)
    gained = omitted.intersection(row["tool_call_id"] for row in updated["retained_reads"])
    if not gained or not updated["within_budget"] or len(candidate) != len(messages):
        return messages, report
    # A repack may select different snapshots or change an existing
    # diagnostic. Only accept additions. Keep every other result, notice,
    # user message and signed assistant block unchanged.
    for before, after in zip(messages, candidate):
        check_cancelled()
        if before == after:
            continue
        identity = before.get("tool_call_id")
        if (before["role"] != "tool" or identity not in omitted
                or {**before, "content": after.get("content")} != after):
            return messages, report
        old, new = _result(before["content"]), _result(after["content"])
        if not old or not new or old.get("context_elided") is not True:
            return messages, report
        if identity in gained:
            if new.get("context_retained") is not True or "read_id" in new:
                return messages, report
        elif new != {**old, "note": _OMITTED_READ}:
            return messages, report
    if repeated:
        updated["before_bytes"] += repeated["before_bytes"] - repeated["after_bytes"]
        updated["changes"].append(repeated)
    updated["refilled_reads"] = len(gained)
    return candidate, updated


def prepare_context(config, messages, tools, compact=False, *, force=False, check_cancelled=None,
                    pending_byte_call=None, compact_recent_edits=None, reserve_for_reads=None, sizing_page=False):
    """Keep the saved transcript intact; never discard user instructions or refusals."""
    if compact_recent_edits is None:
        compact_recent_edits = config.compact_recent_edits
    selected = omit_invalid_arguments(redact(messages, config.secrets), check_cancelled)
    before = size = request_size(config, selected, tools, check_cancelled=check_cancelled)
    changes, retained_reads, folded = [], [], []
    retained_bytes = 0
    def wire_size(value):
        return encoded_size(redact(value, config.secrets), check_cancelled=check_cancelled)
    threshold = config.max_context_bytes * config.context_trigger_ratio
    triggered = compact and (force or sizing_page or before >= threshold)
    if config.deduplicate_reads and not force and not sizing_page and not pending_byte_call:
        shared, details = share_read_lines(selected, config, _complete_read, wire_size, check_cancelled)
        if details:
            reduced = request_size(config, shared, tools, check_cancelled=check_cancelled)
            # Never run another shortening pass over a reference or its target.
            if (reduced < size and reduced <= config.max_context_bytes
                    and (not compact or reduced < threshold)):
                selected, size, changes = shared, reduced, details
                triggered = False
    def replace_string(container, field, value, index, identity, fields, *, min_savings=128):
        old_bytes, new_bytes = wire_size(container[field]), wire_size(value)
        if old_bytes - new_bytes < min_savings:
            return 0
        container[field] = value
        changes.append({"message": index, "tool_call_id": identity, "fields": fields,
                        "before_bytes": old_bytes, "after_bytes": new_bytes})
        return old_bytes - new_bytes
    # A derived comparison is expendable before any original output, even
    # when the user has disabled history compaction.
    if size > config.max_context_bytes and config.checks:
        fixed_calls = {}
        for index, message in enumerate(selected):
            if check_cancelled:
                check_cancelled()
            if message.get("role") == "assistant":
                for call in message.get("tool_calls", []):
                    if call["function"]["name"] == "run_check" or application_check(message):
                        fixed_calls[call["id"]] = call["function"]
            if message.get("role") != "tool" or '"failure_delta"' not in message.get("content", ""):
                continue
            intent = fixed_calls.get(message["tool_call_id"])
            if not intent or _fixed_check(config, intent, message["content"]) is None:
                continue
            result = _result(message["content"])
            if "failure_delta" not in result:
                continue
            del result["failure_delta"]
            size -= replace_string(message, "content", json.dumps(result, **JSON_OPTIONS), index,
                                   message["tool_call_id"], ["failure_delta"], min_savings=1)
            if size <= config.max_context_bytes:
                break
        if changes:
            size = request_size(config, selected, tools, check_cancelled=check_cancelled)
    # The small error placeholder used to size an incoming page can fall below
    # the trigger even when the page itself would cross the hard limit. Measure
    # what fits after compaction, without spending space on optional snapshots.
    # The actual request still uses the configured trigger and restores what fits.
    if triggered or size > config.max_context_bytes:
        calls, results, ambiguous = {}, {}, set()
        # Correlate each historical intent with one completed result. Duplicate
        # IDs and a result in the protected tail must never permit elision.
        for index, message in enumerate(selected):
            if message.get("role") == "assistant":
                for call in message.get("tool_calls", []):
                    identity = call.get("id")
                    if identity in calls:
                        ambiguous.add(identity)
                    calls[identity] = (index, call)
            elif message.get("role") == "tool":
                identity = message.get("tool_call_id")
                if identity in results:
                    ambiguous.add(identity)
                results[identity] = (index, message.get("content"))
    if triggered:
        cutoff = max(0, len(selected) - config.context_keep_recent_messages)
        # Record explicit single-file reads before looking at result bodies.
        # Cross-file scopes need bounded result metadata to identify paths.
        latest_reads, read_calls, window_calls = {}, {}, {}
        keep_reads = config.context_keep_read_bytes and not sizing_page
        if keep_reads:
            for identity, (index, call) in calls.items():
                function = call.get("function", {})
                name = function.get("name")
                if name in {"read_file", "grep", "search", "project_map"}:
                    arguments = _result(function.get("arguments"))
                    if arguments is None:
                        continue
                    window_mode = source_window_mode(name, arguments)
                    if window_mode is not None:
                        window_calls[identity] = (index, arguments, window_mode)
                    mode = arguments.get("output_mode") if name in {"grep", "search"} else None
                    if isinstance(arguments.get("path"), str) and (name == "read_file" or mode == "read"):
                        read_calls[identity] = (index, arguments, mode if name != "read_file" else None)
                        path = arguments["path"]
                        order = (index, results.get(identity, (len(selected), None))[0])
                        if path not in latest_reads or order > latest_reads[path][0]:
                            latest_reads[path] = (order, identity)
        read_candidates = deque(maxlen=32)
        plan_results = {index for identity, (index, content) in results.items()
                        if identity not in ambiguous and calls.get(identity, (0, {}))[1].get("function", {}).get("name") == "update_plan"
                        and plan_result(_result(content)) is not None}
        latest_plan = max(plan_results, default=-1)
        check_results, latest_checks = {}, {}
        for identity, (index, content) in results.items():
            if identity in ambiguous or identity not in calls or calls[identity][0] >= index:
                continue
            check = _fixed_check(config, calls[identity][1].get("function", {}), content)
            if check is not None:
                check_results[index] = check
                latest_checks[check] = (index, identity)
        superseded_checks = {index: latest_checks[check][1] for index, check in check_results.items()
                             if index != latest_checks[check][0]}
        edit_receipts = []
        for identity, (index, call) in calls.items():
            result_index, content = results.get(identity, (len(selected), None))
            function = call.get("function", {})
            if identity in ambiguous or not index < result_index < cutoff or "native_state" in selected[index]:
                continue
            result = _result(content)
            if result_index in superseded_checks:
                marker = json.dumps({"context_elided": True,
                    "note": "Past fixed-check arguments omitted; not runnable."}, separators=(",", ":"))
                replace_string(function, "arguments", marker, index, identity, ["arguments"])
                continue
            if function.get("name") == "update_plan" and result_index in plan_results and result_index != latest_plan:
                arguments = _result(function.get("arguments"))
                try:
                    if arguments is None or validate_plan(**arguments) != result:
                        continue
                except (TypeError, ValueError):
                    continue
                marker = json.dumps({"context_elided": True, "note": "Older completed plan update omitted from this request. This is not runnable tool input. The latest successful plan result is retained; saved history is unchanged."})
                replace_string(function, "arguments", marker, index, identity, ["arguments"])
                continue
            name = function.get("name")
            if name not in {"edit_file", "edit_lines", "patch_files"}:
                continue
            if name == "edit_lines" and result and "deferred_to_call" in result:
                path = combined_edit_path(selected, index, result_index - index, ambiguous, check_cancelled,
                                          cutoff=cutoff)
                if not path:
                    continue
            elif (not _successful(result) or result.get("partial") or result.get("approved") is not True
                  or result.get("changed") is not True):
                continue
            elif name == "patch_files":
                arguments = _result(function.get("arguments"))
                if arguments is None or set(arguments) != {"files"}:
                    continue
                try:
                    files = patch_set(arguments["files"])
                except ValueError:
                    continue
                if any("edits" in entry and not edit_path(entry, by_line=True, check_cancelled=check_cancelled)
                       for entry in files):
                    continue
                total = len(files)
                changed, unchanged = result.get("changed_files"), result.get("unchanged_files")
                if (result.get("requested_files") == total and type(changed) is int and type(unchanged) is int
                        and 0 < changed <= total and 0 <= unchanged and changed + unchanged == total):
                    marker = json.dumps({"context_elided": True, "completed_files": total,
                        "note": "Approved patch set completed. Original patch text is in saved history. Reread sources to edit."})
                    replace_string(function, "arguments", marker, index, identity, ["arguments"])
                continue
            else:
                path = edit_path(_result(function.get("arguments")), by_line=name == "edit_lines",
                                 check_cancelled=check_cancelled)
                if path is None or result.get("path") != path:
                    continue
            marker = json.dumps({"path": path, "context_elided": True,
                "note": "Approved edit completed. See saved history for omitted text. Read source if needed."}, ensure_ascii=False)
            saved = replace_string(function, "arguments", marker, index, identity, ["arguments"])
            if saved and name == "edit_file" and "sha256" in result:
                edit_receipts.append((result_index, identity))
        continued_pages = _continued_byte_pages(selected, calls, results, ambiguous, pending_byte_call, check_cancelled)
        read_notices = {}
        for index, message in enumerate(selected):
            if index >= cutoff and index not in continued_pages:
                continue
            if message.get("role") != "tool":
                continue
            if message.get("tool_call_id") in ambiguous:
                continue
            result = _result(message.get("content"))
            if index in superseded_checks:
                reduced = {key: value for key, value in result.items() if key != "output"}
                reduced.update(context_elided=True, check_ref=superseded_checks[index],
                               note="Past check output omitted; newer approved result retained.")
                content = json.dumps(reduced, ensure_ascii=False, separators=(",", ":"))
                replace_string(message, "content", content, index, message["tool_call_id"], ["output"])
                continue
            if not _successful(result):
                continue
            if index in continued_pages:
                reduced = {key: value for key, value in result.items() if key != "content"}
                reduced.update(context_elided=True, note="Earlier byte page omitted after explicit continuation; "
                               "reread with its original cursor if needed. Full page retained in conversation history.")
                content = json.dumps(reduced, ensure_ascii=False, separators=(",", ":"))
                replace_string(message, "content", content, index, message["tool_call_id"], ["content"])
                continue
            fields = [name for name in ("content", "output", "files", "entries", "matches", "match_reads", "match_symbols",
                                        "match_locations", "read_guidance", "search_guidance", "other_call_lines") if name in result]
            note = "Older successful output elided; reread files if needed. Full result remains in saved history."
            identity = message["tool_call_id"]
            read = calls.get(identity, (len(selected), {}))
            read_name = read[1].get("function", {}).get("name")
            if read_name == "read_log" and "text" in result:
                fields.append("text")
                note = "Older historical command log excerpt omitted; use read_log to page the retained log again. This is not current evidence or approval."
            if read_name == "read_history" and result.get("historical") is True and "text" in result:
                fields.append("text")
                note = "Older history page text omitted. Use read_history with its original message and offset to recover it."
            if read_name == "read_history" and result.get("historical") is True and "matches" in result:
                if not result["matches"]:
                    continue
                note = "Older history matches omitted. Repeat the same read_history query to retrieve them."
            read_function = read[1].get("function", {})
            read_arguments = _result(read_function.get("arguments"))
            search_read = (read_name in {"grep", "search"} and read_arguments is not None
                           and read_arguments.get("output_mode") == result.get("output_mode") == "read")
            if ("content" in fields and identity not in ambiguous and read[0] < index
                    and (read_name == "read_file" or search_read)
                    and read_arguments is not None and isinstance(result.get("path"), str)
                    and read_arguments.get("path") == result["path"]):
                # A discarded read body is not current edit evidence. Keep its
                # coverage flags; obtain provenance/pagination again by rereading.
                fields.extend(name for name in ("sha256", "read_id", "line_numbers", "offset", "end_line", "total_lines",
                                                "next_offset", "path", "symbol", "symbol_line", "symbol_start_line",
                                                "symbol_end_line") if name in result)
                if search_read and "next_cursor" in result:
                    fields.append("next_cursor")
                note = _OMITTED_READ
                if keep_reads and _complete_read(result, read_arguments, mode="read" if search_read else None):
                    read_candidates.append((index, identity, message["content"], result["path"],
                                            result["sha256"], _read_spans(result), "symbol" in result, None))
            if ("files" in fields and identity in window_calls and read[0] < index
                    and len(message["content"]) <= MAX_WINDOW_RESULT_CHARS):
                _, arguments, mode = window_calls[identity]
                for number, row in enumerate(source_window_rows(arguments, result, mode)):
                    if _complete_read(row, {"path": row["path"]}, mode="windows"):
                        read_candidates.append((index, identity, message["content"], row["path"], row["sha256"],
                                                _read_spans(row), row.get("symbol_complete") is True, number))
            if index in plan_results and index != latest_plan:
                fields.extend(("plan", "explanation"))
            if not fields:
                continue
            reduced = {key: value for key, value in result.items() if key not in fields}
            reduced.update(context_elided=True, note=note)
            content = json.dumps(reduced, ensure_ascii=False, separators=(",", ":"))
            if replace_string(message, "content", content, index, message["tool_call_id"], fields) and note == _OMITTED_READ:
                read_notices[identity] = changes[-1]
        # Count the actual serialized request, including redaction of new markers.
        if changes:
            size = request_size(config, selected, tools, check_cancelled=check_cancelled)
        candidate_paths = dict.fromkeys(candidate[3] for candidate in read_candidates)
        windows = {}
        for identity, (call_index, arguments, mode) in window_calls.items() if candidate_paths else ():
            if check_cancelled:
                check_cancelled()
            result_index, content = results.get(identity, (-1, None))
            if result_index <= call_index or not isinstance(content, str) or len(content) > MAX_WINDOW_RESULT_CHARS:
                continue
            result = _result(content)
            if result is None:
                continue
            for row in source_window_rows(arguments, result, mode):
                path = row["path"]
                if path not in candidate_paths:
                    continue
                order = (call_index, result_index)
                complete = (identity not in ambiguous and _successful(result)
                            and _complete_read(row, {"path": path}, mode="windows"))
                observed = (row["sha256"], _read_spans(row)) if complete else None
                windows.setdefault(path, {})[order] = observed
                if path not in latest_reads or order > latest_reads[path][0]:
                    latest_reads[path] = (order, identity)
        versions, coverage = {}, {}
        for path in candidate_paths:
            if check_cancelled:
                check_cancelled()
            order, identity = latest_reads[path]
            if identity in window_calls:
                latest = windows[path][order]
                if latest is not None:
                    versions[path], coverage[path] = latest[0], []
                continue
            call_index, arguments, mode = read_calls[identity]
            result_index, content = results.get(identity, (-1, None))
            # Bound metadata decoding as well as later JSON allocation. Unknown
            # or unreliable latest versions cannot resurrect older file text.
            if (identity in ambiguous or result_index <= call_index or not isinstance(content, str)
                    or len(content) > MAX_READ_METADATA_CHARS):
                continue
            latest = _result(content)
            digest = _read_digest(latest, path)
            if digest is None or not _complete_read(latest, arguments, mode=mode):
                continue
            versions[path], coverage[path] = digest, []
            if result_index >= cutoff:
                coverage[path].extend(_read_spans(latest))
        for identity, (call_index, arguments, mode) in read_calls.items():
            path = arguments["path"]
            result_index, content = results.get(identity, (-1, None))
            if (path not in versions or identity == latest_reads[path][1] or identity in ambiguous
                    or result_index < cutoff or result_index <= call_index
                    or not isinstance(content, str) or len(content) > MAX_READ_METADATA_CHARS):
                continue
            recent = _result(content)
            if _read_digest(recent, path) == versions[path] and _complete_read(recent, arguments, mode=mode):
                coverage[path].extend(_read_spans(recent))
        for path, rows in windows.items():
            for (_, result_index), observed in rows.items():
                if observed is not None and result_index >= cutoff and observed[0] == versions.get(path):
                    coverage[path].extend(observed[1])
        read_candidates = list(read_candidates)
        retained_windows, retained_results = {}, {}
        body_changes = {change["message"]: change for change in changes if change["fields"] != ["arguments"]}
        if size > config.max_context_bytes and edit_receipts:
            # Old receipt digests are optional on the wire. Retain the result
            # and live handle, and leave the full receipt in saved history.
            for index, identity in sorted(edit_receipts):
                if check_cancelled:
                    check_cancelled()
                message = selected[index]
                receipt = _result(message["content"])
                del receipt["sha256"]
                content = json.dumps(receipt, ensure_ascii=False, separators=(",", ":"))
                size -= replace_string(message, "content", content, index, identity, ["sha256"], min_savings=1)
                if size <= config.max_context_bytes:
                    break
            size = request_size(config, selected, tools, check_cancelled=check_cancelled)
        continued_ids = {selected[index]["tool_call_id"] for index in continued_pages}
        # Elided messages still have their original indices. Unfolded tool
        # results are shared with the projection so restoration preserves the
        # call/result pairs as well as the original indices in the report.
        indexed = selected
        visible = fallback = None
        reserve = reserve_for_reads(indexed) if reserve_for_reads and read_candidates else 0
        if size > config.max_context_bytes and not config.preserve_reasoning:
            def segment_size(segment, following):
                if config.wire_api == "chat_completions":
                    return wire_size(segment) - 2
                return _native_segment_size(config, segment, following, check_cancelled)

            def project(protected=()):
                result, groups = fold_inspections(
                    indexed, changes, cutoff, ambiguous, config.max_context_bytes, wire_size, check_cancelled,
                    secrets=config.secrets, protocol=config.wire_api, protected=protected,
                    segment_size=segment_size)
                return result, groups, request_size(config, result, tools, check_cancelled=check_cancelled)

            selected, folded, size = project()
            if folded and read_candidates:
                visible = {m["tool_call_id"] for m in selected if m["role"] == "tool"}
                if size < config.max_context_bytes:
                    protected = _reserve_read_batches(
                        indexed, calls, read_candidates, visible, versions, coverage,
                        config.max_context_bytes - size - reserve, config.context_keep_read_bytes, wire_size, segment_size)
                    if protected:
                        # At most one extra fold. A split ledger can cost more
                        # than estimated, so always keep the fitting fallback.
                        trial, groups, measured = project(protected)
                        if measured <= config.max_context_bytes:
                            fallback = selected, folded, size
                            selected, folded, size = trial, groups, measured
                            visible = {m["tool_call_id"] for m in selected if m["role"] == "tool"}
        if (size > config.max_context_bytes or (reserve and fallback is None)) and len(read_notices) > 1:
            # Only deduplicate explanations generated by this projection.
            # A trial shares results with its measured fallback, so leave
            # those messages intact until we know which projection to use.
            _share_read_notice(selected, read_notices, wire_size, check_cancelled)
            size = request_size(config, selected, tools, check_cancelled=check_cancelled)
        # Restore a few complete snapshots only when both independent byte caps
        # permit it. Keep their original transcript position, redact before
        # sizing, and remove read_id: historical text is not a fresh observation.
        while read_candidates:
            # Complete named declarations are self-contained observations. Then
            # prefer disjoint windows by recency, recomputing after each pick.
            pick = min(range(len(read_candidates)), key=lambda n: (
                not read_candidates[n][6],
                any(_overlaps(span, coverage.get(read_candidates[n][3], [])) for span in read_candidates[n][5]),
                -read_candidates[n][0]))
            index, identity, original, path, digest, spans, _named, window = read_candidates.pop(pick)
            if check_cancelled:
                check_cancelled()
            if versions.get(path) != digest or all(_covered(span, coverage[path]) for span in spans):
                continue
            if visible is not None and identity not in visible:
                continue
            message = indexed[index]
            if message["content"] == original:
                coverage[path].extend(spans)
                continue  # Too small to elide; already retained by existing policy.
            already = retained_results.get(index)
            used = already["bytes"] if already else 0
            old_bytes = wire_size(message["content"])
            available = min(config.context_keep_read_bytes - retained_bytes + used,
                            config.max_context_bytes - size - reserve + old_bytes)
            snapshot = _read_snapshot(original, window, retained_windows.get(index, {}), available, wire_size)
            if snapshot is None:
                continue
            content, new_bytes, fields, entries = snapshot
            message["content"] = content
            size += new_bytes - old_bytes
            retained_bytes += new_bytes - used
            coverage[path].extend(spans)
            if already is None:
                already = {"message": index, "tool_call_id": identity}
                retained_reads.append(already)
                retained_results[index] = already
            already["bytes"] = new_bytes
            if window is not None:
                retained_windows[index] = entries
                already["windows"] = len(entries)
            body_changes[index].update(fields=fields, after_bytes=new_bytes, retained_read=True)
        if retained_reads:
            size = request_size(config, selected, tools, check_cancelled=check_cancelled)
        elif fallback is not None:
            selected, folded, size = fallback
        changes.extend({"message": group["first_message"], "fields": ["tool_call_batches"],
                        "operation": "fold_inspections", "before_bytes": group["before_bytes"],
                        "after_bytes": group["after_bytes"]} for group in folded)
        if continued_ids and not config.preserve_reasoning:
            candidate, byte_folds = fold_byte_pages(selected, continued_ids, wire_size, check_cancelled,
                                                    secrets=config.secrets)
            if byte_folds:
                reduced_size = request_size(config, candidate, tools, check_cancelled=check_cancelled)
                if reduced_size < size:
                    selected, size = candidate, reduced_size
                    changes.extend({"message": group["first_message"], "fields": ["tool_call_batches"],
                                    "operation": "fold_byte_pages", "before_bytes": group["before_bytes"],
                                    "after_bytes": group["after_bytes"]} for group in byte_folds)
    if size > config.max_context_bytes:
        # Prefer a complete check diagnostic to already applied edit text.
        # Commit the overflow projection only if it actually fits.
        candidate, reduced, extra = selected, size, []
        if triggered and compact_recent_edits is True:
            candidate, extra = fit_edit_bodies(config, selected, calls, ambiguous, size - config.max_context_bytes,
                                               wire_size, check_cancelled)
            if extra:
                reduced = request_size(config, candidate, tools, check_cancelled=check_cancelled)
        if reduced > config.max_context_bytes:
            candidate, reduced, clipped = _fit_diagnostics(
                config, candidate, tools, reduced, ambiguous, wire_size, check_cancelled, compact=triggered)
            extra.extend(clipped)
        if reduced <= config.max_context_bytes:
            selected, size = candidate, reduced
            changes.extend(extra)
    return selected, {"before_bytes": before, "after_bytes": size, "budget_bytes": config.max_context_bytes,
                      "within_budget": size <= config.max_context_bytes, "changes": changes,
                      "compaction_triggered": triggered, "trigger_ratio": config.context_trigger_ratio,
                      "keep_recent_messages": config.context_keep_recent_messages,
                      "compact_recent_edits": compact_recent_edits,
                      "keep_read_bytes": config.context_keep_read_bytes, "retained_read_bytes": retained_bytes,
                      "retained_reads": retained_reads, "folded_inspections": folded}
