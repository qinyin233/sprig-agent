"""Read-only decoration of the exact text offered to the reviewer."""
from bisect import bisect_right
from dataclasses import dataclass
import re

from textual.geometry import Offset
from textual.widgets import TextArea


_RANGE = re.compile(r"@@ -[0-9]{1,9}(?:,([0-9]{1,9}))? \+[0-9]{1,9}(?:,([0-9]{1,9}))? @@")
_EOL = ("\\ No newline at end of file", "\\ CR line ending")


@dataclass(frozen=True)
class Hunk:
    header: int
    end: int
    added: int
    deleted: int


def _hunk(lines, row):
    header = _RANGE.fullmatch(lines[row])
    if not header:
        return
    old, new = (int(n or 1) for n in header.groups())
    plus = minus = 0
    cursor = row + 1
    while old or new:
        if cursor >= len(lines):
            return
        prefix = lines[cursor][:1]
        if prefix == "+" and new:
            plus += 1
            new -= 1
        elif prefix == "-" and old:
            minus += 1
            old -= 1
        elif prefix == " " and old and new:
            old -= 1
            new -= 1
        else:
            return
        cursor += 1
        if cursor < len(lines) and lines[cursor] in _EOL:
            cursor += 1
    if plus or minus:
        return Hunk(row, cursor, plus, minus)


def _parse_hunks(lines, approval):
    """Skip command output and incomplete excerpts. The labels never grant authority."""
    row = 1 if lines[0].startswith("User-selected edit scope is ") else 0
    if approval and (row >= len(lines) or not lines[row].startswith((
            "WRITE ", "DELETE ", "UNDO ", "REDO ", "REPAIR ", "RESOLVE ", "COPY FOR MOVE "))):
        return ()
    hunks = []
    while row + 2 < len(lines):
        if lines[row].startswith("--- ") and lines[row + 1].startswith("+++ "):
            row += 2
            while row < len(lines) and (part := _hunk(lines, row)):
                hunks.append(part)
                row = part.end
        else:
            row += 1
    return tuple(hunks)


def diff_hunks(text, *, approval):
    return _parse_hunks(text.split("\n"), approval)


def _replacements(lines, hunks):
    """Underline the differing part only for an unambiguous one-line replacement."""
    for part in hunks:
        for i in range(part.header + 1, part.end - 1):
            if (not lines[i].startswith("-") or not lines[i + 1].startswith("+")
                    or lines[i - 1].startswith("-")
                    or (i + 2 < part.end and lines[i + 2].startswith("+"))):
                continue
            old, new = lines[i], lines[i + 1]
            if max(len(old), len(new)) > 8192:
                continue
            start = 1
            common = min(len(old), len(new))
            while start < common and old[start] == new[start]:
                start += 1
            tail = 0
            while tail < common - start and old[-1 - tail] == new[-1 - tail]:
                tail += 1
            for row in (i, i + 1):
                end = len(lines[row]) - tail
                if start < end:
                    yield row, (start, end)


class DiffArea(TextArea):
    """Style diff prefixes without interpreting markup, hiding lines or altering copies."""

    def __init__(self, text="", *, approval=False, **options):
        self.approval = approval
        self._index(text)
        super().__init__(text, read_only=True, **options)

    def _index(self, text):
        lines = text.split("\n")
        self.hunks = _parse_hunks(lines, self.approval)
        self.headers = tuple(part.header for part in self.hunks)
        self._diff_spans = dict(_replacements(lines, self.hunks))
        self._last_jump = None

    def load_text(self, text):
        self._index(text)
        super().load_text(text)

    def get_line(self, line_index):
        line = super().get_line(line_index)
        index = bisect_right(self.headers, line_index) - 1
        if index < 0 or line_index >= self.hunks[index].end:
            return line
        if self.headers[index] == line_index:
            line.stylize("bold underline")
        elif line.plain.startswith(("+", "-")):
            line.stylize("bold bright_green" if line.plain[0] == "+" else "bold bright_red", 0, 1)
            if line_index in self._diff_spans:
                line.stylize("bold underline", *self._diff_spans[line_index])
            spaces = len(line.plain.rstrip(" "))
            if spaces < len(line.plain):
                line.stylize("reverse", spaces)
        elif line.plain in _EOL:
            line.stylize("italic")
        return line

    def move_hunk(self, direction):
        """Jump relative to what is actually visible, even after manual scrolling."""
        if not self.hunks:
            return
        if self._last_jump and self._last_jump[1] == self.scroll_offset.y:
            # The last hunk can end before the bottom of a full screen.
            index = self._last_jump[0] + direction
        else:
            top = self.wrapped_document.offset_to_location(Offset(0, self.scroll_offset.y))[0]
            index = bisect_right(self.headers, top if direction > 0 else top - 1)
            if direction < 0:
                index -= 1
        index %= len(self.headers)
        target = self.headers[index]
        offset = self.wrapped_document.location_to_offset((target, 0))
        self.scroll_to(y=offset.y, x=0, animate=False, immediate=True)
        self._last_jump = (index, self.scroll_offset.y)
        return index + 1
