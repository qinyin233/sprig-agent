"""Local, separately approved insertions from exact edit backups."""
import ast
from dataclasses import dataclass
from typing import TYPE_CHECKING
import warnings

if TYPE_CHECKING:
    from .sibling_imports import ImportPlan


@dataclass(frozen=True, repr=False)
class Repair:
    record: dict
    revision: tuple
    jobs: int
    journal: dict
    target: str | None = None
    sibling: "ImportPlan | None" = None


def _physical_lines(text):
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.split("\n") if normalized.count("\n") < 16384 else None


def _single_statement(line, kind):
    if not line or len(line) > 256 or ";" in line or "#" in line:
        return False
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        statements = ast.parse(line.lstrip()).body
    if len(statements) != 1:
        return False
    node = statements[0]
    if kind == "import":
        return (line == line.lstrip() and isinstance(node, (ast.Import, ast.ImportFrom))
                and len(node.names) == 1)
    if kind == "constructor":
        return (line != line.lstrip() and isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Attribute) and node.value.func.attr == "__init__")
    return line != line.lstrip() and isinstance(node, ast.Return) and node.value is not None


def repair_edits(before, after, review):
    """Return one set of insertions in current line coordinates, or no proposal."""
    changes = [item for item in (review or {}).get("changes", ())
               if item["kind"] == "import" or item["change"] in ("final_return_removed", "base_init_removed")]
    if not changes or review["omitted"]:
        return []
    old, new = _physical_lines(before), _physical_lines(after)
    if not old or not new:
        return []
    sites = {}
    for item in changes:
        previous = item["before_line"]
        if not 1 <= previous <= len(old):
            return []
        line = old[previous - 1]
        kind = "constructor" if item["change"] == "base_init_removed" else (
            "import" if item["kind"] == "import" else "return")
        try:
            if not _single_statement(line, kind):
                return []
        except (MemoryError, RecursionError, SyntaxError, ValueError, Warning):
            return []
        # The prefix before an import and the suffix after a return must still
        # match the backup. Do not guess new positions by searching for text.
        if kind in ("import", "constructor"):
            start = previous
            if old[:start - 1] != new[:start - 1] or start > len(new):
                return []
            if kind == "constructor" and new[start - 1:start] != old[previous:previous + 1]:
                return []
        else:
            start = item["line"] + 1
            if start > len(new) or new[start - 1:] != old[previous:]:
                return []
        if start in sites:
            return []
        sites[start] = line
    return [{"start_line": start, "end_line": start - 1, "lines": [sites[start]]} for start in sorted(sites)]
