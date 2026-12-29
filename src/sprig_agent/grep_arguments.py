"""Only equivalent, single-valued search options are accepted at the model boundary."""
from typing import NamedTuple


class ContextSides(NamedTuple):
    before: int
    after: int


# Keep the advertised schema small. These alternate spellings never enable a
# tool, select a second scope, or suppress validation by the ordinary search.
_RENAMES = {
    "include": "glob", "include_pattern": "glob", "dir_path": "path",
    "max_matches_per_file": "matches_per_file", "total_max_matches": "limit",
    "head_limit": "limit", "context_lines": "context", "-C": "context", "-i": "ignore_case",
    "-n": "line_numbers", "-A": "after_context", "-B": "before_context",
}
_INVERT = {"caseSensitive": "ignore_case", "case_sensitive": "ignore_case", "regex": "literal"}
_FIELDS = _RENAMES.keys() | _INVERT.keys() | {"names_only", "line_numbers", "before_context", "after_context"}


def grep_arguments(arguments):
    """Return a fresh canonical mapping when needed, or None on any ambiguity."""
    if not _FIELDS.intersection(arguments) and arguments.get("output_mode") != "files_with_matches":
        return arguments
    if "-i" in arguments and type(arguments["-i"]) is not bool:
        return None
    result = dict(arguments)
    for alias, target in _RENAMES.items():
        if alias in result:
            if target in result:
                return None
            result[target] = result.pop(alias)
    for alias, target in _INVERT.items():
        if alias in result:
            if target in result or type(result[alias]) is not bool:
                return None
            result[target] = not result.pop(alias)
    if "before_context" in result or "after_context" in result:
        sides = ContextSides(result.pop("before_context", 0), result.pop("after_context", 0))
        if "context" in result or any(type(value) is not int for value in sides):
            return None
        result["context"] = sides.before if sides.before == sides.after else sides
    if "names_only" in result:
        if "output_mode" in result or type(result["names_only"]) is not bool:
            return None
        result["output_mode"] = "files" if result.pop("names_only") else "content"
    if result.get("output_mode") == "files_with_matches":
        result["output_mode"] = "files"
    if "line_numbers" in result:
        if result.pop("line_numbers") is not True or result.get("output_mode", "content") != "content":
            return None
    return result
