"""Bounded physical-line tails. CR, LF and CRLF are the only line endings."""


MAX_TAIL_LINES = 2000


def physical_lines(text):
    if not text:
        return 0
    return text.count("\n") + text.count("\r") - text.count("\r\n") + int(text[-1] not in "\r\n")


def reverse_spans(text, count, check):
    """Yield complete lines from the right, scanning each separator at most once.

    Cache the previous CR and LF separately. Repeatedly seeking a missing CR
    from each LF in a large Unix log would make the scan quadratic.
    """
    end = cr = lf = len(text)
    carriage, newline = ("\r", "\n") if isinstance(text, str) else (b"\r", b"\n")
    for index in range(count):
        if not end:
            break
        if not index % 128:
            check()
        stop = end
        if text[stop - 1:stop] == newline:
            stop -= 1
        if stop and text[stop - 1:stop] == carriage:
            stop -= 1
        if cr >= stop:
            cr = text.rfind(carriage, 0, stop)
        if lf >= stop:
            lf = text.rfind(newline, 0, stop)
        start = max(cr, lf) + 1
        yield start, end
        end = start


def tail_page(text, offset, limit, numbered, budget, check):
    total = physical_lines(text)
    requested = max(1, total + offset + 1)
    end = min(total, requested + limit - 1)
    lines = []
    for back, (left, right) in enumerate(reverse_spans(text, -offset, check)):
        line = total - back
        if line > end:
            continue
        if right - left > budget:
            break
        value = (f"{line}: " if numbered else "") + text[left:right]
        size = len(value.encode("utf-8"))
        if size > budget:
            break
        lines.append(value)
        budget -= size
    check()
    if total and not lines:
        raise ValueError("line exceeds the output limit; use cursor='end' to read UTF-8 pages from EOF")
    start = end - len(lines) + 1
    following = end + 1
    if following > 1_000_000:
        following = end - total  # Only a negative offset can reach these last lines.
    return {"offset": start, "end_line": end, "total_lines": total, "content": "".join(reversed(lines)),
            "truncated": start != requested or end < total, "range_complete": start == requested,
            "line_truncated": False, "next_offset": following if end < total else None,
            **({"line_numbers": True} if numbered else {})}
