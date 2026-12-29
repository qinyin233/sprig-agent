"""Narrow structural observations for Python edit review. Never evaluate a node."""
import ast

from .python_repeats import expression_fingerprint
from .syntax import MAX_NODES

MAX_ISSUES = 128
MAX_TEXT = 4096
LABELS = {
    "identity_replace": "replace uses the same text twice",
    "identical_branches": "constant condition with identical branches",
    "overwrite_callable": "chained assignment overwrites the called name",
    "help_quote": "help starts with an unpaired quote",
}


def _literal(node):
    return isinstance(node, ast.Constant) and type(node.value) is str and len(node.value) <= MAX_TEXT


def _issue(node):
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "replace" and not node.keywords and len(node.args) == 2
            and (_literal(node.func.value) or isinstance(node.func.value, ast.JoinedStr))
            and all(map(_literal, node.args)) and node.args[0].value == node.args[1].value):
        return "identity_replace"
    if (isinstance(node, ast.IfExp) and isinstance(node.test, ast.Constant)
            and type(node.test.value) is bool):
        body = expression_fingerprint(node.body)
        if body and body == expression_fingerprint(node.orelse):
            return "identical_branches"
    if (isinstance(node, ast.Assign) and 2 <= len(node.targets) <= 8
            and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name)
            and all(isinstance(t, ast.Name) for t in node.targets)
            and any(t.id == node.value.func.id for t in node.targets)):
        return "overwrite_callable"
    if isinstance(node, ast.keyword) and node.arg == "help" and _literal(node.value):
        text = node.value.value.strip()
        if (text.startswith('"') and text[1:2].isalnum() and text.count('"') == 1
                and len(text.split()) >= 2 and text.isprintable()):
            return "help_quote"
    return None


def expression_issues(tree, check):
    """Match moved expressions by structure. Keep only digests, categories and lines."""
    found = {}
    total = 0
    for index, node in enumerate(ast.walk(tree)):
        if index >= MAX_NODES:
            return None
        if index % 128 == 0:
            check()
        if issue := _issue(node):
            total += 1
            if total > MAX_ISSUES:
                return None
            if key := expression_fingerprint(node):
                found.setdefault((issue, key), []).append(node.lineno)
    return found


def added_expressions(before, after):
    if before is None or not after:
        return []
    changes = []
    for key, lines in after.items():
        for line in sorted(lines)[len(before.get(key, ())):]:
            changes.append({"kind": "expression", "change": key[0], "line": line})
    return sorted(changes, key=lambda row: row["line"])
