"""Request-only folding of completed inspection protocol, never action authority."""
import json

from .config import redact
from .json_budget import JSON_OPTIONS, JsonBudgetExceeded, encoded_size

BODY_FIELDS = {"read_file": "content", "search": ("matches", "files", "content"), "grep": ("matches", "files", "content"),
               "list_files": "entries", "glob": "files", "project_map": "files"}
MAX_ARGUMENT_CHARS = 16384
MAX_RESULT_CHARS = 32768
MAX_GROUP_CALLS = 64
MAX_LEDGER_BYTES = 65536
NOTE = "Historical inspections, not current reads or approval. Full transcript saved."


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate historical JSON key")
        value[key] = item
    return value


def historical_object(value, maximum):
    if not isinstance(value, str) or len(value) > maximum:
        return None
    try:
        result = json.loads(value, object_pairs_hook=_unique_object)
    except (ValueError, TypeError, RecursionError):
        return None
    return result if isinstance(result, dict) else None


def fold_byte_pages(messages, continued_ids, wire_size, check_cancelled=None, *, secrets=()):
    """Combine adjacent, textless read-only calls already advanced past."""
    def page_at(index):
        if index + 1 >= len(messages):
            return None
        assistant, result = messages[index:index + 2]
        calls = assistant.get("tool_calls", [])
        if (assistant.get("role") != "assistant" or assistant.get("content") not in (None, "")
                or set(assistant) - {"role", "content", "tool_calls", "native_state"} or len(calls) != 1
                or result.get("role") != "tool" or result.get("tool_call_id") != calls[0].get("id")
                or result["tool_call_id"] not in continued_ids):
            return None
        if "native_state" in assistant:
            items = assistant["native_state"].get("output", [])
            if len(items) != 1 or items[0].get("type") not in {"tool_use", "function_call"}:
                return None
        return historical_object(result.get("content"), MAX_RESULT_CHARS)

    output, folded = [], []
    index = 0
    while index < len(messages):
        if check_cancelled:
            check_cancelled()
        first = page_at(index)
        if first is None:
            output.append(messages[index])
            index += 1
            continue
        end, last = index + 2, first
        backward = first.get("direction") == "backward"
        near, far = ("end_byte_offset", "byte_offset") if backward else ("byte_offset", "end_byte_offset")
        while (following := page_at(end)) is not None and (
                following["path"], following["sha256"], following.get("direction"), following[near]) == (
                first["path"], first["sha256"], first.get("direction"), last[far]):
            if check_cancelled:
                check_cancelled()
            end, last = end + 2, following
        count = (end - index) // 2
        receipt = redact({"context_folded": True, "path": first["path"], "byte_pages": count,
                          near: first[near], far: last[far],
                          "note": "Earlier byte pages omitted after explicit continuation. Full pages retained in conversation history."}, secrets)
        row = {"role": "assistant", "content": json.dumps(receipt, **JSON_OPTIONS)}
        before = sum(wire_size(message) for message in messages[index:end]) + end - index - 1
        after = wire_size(row)
        if before - after >= 128:
            output.append(row)
            folded.append({"first_message": index, "last_message": end - 1, "inspections": count,
                           "before_bytes": before, "after_bytes": after})
        else:
            output.extend(messages[index:end])
        index = end
    return output, folded


def _plain_calls(message, protocol):
    """A validated native response containing just the calls represented in the ledger."""
    if "native_state" not in message:
        return True
    state = message["native_state"]
    kind = {"messages": "tool_use", "responses": "function_call"}.get(protocol)
    return (kind is not None and isinstance(state, dict) and state.get("protocol") == protocol
            and message.get("content") is None
            and len(state["output"]) == len(message.get("tool_calls", ()))
            and all(item["type"] == kind for item in state["output"]))


def inspection_rows(messages, index, elisions, ambiguous=(), *, require_elision=False):
    """Extract all safe observations from one complete, in-bounds batch or none."""
    calls = messages[index]["tool_calls"]
    rows = []
    for number, call in enumerate(calls, index + 1):
        identity, function = call.get("id"), call.get("function", {})
        name = function.get("name")
        result_message = messages[number]
        if (not isinstance(identity, str) or not identity or call.get("type") != "function"
                or identity in ambiguous or name not in BODY_FIELDS or result_message.get("role") != "tool"
                or result_message.get("tool_call_id") != identity):
            return None
        arguments = historical_object(function.get("arguments"), MAX_ARGUMENT_CHARS)
        result = historical_object(result_message.get("content"), MAX_RESULT_CHARS)
        if (arguments is None or result is None
                or any(key in result for key in ("error", "refusal", "approved", "returncode", "outcome", "read_id", "sha256"))
                or any(result.get(key, False) is not False for key in (
                    "timed_out", "output_limited", "skipped", "cancelled", "interrupted"))):
            return None
        fields = BODY_FIELDS[name]
        fields = (fields,) if isinstance(fields, str) else fields
        change = elisions.get(number)
        omitted = (change is not None and change.get("tool_call_id") == identity
                   and result.get("context_elided") is True
                   and any(field in change["fields"] for field in fields))
        # Empty discovery results still convey a negative observation: keep
        # their entire result, including empty arrays and limitations.
        present = [result[field] for field in fields if field in result]
        empty = (name != "read_file" and bool(present)
                 and all(isinstance(value, list) and not value for value in present))
        if not omitted and (require_elision or not empty):
            return None
        metadata = {key: value for key, value in result.items() if not (omitted and key == "note")}
        rows.append([identity, name, arguments, metadata])
    return rows


def fold_inspections(messages, changes, cutoff, ambiguous, budget, wire_size, check_cancelled=None, *, secrets=(),
                     protocol=None, segment_size=None, protected=()):
    """Fold whole closed batches only, with exact wire savings and bounded ledgers."""
    elisions = {change["message"]: change for change in changes if not change.get("retained_read")}

    def batch_at(index):
        message = messages[index]
        calls = message.get("tool_calls", [])
        if (message.get("role") != "assistant" or "reasoning_content" in message
                or not calls or index + len(calls) >= cutoff or index in protected
                or not _plain_calls(message, protocol)):
            return None
        following = index + len(calls) + 1
        # Messages merges neighbouring assistant blocks. Never put ledger
        # text in front of a turn carrying thinking or signed content.
        if (protocol == "messages" and following < len(messages)
                and not _plain_calls(messages[following], protocol)):
            return None
        rows = inspection_rows(messages, index, elisions, ambiguous)
        if not rows:
            return None
        return index + len(calls) + 1, {"text": message.get("content"), "calls": rows}

    def payload(batches):
        value = {"context_folded": True, "batches": batches}
        if not folded:
            value.update(note=NOTE, columns=["call_id", "tool", "arguments", "result"])
        # Decoded arguments may contain escaped credentials that were not a
        # literal substring of their original JSON string. Sanitize structure.
        return redact(value, secrets)

    limit = min(budget, MAX_LEDGER_BYTES)

    def bounded_size(value):
        try:
            return encoded_size(value, max_bytes=limit, check_cancelled=check_cancelled)
        except JsonBudgetExceeded:
            return limit + 1

    output, folded, batches = [], [], []
    start = end = count = used = 0

    def flush():
        nonlocal batches, count
        if not batches:
            return
        # Each batch was counted after redaction before being admitted.
        summary = {"role": "assistant", "content": json.dumps(payload(batches), **JSON_OPTIONS)}
        if segment_size is None:
            before = sum(wire_size(message) for message in messages[start:end]) + end - start - 1
            after = wire_size(summary)
        else:
            following = messages[end] if end < len(messages) else None
            before = segment_size(messages[start:end], following)
            after = segment_size([summary], following)
        if before - after >= 128:
            output.append(summary)
            folded.append({"first_message": start, "last_message": end - 1, "inspections": count,
                           "before_bytes": before, "after_bytes": after})
        else:
            output.extend(messages[start:end])
        batches, count = [], 0

    index = 0
    while index < len(messages):
        if check_cancelled:
            check_cancelled()
        batch = batch_at(index) if index < cutoff else None
        if batch is not None:
            batch_end, value = batch
            call_count = len(value["calls"])
            # Compact JSON adds only one comma between batches. Count each
            # new batch once rather than rescanning the entire growing ledger.
            cost = bounded_size(redact(value, secrets))
            if batches and (count + call_count > MAX_GROUP_CALLS or used + 1 + cost > limit):
                flush()
            if not batches:
                used = bounded_size(payload([]))
            extra = cost + int(bool(batches))
            if used + extra <= limit and call_count <= MAX_GROUP_CALLS:
                if not batches:
                    start = index
                batches.append(value)
                used += extra
                count += call_count
                end = index = batch_end
                continue
        flush()  # User messages, failures and non-folded batches remain in order.
        output.append(messages[index])
        index += 1
    flush()
    return output, folded
