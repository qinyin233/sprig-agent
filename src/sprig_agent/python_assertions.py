"""Report assertions whose condition cannot be false if evaluation completes."""

import ast
from dataclasses import dataclass, field

from .python_repeats import expression_fingerprint
from .syntax import MAX_NODES

MAX_ASSERTIONS = 512


def _truth(node, depth=0):
    """Three-valued syntax check. Never evaluate a call, operator, or reference."""
    if depth > 12:
        return None
    if isinstance(node, ast.Constant):
        return bool(node.value)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        if not node.elts:
            return False
        return True if any(not isinstance(entry, ast.Starred) for entry in node.elts) else None
    if isinstance(node, ast.Dict):
        if not node.keys:
            return False
        return True if any(key is not None for key in node.keys) else None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        operand = _truth(node.operand, depth + 1)
        return None if operand is None else not operand
    if isinstance(node, ast.BoolOp):
        decisive = isinstance(node.op, ast.Or)
        answer = not decisive
        for item in node.values:
            value = _truth(item, depth + 1)
            if value is decisive:
                return decisive
            if value is None:
                answer = None
        return answer
    if isinstance(node, ast.IfExp):
        condition = _truth(node.test, depth + 1)
        if condition is not None:
            return _truth(node.body if condition else node.orelse, depth + 1)
        yes, no = _truth(node.body, depth + 1), _truth(node.orelse, depth + 1)
        return yes if yes is no else None
    return None


def _placeholder(stmt):
    if isinstance(stmt, ast.Return):
        return stmt.value is None or (isinstance(stmt.value, ast.Constant) and stmt.value.value is None)
    return isinstance(stmt, ast.Pass) or (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))


@dataclass
class AssertionSnapshot:
    conditions: dict = field(default_factory=dict)
    tests: dict = field(default_factory=dict)

    @classmethod
    def collect(cls, tree, check):
        snapshot = cls()
        count = 0
        for ordinal, node in enumerate(ast.walk(tree), 1):
            if ordinal > MAX_NODES:
                return None
            if ordinal % 128 == 0:
                check()
            if not isinstance(node, ast.Assert):
                continue
            count += 1
            if count > MAX_ASSERTIONS:
                return None
            if _truth(node.test) is True and (key := expression_fingerprint(node.test)):
                snapshot.conditions.setdefault(key, []).append(node.lineno)
        # Only top-level tests and methods with unambiguous names can be
        # compared. Keep names local to this edit, never in review receipts.
        def collect_tests(owner, body):
            for stmt in body:
                check()
                if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) or not stmt.name.startswith("test_"):
                    continue
                key = owner, stmt.name
                if key in snapshot.tests:
                    snapshot.tests[key] = None
                else:
                    snapshot.tests[key] = (stmt.lineno, any(isinstance(s, ast.Assert) for s in stmt.body),
                                           all(_placeholder(s) for s in stmt.body))
                if len(snapshot.tests) > MAX_ASSERTIONS:
                    return False
            return True

        if not collect_tests(None, tree.body):
            return None
        for item in tree.body:
            if isinstance(item, ast.ClassDef) and not collect_tests(item.name, item.body):
                return None
        return snapshot


def assertion_changes(before, after):
    if before is None or after is None:
        return []
    changes = [{"kind": "assertion", "line": line, "change": "always_truthy"}
               for key, lines in after.conditions.items() if key not in before.conditions for line in lines]
    for key, new in after.tests.items():
        old = before.tests.get(key)
        if old and new and old[1] and new[2]:
            changes.append({"kind": "test", "before_line": old[0], "line": new[0], "change": "empty_test"})
    return sorted(changes, key=lambda row: row["line"])
