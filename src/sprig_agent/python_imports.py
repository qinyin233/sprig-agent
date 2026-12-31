"""Bounded comparison of Python runtime references before and after an edit."""
import ast
import builtins
from dataclasses import dataclass, field
from hashlib import sha256

from .syntax import MAX_NODES


MAX_IMPORTS = 512
_IMPLICIT = frozenset({"__file__", "__class__", "__annotations__", "__cached__", "__path__",
                       "__builtins__", "__package__", "__loader__", "__spec__"})


def _module_imports(tree, check_cancelled):
    """An explicit same-name alias can publish a binding with no internal uses."""
    result, exports, duplicates, block = {}, {}, {}, {}
    total = 0
    for node in tree.body:
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            block.clear()
            continue
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            block.clear()
            continue
        source = (node.level, node.module) if isinstance(node, ast.ImportFrom) else None
        for alias in node.names:
            check_cancelled()
            total += 1
            if alias.name == "*" or total > MAX_IMPORTS:
                return None
            name = alias.asname or alias.name.partition(".")[0]
            identity = source, alias.name, name
            if identity in block:
                duplicates.setdefault(identity, []).append((block[identity], alias.lineno))
            else:
                block[identity] = alias.lineno
            if name in result:
                exports.pop(name, None)
            elif alias.name == alias.asname and not name.startswith("_"):
                exports[name] = alias.lineno
            result[name] = alias.lineno
    return result, exports, duplicates


@dataclass(eq=False, slots=True)
class _Scope:
    parent: "_Scope | None" = None
    is_class: bool = False
    comprehension: bool = False
    bound: set = field(default_factory=set)


_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_SCOPED = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef, *_COMPREHENSIONS)


def _runtime_nodes(tree, check_cancelled, module=None):
    """Track lexical bindings, skipping annotations and positive type-checking guards."""
    pending = [(tree, module if module is not None else _Scope(), None)]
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
    module = _Scope()
    for node, scope in _runtime_nodes(tree, check_cancelled, module):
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
    return uses, module.bound


def _lazy_exports(tree, bindings, imports, check_cancelled):
    """Recognize only a short list of literal cases ending in raise AttributeError."""
    if "__getattr__" not in bindings:
        return frozenset()
    definitions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "__getattr__"]
    if "__getattr__" in imports or len(definitions) != 1:
        return None
    func, = definitions
    args = func.args
    positional = args.posonlyargs + args.args
    if (func.decorator_list or len(positional) != 1 or args.vararg or args.kwarg or args.kwonlyargs
            or len(func.body) > 64):
        return None
    name = positional[0].arg
    end = func.body[-1]
    if (not isinstance(end, ast.Raise) or not isinstance(end.exc, ast.Call)
            or not isinstance(end.exc.func, ast.Name) or end.exc.func.id != "AttributeError"
            or len(end.exc.args) != 1 or not isinstance(end.exc.args[0], ast.Name) or end.exc.args[0].id != name):
        return None
    cases = set()
    for row in func.body[:-1]:
        check_cancelled()
        if isinstance(row, (ast.Import, ast.ImportFrom)):
            if any(alias.name == "*" or _binding(alias) == name for alias in row.names):
                return None
            continue
        if not isinstance(row, ast.If) or row.orelse:
            return None
        test = row.test
        if (not isinstance(test, ast.Compare) or not isinstance(test.left, ast.Name) or test.left.id != name
                or len(test.ops) != 1 or not isinstance(test.ops[0], ast.Eq)
                or not isinstance(test.comparators[0], ast.Constant) or not isinstance(test.comparators[0].value, str)):
            return None
        cases.add(test.comparators[0].value)
    return frozenset(cases)


@dataclass(frozen=True)
class References:
    imports: dict
    unbound: dict | None
    bindings: set = field(default_factory=set)
    exports: dict = field(default_factory=dict)
    duplicates: dict = field(default_factory=dict)
    lazy: frozenset | None = frozenset()

    @classmethod
    def collect(cls, tree, check_cancelled):
        collected = _module_imports(tree, check_cancelled)
        if collected is None:
            return None  # Wildcard imports or too many aliases.
        imports, exports, duplicates = collected
        try:
            uses, bindings = _unbound(tree, check_cancelled)
            lazy = _lazy_exports(tree, bindings, imports, check_cancelled)
            return cls(imports, uses, bindings, exports, duplicates, lazy)
        except ValueError:
            # A large body need not invalidate a separate signature review.
            return cls(imports, None)


def _documented_methods(tree, check_cancelled):
    """Find unique class docstrings and matching stray strings before duplicate methods."""
    headers, overrides = {}, {}
    remaining = MAX_NODES
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        methods = {}
        for index, member in enumerate(node.body):
            if remaining % 128 == 0:
                check_cancelled()
            remaining -= 1
            if remaining < 0 or len(methods) > MAX_IMPORTS or len(headers) + len(overrides) > MAX_IMPORTS:
                return {}, {}
            if not isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            prior = methods.get(member.name)
            methods[member.name] = member.lineno if not member.decorator_list else None
            if member.decorator_list or not index or (index != 1 and prior is None):
                continue
            previous = node.body[index - 1]
            if not isinstance(previous, ast.Expr) or not isinstance(previous.value, ast.Constant):
                continue
            doc = previous.value.value
            if not isinstance(doc, str) or not doc:
                continue
            key = (sha256(doc.encode("utf-8", "surrogatepass")).digest(), type(member), member.name)
            if index == 1:
                headers[key] = None if key in headers else (node.name, node.lineno)
            elif prior is not None:
                overrides[key] = (prior, member.lineno)
    return headers, overrides


class BindingGuard:
    """Observe the two parses without keeping syntax trees or exposing names."""

    def __init__(self, check_cancelled):
        self.check = check_cancelled
        self.first = True
        self.declared = {}
        self.issue = None
        self.receivers = None
        self.documented = {}

    def inspect(self, tree):
        from .python_api import declarations
        self.observe(tree, References.collect(tree, self.check))
        self.check_calls(tree, declarations(tree, self.check))

    def check_calls(self, tree, declarations):
        if self.issue is not None:
            return
        from .python_receivers import introduced, mistakes
        current = mistakes(tree, declarations, self.check)
        self.issue = introduced(self.receivers, current)
        self.receivers = current

    def observe(self, tree, references):
        before, self.first = self.first, False
        if references is None or references.unbound is None:
            return  # Inconclusive, for example a wildcard import.
        if not before:
            for name, (kind, old_line) in self.declared.items():
                self.check()
                if name in references.unbound and name not in references.bindings:
                    self.issue = {"binding": kind, "before_line": old_line, "line": references.unbound[name][0]}
                    return
            # Dropping just the class header can leave syntactically valid
            # methods in the preceding class even with no local references.
            if self.documented:
                headers, overrides = _documented_methods(tree, self.check)
                for key, (prior, line) in overrides.items():
                    origin = self.documented.get(key)
                    if origin and key not in headers and origin[0] not in references.bindings:
                        self.issue = {"binding": "class", "issue": "orphaned_class_body",
                                      "before_line": origin[1], "declaration_line": prior, "line": line}
                        return
            return
        declared = {name: ("import", line) for name, line in references.imports.items()}
        for node in tree.body:
            self.check()
            if isinstance(node, ast.ClassDef):
                declared[node.name] = "class", node.lineno
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                declared[node.name] = "function", node.lineno
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        declared[target.id] = "value", node.lineno
            elif isinstance(node, ast.AnnAssign) and node.value is not None and isinstance(node.target, ast.Name):
                declared[node.target.id] = "value", node.lineno
            if len(declared) > MAX_IMPORTS:
                return
        self.declared = declared
        if any(kind == "class" for kind, _ in declared.values()):
            headers, overrides = _documented_methods(tree, self.check)
            self.documented = {key: origin for key, origin in headers.items() if origin and key not in overrides}


def changed_references(before, after, check_cancelled):
    if before is None or after is None or after.unbound is None:
        return [], []
    removed, unresolved = [], []
    for name, line in before.imports.items():
        check_cancelled()
        if name in after.unbound and name not in after.imports:
            removed.append({"kind": "import", "change": "removed", "before_line": line,
                            "line": after.unbound[name][0], "risks": ["still_referenced"]})
        elif name in before.exports and name not in after.bindings and after.lazy is not None and name not in after.lazy:
            removed.append({"kind": "import", "change": "reexport_removed", "before_line": line,
                            "risks": ["public_binding_lost"]})
    if before.unbound is not None:
        for name, (line, column, called) in after.unbound.items():
            check_cancelled()
            if name in before.unbound or name in before.imports:
                continue
            unresolved.append({"kind": "call" if called else "name", "change": "unresolved",
                               "line": line, "column": column, "risks": ["possible_name_error"]})
        unresolved.sort(key=lambda row: (row["line"], row["column"]))
    return removed, unresolved


def duplicate_imports(before, after, check_cancelled):
    if before is None or after is None or before.unbound is None or after.unbound is None:
        return []
    repeated = []
    for identity, pairs in after.duplicates.items():
        check_cancelled()
        previous = len(before.duplicates.get(identity, ()))
        for first, current in pairs[previous:]:
            repeated.append({"kind": "binding", "change": "duplicate_import",
                             "line": current, "other_line": first})
    return sorted(repeated, key=lambda row: row["line"])
