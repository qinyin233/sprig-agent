"""Compare explicit receivers on statically known, already bound Python calls."""
import ast
from collections import Counter

from .python_api import MAX_DECLARATIONS, MAX_PARAMETERS, _accepts
from .python_imports import _Scope, _binding, _runtime_nodes


def _method_calls(node, receiver, check):
    # Defaults, decorators, closures and comprehensions have different lookup
    # rules. Be conservative if the receiver or super can be rebound here.
    local = _Scope()
    calls = []
    for item, scope in _runtime_nodes(ast.Module(body=node.body, type_ignores=[]), check, local):
        if scope is not local:
            continue
        if _binding(item) in {receiver, "super", "__class__"}:
            return ()
        if (isinstance(item, ast.Call) and isinstance(item.func, ast.Attribute) and item.args
                and isinstance(item.args[0], ast.Name) and item.args[0].id == receiver):
            calls.append(item)
            if len(calls) > MAX_DECLARATIONS:
                return ()
    return calls


def _shape(call, method):
    if len(call.args) + len(call.keywords) > MAX_PARAMETERS + 1:
        return None
    if any(isinstance(arg, ast.Starred) for arg in call.args):
        return None
    kwargs = {entry.arg: None for entry in call.keywords}
    if None in kwargs or len(kwargs) != len(call.keywords):
        return None
    args = [None] * len(call.args)
    # Passing the instance as data is valid. Only flag calls rejected with
    # this argument AND accepted without it, including keyword collisions.
    if _accepts(method, args, kwargs) or not _accepts(method, args[1:], kwargs):
        return None
    return len(args), tuple(sorted(kwargs))


def _members(cls, check):
    """Count dispatch candidates in the class body, including later assignments."""
    local, counts = _Scope(), Counter()
    for node, scope in _runtime_nodes(ast.Module(body=cls.body, type_ignores=[]), check, local):
        if scope is local and (name := _binding(node)):
            counts[name] += 1
    return counts


def mistakes(tree, declarations, check):
    """Keep counts by logical call shape across line shifts, never retain a tree."""
    if declarations is None:
        return None
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)
               and not node.decorator_list and not node.keywords and len(node.bases) <= 1}
    if not classes:
        return {}
    module, counts, modified = _Scope(), Counter(), set()
    for node, scope in _runtime_nodes(tree, check, module):
        if scope is module:
            name = _binding(node)
            if name in ("super", "*"):
                return None
            if name in classes:
                counts[name] += 1
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
            modified.add(node.attr)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("setattr", "delattr"):
            if len(node.args) < 2 or not isinstance(node.args[1], ast.Constant) or not isinstance(node.args[1].value, str):
                return None
            modified.add(node.args[1].value)

    members = {name: _members(cls, check) for name, cls in classes.items() if counts[name] == 1}
    issues = {}
    for owner, cls in classes.items():
        check()
        if owner not in members or "__getattribute__" in members[owner]:
            continue
        for node in cls.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            caller = declarations.get((owner, node.name))
            if (caller is None or caller.binding not in ("instance", "classmethod")
                    or members[owner][node.name] != 1):
                continue
            args = node.args
            positional = [*args.posonlyargs, *args.args]
            receiver = positional[0].arg
            if "super" in {arg.arg for arg in [*positional, *args.kwonlyargs, args.vararg, args.kwarg] if arg}:
                continue
            for call in _method_calls(node, receiver, check):
                check()
                expr, attr = call.func.value, call.func.attr
                if isinstance(expr, ast.Name) and expr.id == receiver:
                    target = owner
                    via = "class" if caller.binding == "classmethod" else "instance"
                elif (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "super"
                      and not expr.args and not expr.keywords and cls.bases and isinstance(cls.bases[0], ast.Name)):
                    target = cls.bases[0].id
                    via = "super"
                else:
                    continue
                method = declarations.get((target, attr))
                if (target not in members or method is None or method.binding != caller.binding
                        or attr in modified or members[target][attr] != 1):
                    continue
                shape = _shape(call, method)
                if shape is None:
                    continue
                key = (owner, node.name, via, target, attr, shape)
                issues.setdefault(key, []).append({"issue": "extra_receiver", "via": via, "line": call.lineno,
                                                   "declaration_line": method.line, "positional": shape[0]})
                if len(issues) > MAX_DECLARATIONS:
                    return None
    return issues


def introduced(before, after):
    if before is not None and after is not None:
        for key, calls in after.items():
            if len(calls) > len(before.get(key, ())):
                return sorted(calls, key=lambda issue: issue["line"])[len(before.get(key, ()))]
    return None
