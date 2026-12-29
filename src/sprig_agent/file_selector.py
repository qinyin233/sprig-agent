"""Limited brace choices for discovery tools. Configuration globs stay literal."""
from .search import FileGlob


_MAX_OPTIONS = 16


def _expand(pattern):
    variants, start, left, commas = [""], 0, None, []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "[":
            # fnmatch classes can include commas, braces, and a first ']'.
            offset = index + 1
            if pattern[offset:offset + 1] == "!":
                offset += 1
            if pattern[offset:offset + 1] == "]":
                offset += 1
            end = pattern.find("]", offset)
            if end >= 0:
                index = end + 1
                continue
        if char == "{":
            if left is not None:
                raise ValueError("glob cannot nest brace alternatives")
            left, commas = index, []
        elif char == "," and left is not None:
            commas.append(index)
        elif char == "}" and left is not None:
            if commas:
                if len(variants) * (len(commas) + 1) > _MAX_OPTIONS:
                    raise ValueError("glob allows at most 16 combinations")
                edges = [left, *commas, index]
                choices = [pattern[a + 1:b] for a, b in zip(edges, edges[1:])]
                if any(not part or "/" in part or part.startswith("!") for part in choices):
                    raise ValueError("glob choices need nonempty positive alternatives without '/'")
                prefix = pattern[start:left]
                variants = [v + prefix + part for v in variants for part in choices]
                start = index + 1
            left = None
        index += 1
    if left is not None and commas:
        raise ValueError("close glob alternatives with '}'")
    return dict.fromkeys(v + pattern[start:] for v in variants)


class FileSelector:
    """Check each path once against all validated choices, in a single traversal."""

    def __init__(self, pattern):
        original = FileGlob(pattern)
        self.options = [original]
        if "{" in pattern and "," in pattern:
            self.options = [FileGlob(option) for option in _expand(pattern)]

    def matches(self, parts):
        return any(option.matches(parts) for option in self.options)

    def could_descend(self, parts):
        return any(option.could_descend(parts) for option in self.options)
