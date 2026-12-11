"""Explicit composer selections. Typed labels never select attachments."""

import json
import re

from .attachments import LineSelection, line_bounds
from .composer import TrackedDraft


def file_label(selection):
    if isinstance(selection, LineSelection):
        bounds = str(selection.start) if selection.start == selection.end else f"{selection.start}-{selection.end}"
        return f"@{json.dumps(selection.path, ensure_ascii=False)}#{bounds}"
    return "@" + json.dumps(selection, ensure_ascii=False)


def range_query(query):
    match = re.fullmatch(r"(.*)#([0-9]+)(?:-([0-9]+))?", query)
    if match is None:
        return query, ()
    base, start, end = match.groups()
    return base, line_bounds(start, end or start)


class DraftFiles(TrackedDraft):
    def select(self, start, end, selection):
        """Return a new draft with bounded metadata; caller installs both atomically."""
        if not 0 <= start <= end <= len(self.text):
            raise ValueError("file selection no longer matches the draft")
        path = selection.path if isinstance(selection, LineSelection) else selection
        paths = (item.path if isinstance(item, LineSelection) else item for _, _, item, _ in self.spans)
        if len(self.spans) >= 16 or sum(len(item.encode("utf-8")) for item in paths) + len(path.encode("utf-8")) > 8192:
            raise ValueError("每条消息最多选择 16 个文件，路径合计最多 8 KiB")
        token = file_label(selection)
        candidate = DraftFiles(self.text)
        candidate.spans = list(self.spans)
        candidate.sync(self.text[:start] + token + self.text[end:], start, end)
        candidate.spans.append((start, start + len(token), selection, token))
        candidate.spans.sort()
        return candidate

    def paths(self):
        """Return the selected paths and any explicit line selection for each."""
        return tuple(dict.fromkeys(row[2] for row in self.spans))


def mention_query(text, cursor):
    """Recognize an unfinished @word at a whitespace boundary, never emails."""
    start = text.rfind("@", 0, cursor)
    if start < 0 or (start and not text[start - 1].isspace()):
        return None
    query = text[start + 1:cursor]
    if len(query) > 256 or any(char.isspace() or char in '\"@' for char in query):
        return None
    return start, cursor, query
