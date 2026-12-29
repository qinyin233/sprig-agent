"""Bounded location hints for rejected edits, without choosing replacements."""

import heapq
import io
from itertools import chain, repeat

from .config import redact
from .map_selection import encoded_size


def with_edit_failure(config, result, failure):
    """Fit optional navigation after the caller has added its status fields."""
    brief = {key: failure[key] for key in ("reason", "hunk", "source", "index") if key in failure}
    for detail in (failure, brief):
        candidate = {**result, "edit_failure": detail}
        if max(encoded_size(candidate), encoded_size(redact(candidate, config.secrets))) <= config.max_output:
            return candidate
    return result


def line_number(text, position):
    # Physical CR/LF lines, including lone CR; a CRLF is one boundary.
    number = 1 + text.count("\n", 0, position) + text.count("\r", 0, position) - text.count("\r\n", 0, position)
    if 0 < position < len(text) and text[position] == "\n" and text[position - 1] == "\r":
        number -= 1
    return number


def _offset(text, row, column, check):
    """Parser coordinates exclude the BOM and treat CRLF as one newline."""
    offset = int(text.startswith("\ufeff"))
    with io.StringIO(text[offset:], newline="") as lines:
        for number, line in enumerate(lines, 1):
            if number % 256 == 0:
                check()
            if number == row:
                return offset + min(column - 1, len(line.rstrip("\r\n")))
            offset += len(line)
    return offset


def proposal_position(before, after, positions, issue, check, *, hunk=False):
    """Map the parser's point, not the cause. Spans are half-open and in file order."""
    point = _offset(after, issue["line"], issue["column"], check)
    key = "hunk" if hunk else "edit"
    shift = 0
    nearest = distance = None
    for index, stop, left, right in positions:
        # A parser can point at the missing token immediately after the
        # last code point. There is no following source at that boundary.
        at_end = left < point == right == len(after) and not after.endswith(("\r", "\n"))
        if left <= point < right or at_end:
            return {key: index, "replacement_line": line_number(after, point) - line_number(after, left) + 1}
        gap = max(left - point, point - right)
        if distance is None or gap < distance:
            nearest, distance = index, gap
        if point >= right:
            shift = right - stop
    return {"original_line": line_number(before, point - shift), "nearest_" + key: nearest}


def _locations(before, previous, check_cancelled):
    """Yield page starts, preferring several lines at matching relative offsets."""
    # Keep one position per distinct line. Each source line can contribute to
    # just one proposed start. A 50-line page reserves two leading context lines.
    anchors = {}
    for index, line in enumerate(io.StringIO(previous, newline="")):
        check_cancelled()
        if index >= 64:
            break
        anchor = line.strip()
        if 0 < len(anchor) <= 256:
            anchors.setdefault(anchor, min(index, 47))
    if not anchors:
        return
    if len(anchors) == 1:
        # No relative alignment to measure. Let the consumer stop on overflow.
        for number, line in enumerate(io.StringIO(before, newline=""), 1):
            check_cancelled()
            if line.strip() in anchors:
                yield number
        return

    def scores():
        pending = {}
        # All starts up to line 3 yield the same first read window.
        best_first = None
        lines = io.StringIO(before, newline="")
        # Flush the last 47 starts at EOF without adding more matches.
        for number, line in enumerate(chain(lines, repeat("", 47)), 1):
            check_cancelled()
            anchor = line.strip()
            relative = anchors.get(anchor)
            if relative is not None:
                start = number - relative
                hits, chars = pending.get(start, (0, 0))
                pending[start] = hits + 1, chars + len(anchor)
            # Later source lines cannot contribute beyond this point.
            start = number - 47
            score = pending.pop(start, None)
            if score is not None:
                if start <= 3:
                    if best_first is None or score > best_first:
                        best_first = score
                else:
                    yield (*score, -start)
        if best_first is not None:
            yield (*best_first, -1)

    # The fourth distinct page detects overflow, even with a normalized hit.
    for _, _, negative in heapq.nlargest(4, scores()):
        yield -negative


def failure_details(before, previous, index, starts, check_cancelled):
    """Inputs already passed file privacy/size checks. Return metadata only.

    Only read locations use line alignment. Old text and write preconditions
    are never inferred from a suggestion.
    """
    check_cancelled()
    reason = "ambiguous" if starts else "not_found" if previous else "empty_old"
    result = {"index": index, "reason": reason, "exact_matches_min": 2 if starts else 0,
              "read_suggestions": [], "suggestions_truncated": False,
              "note": "Navigation hints only. Read current lines and submit a unique exact old block; no edit was applied."}
    size = min(50, line_number(previous, len(previous)) + 4)
    offsets = set()
    def suggest(number):
        offset = max(1, number - 2)
        if offset in offsets:
            return True
        if len(offsets) == 3:
            result["suggestions_truncated"] = True
            return False
        offsets.add(offset)
        result["read_suggestions"].append({"offset": offset, "limit": size, "line_numbers": False})
        return True
    if starts:
        for start in starts:
            check_cancelled()
            suggest(line_number(before, start))
        return result
    if not previous:
        return result
    # Diagnose newline-only differences, but do not normalize a write or infer
    # that a normalized occurrence is a unique exact replacement.
    normalized = before.replace("\r\n", "\n").replace("\r", "\n")
    needle = previous.replace("\r\n", "\n").replace("\r", "\n")
    check_cancelled()
    first = normalized.find(needle)
    if first >= 0:
        result["reason"] = "line_endings_mismatch"
        result["normalized_matches_min"] = 1 if normalized.find(needle, first + 1) < 0 else 2
        # Normalizing CR/LF preserves physical line numbers.
        suggest(line_number(normalized, first))
    for number in _locations(before, previous, check_cancelled):
        if not suggest(number):
            break
    check_cancelled()
    return result
