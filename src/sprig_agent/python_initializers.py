"""Static observations of direct Python base initializer calls, without executing code."""

import ast
from dataclasses import dataclass


@dataclass(frozen=True)
class Initializers:
    bases: tuple[str, ...]
    receiver: str
    calls: tuple[tuple[str, int], ...]


def _name(expr):
    parts = []
    while isinstance(expr, ast.Attribute) and len(parts) < 8:
        parts.append(expr.attr)
        expr = expr.value
    if isinstance(expr, ast.Name):
        return ".".join([expr.id, *reversed(parts)])
    return None


def _target(call, owner, receiver, bases):
    target = call.func.value
    if isinstance(target, ast.Call) and isinstance(target.func, ast.Name) and target.func.id == "super":
        if not target.keywords and (not target.args or (
                len(target.args) == 2 and _name(target.args[0]) == owner.name and _name(target.args[1]) == receiver)):
            return "super()"
    elif call.args and _name(call.args[0]) == receiver and (key := _name(target)) in bases:
        return key
    return None


def collect_initializers(node, owner, receiver, check_cancelled):
    """Decline dynamic bases, reassigned dispatch and non-straight-line calls."""
    if not 1 <= len(owner.bases) <= 16 or owner.keywords or owner.decorator_list:
        return None
    bases = tuple(_name(base) for base in owner.bases)
    if None in bases or len(bases) != len(set(bases)):
        return None
    calls = {}
    direct = set()
    for index, statement in enumerate(node.body):
        if index % 64 == 0:
            check_cancelled()
        if index >= 512:
            return None
        if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Call):
            continue
        call = statement.value
        if not isinstance(call.func, ast.Attribute) or call.func.attr != "__init__":
            continue
        key = _target(call, owner, receiver, bases)
        if key is None or key in calls:
            return None
        direct.add(call.func)
        calls[key] = statement.lineno
    # A moved call in an if/try, an alias or a nested scope is ambiguous.
    for index, child in enumerate(ast.walk(node)):
        if index % 64 == 0:
            check_cancelled()
        if index >= 2048:
            return None
        if isinstance(child, ast.Attribute) and child.attr == "__init__" and child not in direct:
            return None
    return Initializers(bases, receiver, tuple(calls.items()))


def removed_initializers(old, new, line):
    if not old or not new or (old.bases, old.receiver) != (new.bases, new.receiver):
        return []
    before, after = dict(old.calls), dict(new.calls)
    # A transition to cooperative super() or a different direct call may
    # initialize the same parents. Never suggest an extra call in that case.
    if not after.keys() < before.keys():
        return []
    return [{"kind": "constructor", "change": "base_init_removed", "before_line": previous, "line": line,
             "risks": ["possible_missing_base_state"]}
            for target, previous in old.calls if target not in after]
