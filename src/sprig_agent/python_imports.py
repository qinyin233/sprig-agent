"""Bounded comparison of Python runtime references before and after an edit."""
import ast
import builtins
from dataclasses import dataclass, field

from .syntax import MAX_NODES


MAX_IMPORTS = 512
_IMPLICIT = frozenset({"__file__", "__class__", "__annotations__", "__cached__", "__path__",
                       "__builtins__", "__package__", "__loader__", "__spec__"})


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
    comprehension: bool = False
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
            inner = _Scope(scope.parent if scope.is_class else scope, isinstance(node, ast.ClassDef),
                           isinstance(node, _COMPREHENSIONS))
            inner.bound.update(parameter.name for parameter in getattr(node, "type_params", ()))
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


def _unbound(tree, check_cancelled):
    """One use per name. Keep neither syntax trees nor scope objects in the result."""
    loads = []
    calls = set()
    for node, scope in _runtime_nodes(tree, check_cancelled):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            calls.add(node.func)
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            # The target may be bound dynamically outside this function.
            # Suppress it only in this scope, never for unrelated functions.
            scope.bound.update(node.names)
        if isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
            # In a comprehension the assignment binds in its enclosing scope.
            owner = scope
            while owner.comprehension and owner.parent is not None:
                owner = owner.parent
            owner.bound.add(node.target.id)
        binding = _binding(node)
        if binding:
            scope.bound.add(binding)
        if (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
                and node.id not in vars(builtins) and node.id not in _IMPLICIT):
            loads.append((node.id, (node.lineno, node.col_offset + 1, node in calls), scope))
    # Resolve after visiting all statements: a later assignment can make a name local.
    uses = {}
    work = 0
    for name, position, scope in loads:
        while scope is not None:
            work += 1
            if work > MAX_NODES:
                raise ValueError("analysis limit")
            if work % 128 == 0:
                check_cancelled()
            if name in scope.bound:
                break
            scope = scope.parent
        else:
            uses[name] = min(uses.get(name, position), position)
    return uses


@dataclass(frozen=True)
class References:
    imports: dict
    unbound: dict | None

    @classmethod
    def collect(cls, tree, check_cancelled):
        imports = module_imports(tree, check_cancelled)
        if imports is None:
            return None  # Wildcard imports or too many aliases.
        try:
            return cls(imports, _unbound(tree, check_cancelled))
        except ValueError:
            # A large body need not invalidate a separate signature review.
            return cls(imports, None)


def changed_references(before, after, check_cancelled):
    if before is None or after is None or after.unbound is None:
        return [], []
    removed, unresolved = [], []
    for name, line in before.imports.items():
        check_cancelled()
        if name in after.unbound and name not in after.imports:
            removed.append({"kind": "import", "change": "removed", "before_line": line,
                            "line": after.unbound[name][0], "risks": ["still_referenced"]})
    if before.unbound is not None:
        for name, (line, column, called) in after.unbound.items():
            check_cancelled()
            if name in before.unbound or name in before.imports:
                continue
            unresolved.append({"kind": "call" if called else "name", "change": "unresolved",
                               "line": line, "column": column, "risks": ["possible_name_error"]})
        unresolved.sort(key=lambda row: (row["line"], row["column"]))
    return removed, unresolved
