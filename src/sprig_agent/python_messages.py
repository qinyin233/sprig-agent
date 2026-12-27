"""Compare punctuation in closely parallel Python output templates."""
import ast
from hashlib import sha256
import re
from string import Formatter

MAX_CHARS = 256
MAX_MESSAGES = 128
_SLOT = "\0"


def _text(node):
    if isinstance(node, ast.JoinedStr):
        parts = []
        if len(node.values) > 3:
            return None
        for value in node.values:
            if isinstance(value, ast.FormattedValue):
                if value.format_spec is not None:
                    return None
                parts.append(_SLOT)
            elif isinstance(value, ast.Constant) and isinstance(value.value, str) and len(value.value) <= MAX_CHARS:
                if _SLOT in value.value:
                    return None
                parts.append(value.value)
        return "".join(parts)
    if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
        return None
    text = node.value
    if len(text) > MAX_CHARS or _SLOT in text or text.count("{") != 1 or text.count("}") != 1:
        return None
    try:
        parts = []
        for literal, name, spec, _ in Formatter().parse(text):
            parts.append(literal)
            if name is not None:
                if spec:
                    return None
                parts.append(_SLOT)
        return "".join(parts)
    except ValueError:
        return None


def shape(node):
    """A single display field and at least three words of natural-language context."""
    text = _text(node)
    if (not text or len(text) > MAX_CHARS or text.count(_SLOT) != 1
            or not text.replace(_SLOT, "").isprintable() or text.count(" ") < 2):
        return None
    words, gaps, last = [], [], 0
    for match in re.finditer(r"\w+|\0", text):
        words.append(match[0].casefold())
        gaps.append(text[last:match.start()])
        last = match.end()
    gaps.append(text[last:])
    if not 4 <= len(words) <= 20 or any(len(span) > 8 for span in gaps):
        return None
    return (tuple(words), tuple(gaps))


def _one_mark(a, b):
    """One punctuation insertion, deletion or substitution, never whitespace alone."""
    if len(a) < len(b):
        a, b = b, a
    if len(a) - len(b) > 1 or a == b:
        return False
    if len(a) == len(b):
        changes = [(x, y) for x, y in zip(a, b) if x != y]
        return len(changes) == 1 and not any(mark.isspace() for mark in changes[0])
    return any(not mark.isspace() and a[:i] + a[i + 1:] == b for i, mark in enumerate(a))


def parallel_messages(shapes, check):
    """Never select a preferred spelling. Both variants may be intentional."""
    if len(shapes) > MAX_MESSAGES:
        return None
    seen, found = {}, {}
    for (words, gaps), line in shapes.items():
        check()
        slot = words.index(_SLOT)
        group = seen.setdefault((len(words), words[0], slot), [])
        identity = sha256(repr((words, gaps)).encode("utf-8")).digest()
        for old, previous, other, prior in group:
            if other == line or sum(a != b for a, b in zip(words, old)) > 1:
                continue
            changed = [index for index, (a, b) in enumerate(zip(gaps, previous)) if a != b]
            if len(changed) != 1 or changed[0] not in (slot, slot + 1):
                continue
            a, b = gaps[changed[0]], previous[changed[0]]
            if not _one_mark(a, b):
                continue
            key = (*sorted((identity, prior)), "parallel_punctuation")
            found[key] = [tuple(sorted((other, line)))]
            if len(found) > MAX_MESSAGES:
                return None
        group.append((words, gaps, line, identity))
    return found
