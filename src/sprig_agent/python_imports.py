"""Bounded checks for references left after an approved module import is removed."""
import ast
import builtins
from dataclasses import dataclass, field

from .syntax import MAX_NODES


MAX_IMPORTS = 512


def module_imports(tree, check_cancelled):
    result = {}
    for node in tree.body:
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            continue
        for alias in node.names:
            check_cancelled()
            if alias.name == "*" or len(result) >= MAX_IMPORTS:
                return None
            name = alias.asname or alias.name.partition(".")[0]
            result[name] = alias.lineno
    return result


@dataclass(eq=False, slots=True)
class _Scope:
    parent: "_Scope | None" = None
    is_class: bool = False
    bound: set = field(default_factory=set)


_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_SCOPED = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef, *_COMPREHENSIONS)


def _runtime_nodes(tree, check_cancelled):
    """Track lexical bindings, skipping annotations and positive type-checking guards."""
    pending = [(tree, _Scope(), None)]
    for index in range(MAX_NODES):
        if not pending:
            return
        if index % 128 == 0:
            check_cancelled()
        node, scope, outer = pending.pop()
        yield node, scope
        inner = scope
        if isinstance(node, _SCOPED):
            # A method does not close over the class namespace.
            inner = _Scope(scope.parent if scope.is_class else scope, isinstance(node, ast.ClassDef))
        for field, child in ast.iter_fields(node):
            if field in ("annotation", "returns", "type_params"):
                continue
            if isinstance(node, ast.If) and field == "body":
                test = node.test
                if ((isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or
                        (isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")):
                    continue
            local = inner if field in ("args", "body") or isinstance(node, _COMPREHENSIONS) else scope
            # Parameter defaults and the first iterable run in the enclosing scope.
            if outer is not None and field in ("defaults", "kw_defaults", "iter"):
                local = outer
            if isinstance(child, ast.AST):
                pending.append((child, local, scope if isinstance(child, ast.arguments) else None))
            elif isinstance(child, list):
                if len(pending) + len(child) > MAX_NODES:
                    raise ValueError("analysis limit")
                pending.extend((item, local, scope if field == "generators" and i == 0 else None)
                               for i, item in enumerate(child) if isinstance(item, ast.AST))
    if pending:
        raise ValueError("analysis limit")


def _binding(node):
    if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
        return node.id
    if isinstance(node, ast.alias):
        return node.asname or node.name.partition(".")[0]
    if isinstance(node, ast.arg):
        return node.arg
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler,
                         ast.MatchStar, ast.MatchAs)):
        return node.name
    if isinstance(node, ast.MatchMapping):
        return node.rest
    return None


def removed_imports(previous, tree, check_cancelled):
    if not previous:
        return []
    current = module_imports(tree, check_cancelled)
    if current is None:
        return []
    missing = previous.keys() - current.keys() - vars(builtins).keys()
    if not missing:
        return []
    loads = []
    for node, scope in _runtime_nodes(tree, check_cancelled):
        binding = _binding(node)
        if binding in missing:
            scope.bound.add(binding)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in missing:
            loads.append((node.id, node.lineno, scope))
    # Resolve after visiting all statements: a later assignment can make a name local.
    uses = {}
    work = 0
    for name, line, scope in loads:
        while scope is not None:
            work += 1
            if work > MAX_NODES:
                return []
            if work % 128 == 0:
                check_cancelled()
            if name in scope.bound:
                break
            scope = scope.parent
        else:
            uses[name] = min(uses.get(name, line), line)
    return [{"kind": "import", "change": "removed", "before_line": previous[name],
             "line": uses[name], "risks": ["still_referenced"]} for name in previous if name in uses]
