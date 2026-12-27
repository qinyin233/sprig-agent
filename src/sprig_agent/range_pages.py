"""Choose complete physical lines from oversized, explicitly selected source regions."""
import re

from .search import ranges_before_eof


def physical_spans(text):
    """CR, LF or CRLF only, without allocating a second full text buffer."""
    start = 0
    for match in re.finditer(r"\r\n?|\n", text):
        yield start, match.end()
        start = match.end()
    if start < len(text):
        yield start, len(text)


def fit_ranges(text, ranges, *, clip_eof, budget, check, fit):
    """Fit nonempty prefixes, sharing bytes across ranges and never bridging a gap.

    The caller already validated the entire snapshot. Rank complete lines by the
    bytes needed to reach them *within that range*, then measure actual serialized
    candidates including metadata. A huge line only blocks its own remaining tail.
    """
    chunks = [[] for _ in ranges]
    costs = []
    group = used = number = 0
    for number, (left, right) in enumerate(physical_spans(text), 1):
        if number % 256 == 0:
            check()
        start, end = ranges[group]
        if number < start:
            continue
        if right - left <= budget - used:
            size = len(str(number)) + 2 + len(text[left:right].encode("utf-8"))
            used += size
            if used <= budget:
                chunks[group].append((number, left, right))
                costs.append((used, group, size))
        else:
            used = budget
        if number == end:
            group += 1
            if group == len(ranges):
                break
            used = 0
    check()
    clipped = group < len(ranges)
    if not costs or (clipped and not clip_eof):
        return None
    if clipped:
        ranges = ranges_before_eof(ranges, number)
    costs.sort()
    # Even a trial serialization must fit the raw byte ceiling. This keeps
    # transient buffers bounded when the caller requests eight large sections.
    maximum = 0
    for _, _, size in costs:
        budget -= size
        if budget < 0:
            break
        maximum += 1

    def render(count):
        lengths = [0] * len(ranges)
        for _, index, _ in costs[:count]:
            lengths[index] += 1
        shown, remaining, content = [], [], []
        for (start, end), length, lines in zip(ranges, lengths, chunks):
            if length:
                shown.append([start, start + length - 1])
                content.extend(f"{i}: {text[a:b]}" for i, a, b in lines[:length])
            if start + length <= end:
                remaining.append([start + length, end])
        result = {"content": "".join(content), "line_numbers": True, "ranges": shown,
                  "range_complete": False, "truncated": True, "next_ranges": remaining}
        if clipped:
            result.update(eof_clipped=True, total_lines=number)
        return result

    # A complete result was already tried, without pagination overhead.
    return fit(min(maximum, sum(end - start + 1 for start, end in ranges) - 1), render)
