"""Syntactic Python import hints for equally relevant module-level declarations."""

import ast
from collections import defaultdict

MAX_IMPORTS = 128
MAX_CALL_LINKS = 128
MAX_LABEL = 256


class ImportedCalls:
    """Observe the existing AST walk. Ambiguous bindings lose their vote."""

    binders = frozenset((ast.arg, ast.alias, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                         ast.ExceptHandler, ast.MatchAs, ast.MatchStar, ast.MatchMapping))

    def __init__(self, tree, check):
        self.bindings = {}
        self.aliases = {}
        self.direct = set()
        self.blocked = set()
        self.calls = set()
        for pos, node in enumerate(tree.body):
            if pos % 128 == 0:
                check()
            if not isinstance(node, (ast.ImportFrom, ast.Import)):
                continue
            if len(node.names) + len(self.direct) > MAX_IMPORTS:
                self.bindings.clear()
                return
            for alias in node.names:
                if alias.name == "*":
                    self.bindings.clear()
                    return
                self.direct.add(alias)
                if isinstance(node, ast.ImportFrom):
                    key, level, module = alias.asname or alias.name, node.level, node.module or ""
                    name, prefix = alias.name, ()
                else:
                    key, level, module = alias.asname or alias.name.partition(".")[0], 0, alias.name
                    name, prefix = None, ()
                    if not alias.asname and len(module) <= MAX_LABEL:
                        prefix = tuple(module.split(".")[1:])
                if key in self.bindings or level > 32 or max(len(key), len(module), len(name or "")) > MAX_LABEL:
                    self.blocked.add(key)
                else:
                    self.bindings[key] = level, module, name, prefix
                    if (name and name != key and module != "__future__"
                            and node.end_lineno and node.end_col_offset is not None
                            and len(name.encode()) <= MAX_LABEL):
                        self.aliases[key] = [name, node.lineno, node.end_lineno, node.end_col_offset]

    def observe_binding(self, node, blocked=None):
        if not self.bindings:
            return
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                return
            key = node.id
        elif isinstance(node, ast.arg):
            key = node.arg
        elif isinstance(node, ast.alias):
            if node in self.direct:
                return
            if node.name == "*":
                self.bindings.clear()
                return
            key = node.asname or node.name.partition(".")[0]
        elif isinstance(node, ast.MatchMapping):
            key = node.rest
        elif type(node) in self.binders:
            key = node.name
        else:
            return
        if key in self.bindings:
            (self.blocked if blocked is None else blocked).add(key)

    def call(self, func):
        attrs = []
        while isinstance(func, ast.Attribute) and len(attrs) < 8:
            attrs.append(func.attr)
            func = func.value
        if not isinstance(func, ast.Name) or func.id not in self.bindings:
            return
        level, module, name, prefix = self.bindings[func.id]
        if attrs:
            if tuple(reversed(attrs[1:])) != prefix:
                return
            if name is not None:
                module = module + "." + name if module else name
            name = attrs[0]
        if not name or len(name) > MAX_LABEL or len(module) > MAX_LABEL:
            return
        self.calls.add((func.id, level, module, name))
        if len(self.calls) > MAX_CALL_LINKS:
            self.bindings.clear()

    def links(self):
        if not self.bindings:
            return []
        return sorted({(level, module, name) for key, level, module, name in self.calls if key not in self.blocked})


def _modules(paths, check):
    modules = {}
    for path in paths:
        check()
        parts = path.rsplit(".", 1)[0].split("/")
        if parts[-1] == "__init__":
            parts.pop()
        if not parts or not all(part.isidentifier() for part in parts):
            continue
        names = [tuple(parts)]
        if parts[0] == "src" and len(parts) > 1:
            names.append(tuple(parts[1:]))
        for name in names:
            modules[name] = None if name in modules else path
    return modules


def rank_imports(paths, links, anchors, check, *, additional=()):
    """Resolve against scan results only. Cache neither workspace paths nor task-specific edges."""
    modules = _modules(paths, check)
    references = defaultdict(set)
    neighbors = set()
    for caller in paths:
        parent = tuple(caller.split("/")[:-1])
        for level, module, name in links.get(caller, ()):
            check()
            if level > len(parent):
                continue
            prefix = parent[:len(parent) + 1 - level] if level else ()
            target = modules.get(prefix + (tuple(module.split(".")) if module else ()))
            if target and target != caller:
                references[target, name].add(caller)
    for caller, target, name in additional:
        references[target, name].add(caller)
    for (target, _), callers in references.items():
        check()
        if callers & anchors:
            neighbors.add(target)
    result = {}
    for key, callers in references.items():
        check()
        priority = 2 if callers & anchors else int(bool(callers & neighbors))
        result[key] = priority, len(callers)
    return result
