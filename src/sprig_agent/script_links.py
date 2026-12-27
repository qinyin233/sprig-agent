"""Conservative ECMAScript import hints for task maps. No filesystem resolution."""

from collections import defaultdict
from hashlib import sha256
from itertools import chain
import re

from .imported_calls import MAX_CALL_LINKS, MAX_IMPORTS, MAX_LABEL

LANGUAGES = frozenset({"javascript", "typescript", "tsx"})
MAX_DEPTH = 32
MAX_REEXPORTS = 4
_EXPORT = -1
_BINDING_FIELDS = {
    "variable_declarator": "name", "function_declaration": "name", "function_expression": "name",
    "generator_function": "name", "generator_function_declaration": "name", "class_declaration": "name",
    "class": "name", "class_expression": "name", "abstract_class_declaration": "name",
    "enum_declaration": "name", "assignment_expression": "left", "augmented_assignment_expression": "left",
    "assignment_pattern": "left", "for_in_statement": "left", "update_expression": "argument",
    "catch_clause": "parameter", "arrow_function": "parameter", "required_parameter": "pattern",
    "optional_parameter": "pattern", "pair_pattern": "value",
}
_IDENTIFIER = {"identifier", "type_identifier", "shorthand_property_identifier_pattern"}


def _token(path):
    # Cache only an opaque module key. Rebind it to this scan's files on each request.
    return sha256(path.encode("utf-8")).hexdigest()


def _relative(source, raw):
    if source is None or source.type != "string" or source.end_byte - source.start_byte > MAX_LABEL + 2:
        return None
    path = raw[source.start_byte + 1:source.end_byte - 1].decode("utf-8")
    if not path.startswith(("./", "../")):
        return None
    parts = path.split("/")
    parents = 0
    while parts and parts[0] in (".", ".."):
        parents += int(parts.pop(0) == "..")
    if not parts or len(parts) > MAX_DEPTH or parents > MAX_DEPTH:
        return None
    if any(p in (".", "..") or not re.fullmatch(r"[\w.$@+-]+", p) for p in parts):
        return None
    return parents, _token("/".join(parts))


def _has(node, kind):
    return any(child.type == kind for child in node.children)


class ScriptLinks:
    """Observe declarations and shadowing during the existing call walk."""

    def __init__(self, root, raw, check):
        self.raw = raw
        self.check = check
        self.bindings = {}
        self.aliases = {}
        self.exports = {}
        self.blocked = set()
        self.components = set()
        self.remaining = MAX_IMPORTS * 2
        for node in root.named_children:
            check()
            if node.type == "import_statement" and not _has(node, "type"):
                self._imports(node)
            elif node.type == "export_statement" and not _has(node, "type"):
                self._exports(node)
            if self.remaining < 0:
                self.bindings.clear()
                self.exports.clear()
                return

    def _name(self, node):
        if (node is None or node.end_byte - node.start_byte > MAX_LABEL
                or node.type not in _IDENTIFIER and node.type != "property_identifier"):
            return ""
        text = self.raw[node.start_byte:node.end_byte].decode("utf-8")
        return text if text.replace("$", "_").isidentifier() else ""

    def _imports(self, node):
        source = _relative(node.child_by_field_name("source"), self.raw)

        def bind(name, original):
            self.remaining -= 1
            if not name or name in self.bindings or not source or not original:
                self.blocked.add(name)
            else:
                self.bindings[name] = (*source, original)
                if original not in ("default", "*", name):
                    self.aliases[name] = [original, node.start_point.row + 1,
                                          node.end_point.row + 1, node.end_point.column]

        for clause in node.named_children:
            if clause.type != "import_clause":
                continue
            for item in clause.named_children:
                if item.type == "identifier":
                    bind(self._name(item), "default")
                elif item.type == "namespace_import":
                    for part in item.named_children:
                        if part.type == "identifier":
                            bind(self._name(part), "*")
                elif item.type == "named_imports":
                    for spec in item.named_children:
                        self.check()
                        if self.remaining < 0:
                            return
                        if spec.type == "import_specifier" and not _has(spec, "type"):
                            original = self._name(spec.child_by_field_name("name"))
                            alias = spec.child_by_field_name("alias")
                            bind(self._name(alias) if alias else original, original)

    def _exports(self, node):
        external = node.child_by_field_name("source")
        source = _relative(external, self.raw)
        if external is not None and not source:
            return

        def expose(name, alias=None):
            self.remaining -= 1
            key = name if alias is None else alias
            if key:
                self.exports[key] = (source, name) if key not in self.exports else (None, "")

        declaration = node.child_by_field_name("declaration")
        if declaration is not None:
            if declaration.type in {"lexical_declaration", "variable_declaration"}:
                for item in declaration.named_children:
                    self.check()
                    if self.remaining < 0:
                        return
                    if item.type == "variable_declarator":
                        expose(self._name(item.child_by_field_name("name")))
            elif declaration.type in {"function_declaration", "generator_function_declaration", "class_declaration"}:
                expose(self._name(declaration.child_by_field_name("name")), "default" if _has(node, "default") else None)
        elif _has(node, "default"):
            expose(self._name(node.child_by_field_name("value")), "default")
        else:
            for clause in node.named_children:
                if clause.type == "export_clause":
                    for spec in clause.named_children:
                        self.check()
                        if self.remaining < 0:
                            return
                        if spec.type == "export_specifier" and not _has(spec, "type"):
                            alias = spec.child_by_field_name("alias")
                            expose(self._name(spec.child_by_field_name("name")), self._name(alias) if alias else None)

    def observe(self, node):
        if not self.bindings:
            return
        if node.type in {"with_statement", "import_alias"}:
            self.bindings.clear()
        if node.type in {"jsx_opening_element", "jsx_self_closing_element"}:
            tag = node.child_by_field_name("name")
            if tag is not None and tag.type == "member_expression":
                local = self._name(tag.child_by_field_name("object"))
                member = self._name(tag.child_by_field_name("property"))
                if local in self.bindings and member:
                    self.components.add(local + "." + member)
            else:
                name = self._name(tag)
                if name in self.bindings and not ("a" <= name[0] <= "z"):
                    self.components.add(name)
            if len(self.components) > MAX_CALL_LINKS:
                self.bindings.clear()
            return
        if node.type not in _IDENTIFIER:
            return
        parent = node.parent
        field = _BINDING_FIELDS.get(parent.type)
        if ((field and parent.child_by_field_name(field) == node)
                or parent.type in {"formal_parameters", "object_pattern", "array_pattern", "rest_pattern"}):
            name = self._name(node)
            if not name:
                self.bindings.clear()
            elif name in self.bindings:
                # Conservative across scopes. Missing a hint costs less than a spurious vote.
                self.blocked.add(name)

    def links(self, calls):
        # Cache rows as (parent count, opaque module key, source name, export name).
        # A missing export name identifies a use. _EXPORT denotes a local declaration.
        result = []
        for key, (source, name) in self.exports.items():
            if not name:
                continue
            if source:
                result.append((*source, name, key))
            elif name in self.bindings:
                if name not in self.blocked:
                    result.append((*self.bindings[name], key))
            elif name not in self.blocked:
                result.append((_EXPORT, "", name, key))
        uses = set()
        targets = (call.get("target", call["name"]) for call in calls if not call.get("receiver_unresolved"))
        for target in chain(targets, self.components):
            self.check()
            local, dot, member = target.partition(".")
            if local in self.blocked or local not in self.bindings:
                continue
            parents, module, original = self.bindings[local]
            if bool(dot) != (original == "*") or "." in member or len(member) > MAX_LABEL:
                continue
            uses.add((parents, module, member or original, ""))
            if len(uses) > MAX_CALL_LINKS:
                return result
        return result + sorted(uses)


def _variants(path):
    stem, _, extension = path.rpartition(".")
    yield path
    yield stem
    if stem.endswith("/index"):
        yield stem[:-6]
    emitted = {"ts": "js", "tsx": "js", "mts": "mjs", "cts": "cjs"}.get(extension)
    if emitted and not stem.endswith(".d"):
        yield stem + "." + emitted


def references(paths, links, check):
    """Match known exports against literal relative imports in this scan only."""
    exports, wanted = {}, set()
    uses = defaultdict(set)
    for caller in paths:
        check()
        folder = tuple(caller.split("/")[:-1])
        for up, token, name, public in links.get(caller, ()):
            if up == _EXPORT:
                exports[caller, public] = None, name
            elif up <= len(folder):
                key = folder[:len(folder) - up], token
                wanted.add(key)
                if public:
                    exports[caller, public] = key, name
                else:
                    uses[key, name].add(caller)
    if not uses:
        return
    modules = {}
    prefixes = {prefix for prefix, _ in wanted}
    for path in paths:
        check()
        for variant in _variants(path):
            parts = tuple(variant.split("/"))
            for n in range(max(0, len(parts) - MAX_DEPTH), len(parts)):
                prefix = parts[:n]
                if prefix not in prefixes:
                    continue
                key = prefix, _token("/".join(parts[n:]))
                if key in wanted:
                    modules[key] = None if key in modules else path
    for (key, symbol), callers in uses.items():
        check()
        # Named re-exports only. A loop or an ambiguous/missing target loses its vote.
        for _ in range(MAX_REEXPORTS + 1):
            target = modules.get(key)
            binding = exports.get((target, symbol))
            if not binding:
                break
            key, symbol = binding
            if key is None:
                for caller in callers:
                    if target != caller:
                        yield caller, target, symbol
                break
