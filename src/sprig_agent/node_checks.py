"""Read Node's built-in test reporters. Diagnostics are never parsed as YAML."""

from collections import Counter
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class NodeFailure:
    path: str
    line: int
    title: str
    stack: tuple[str, ...]

    @property
    def identifier(self):
        # Durations, assertion text and line numbers can all change after an edit.
        return f"{len(self.path)}:{self.path}{self.title}"


_LOCATION = re.compile(r"(.+):([1-9][0-9]{0,5}):[1-9][0-9]*")
_DURATION = r"[0-9]+(?:\.[0-9]+)?"


def _tap(lines, tests, suites):
    if not lines:
        return None
    cases = []
    other_titles = set()
    top = total = suite_count = 0
    i = 0
    while i < len(lines) - 1:
        row = re.fullmatch(r"( *)(not ok|ok) ([1-9][0-9]*) - (.+)", lines[i])
        i += 1
        if not row:
            continue
        total += 1
        if not row[1]:
            top += 1
            if row[3] != str(top):
                return None
        indent = row[1] + "  "
        if i >= len(lines) or lines[i] != indent + "---":
            return None
        i += 1
        fields = {}
        stack = []
        in_stack = False
        while i < len(lines) and lines[i] != indent + "...":
            if not lines[i].startswith(indent):
                return None
            field = lines[i][len(indent):]
            i += 1
            if field.startswith("  "):
                if in_stack:
                    stack.append("at " + field[2:])
                continue
            key, _, value = field.partition(": ")
            if key in fields:
                return None
            fields[key] = value
            in_stack = key == "stack" and value in ("|-", "|")
        if i == len(lines):
            return None
        i += 1
        is_suite = fields.get("type") == "'suite'"
        if not is_suite and fields.get("type") != "'test'":
            return None
        suite_count += is_suite
        if row[2] == "ok":
            other_titles.add(row[4].partition(" # ")[0])
            continue
        if is_suite and fields.get("failureType") == "'subtestsFailed'":
            continue
        quoted = fields.get("location", "")
        if (is_suite or fields.get("failureType") != "'testCodeFailure'"
                or not quoted.startswith("'") or not quoted.endswith("'")):
            return None
        location = _LOCATION.fullmatch(quoted[1:-1].replace("\\\\", "\\"))
        if not location:
            return None
        cases.append(NodeFailure(location[1], int(location[2]), row[4], tuple(stack)))
    if (total != tests + suites or suite_count != suites or lines[-1] != f"1..{top}"
            or any(case.title in other_titles for case in cases)):
        return None
    return cases


def _spec(lines, details, tests, suites, failed):
    # Match each detailed failure to a mark above the summary. A suite may
    # also have a cross there, but only its failing tests appear below.
    marks = Counter()
    other_titles = set()
    total = 0
    for line in lines:
        marker = line.strip()
        row = re.fullmatch(rf"([✔✖﹣]) (.+) \({_DURATION}ms\)(?: # (?:SKIP|TODO).*)?", marker)
        if not row:
            continue
        total += 1
        if row[1] == "✖":
            marks[marker] += 1
        else:
            other_titles.add(row[2])
    if total != tests + suites or not failed <= marks.total() <= failed + suites:
        return None
    if not failed:
        return [] if not marks and not details else None
    if details[:2] != ["", "✖ failing tests:"]:
        return None
    cases = []
    i = 2
    while i < len(details):
        if i + 3 >= len(details) or details[i] or not details[i + 1].startswith("test at "):
            return None
        location = _LOCATION.fullmatch(details[i + 1][8:])
        marker = details[i + 2]
        title = re.fullmatch(rf"✖ (.+) \({_DURATION}ms\)", marker)
        if (not location or not title or title[1] in other_titles or not marks[marker]
                or not details[i + 3].startswith("  ")):
            return None
        marks[marker] -= 1
        i += 3
        stack = []
        while i < len(details) and details[i].startswith("  "):
            if details[i].startswith("      at "):
                stack.append(details[i][6:])
            i += 1
        cases.append(NodeFailure(location[1], int(location[2]), title[1], tuple(stack)))
    return cases


def node_report(lines):
    starts = [i for i, line in enumerate(lines) if line.startswith(("ℹ tests ", "# tests "))]
    if len(starts) != 1:
        return None
    start, = starts
    prefix = lines[start][:2]
    keys = ("tests", "suites", "pass", "fail", "cancelled", "skipped", "todo")
    counts = []
    if start + 8 > len(lines):
        return None
    for key, line in zip(keys, lines[start:start + 7]):
        match = re.fullmatch(prefix + key + r" ([0-9]{1,9})", line)
        if not match:
            return None
        counts.append(int(match[1]))
    tests, suites, passed, failed, cancelled, skipped, todo = counts
    if (cancelled or passed + failed == 0 or tests != passed + failed + skipped + todo or failed > 128
            or not re.fullmatch(prefix + "duration_ms " + _DURATION, lines[start + 7])):
        return None
    if prefix == "# ":
        if start + 8 != len(lines) or lines.count("TAP version 13") != 1:
            return None
        kind = "node_tap"
        cases = _tap(lines[lines.index("TAP version 13") + 1:start], tests, suites)
    else:
        kind = "node_spec"
        cases = _spec(lines[:start], lines[start + 8:], tests, suites, failed)
    if cases is None or len(cases) != failed or any(not case.title.strip() for case in cases):
        return None
    return kind, tuple(cases)
