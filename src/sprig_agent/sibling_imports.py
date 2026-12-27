"""Find one missed Python sibling import in the latest retained edit batch.

No workspace search, imports or execution. Only coordinates leave the local
analysis. The proposed statement goes exclusively to a user-reviewed diff.
"""

import ast
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .changes import ChangeError, unpack
from .edit_batch import digest
from .python_imports import MAX_IMPORTS, References, _binding, _runtime_nodes
from .syntax import MAX_NODES


@dataclass(frozen=True)
class _Facts:
    bound: set
    public: dict
    unbound: dict
    imports: dict


def _facts(tree, text, check):
    refs = References.collect(tree, check)
    if refs is None or refs.unbound is None:
        raise ValueError
    bound, repeated = set(), set()
    for node, scope in _runtime_nodes(tree, check):
        if scope.parent is not None:
            continue
        name = _binding(node)
        if name:
            if name in bound:
                repeated.add(name)
            bound.add(name)
    lines = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    public, imports = {}, {}
    header = True
    for i, node in enumerate(tree.body):
        if i % 128 == 0:
            check()
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            name = node.name
            if (name not in repeated and not name.startswith("_") and name.isascii()
                    and len(name) <= 128 and not node.decorator_list):
                public[name] = node.lineno
        if i == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if not isinstance(node, (ast.ImportFrom, ast.Import)):
            header = False
        if not (header and isinstance(node, ast.ImportFrom) and node.level == 1
                and node.module and node.module.isidentifier() and len(node.names) == 1):
            continue
        alias = node.names[0]
        if alias.asname is None and lines[node.lineno - 1] == f"from .{node.module} import {alias.name}":
            imports[node.module, alias.name] = node.lineno
    return _Facts(bound, public, refs.unbound, imports)


def _inspect(tools, raw):
    text = tools._decode(raw)
    if any(secret in text for secret in tools.config.secrets):
        raise ChangeError("repair unavailable for protected content")
    found = []
    try:
        tools.index.syntax.diagnostics(text, "python", tools._check_cancelled,
            on_python=lambda tree: found.append(_facts(tree, text, tools._check_cancelled)))
    except (MemoryError, RecursionError, ValueError):
        pass
    if not found:
        raise ChangeError("could not compare Python sources in the latest batch")
    return found[0]


@dataclass(frozen=True)
class ImportPlan:
    records: list = field(repr=False)
    revisions: dict = field(repr=False)
    caller: str
    source: str
    call_line: int
    column: int
    definition_line: int
    anchor: int
    before_anchor: bool
    statement: str = field(repr=False)

    def edits(self):
        start = self.anchor if self.before_anchor else self.anchor + 1
        return [{"start_line": start, "end_line": start - 1, "lines": [self.statement]}]

    def verify(self, tools):
        if _batch(tools) != (self.records, self.revisions):
            raise ChangeError("repair batch changed; request a new diff")
        for row in self.records:
            tools._check_cancelled()
            path = row["path"]
            tools._parts(path)
            with tools._parent(path) as (fd, name):
                raw, info = tools._snapshot(fd, name)
                if tools._revision(info) != self.revisions[path] or raw != unpack(row["after"]):
                    raise ChangeError("file changed outside the recorded batch; repair blocked")
                tools._decode(raw)


def _batch(tools):
    tools._require_tool("read_file")
    state = tools.history.state
    if state["cursor"] != len(state["records"]):
        raise ChangeError("repair would discard redo history; review /changes first")
    _, records = tools.history.plan_batch("undo")
    if len(records) < 2 or any(row.get("origin") or row.get("reverts") or row["after"] is None
                               or state["anchors"][row["path"]] is None
                               for row in records):
        raise ChangeError("repair needs a retained multi-file edit batch")
    return records, {row["path"]: tuple(state["anchors"][row["path"]]) for row in records}


def propose(tools, receipt=None):
    """Pair a newly unbound call with a new public definition and a known import."""
    records, revisions = _batch(tools)
    if receipt is not None:
        # Never inspect an unrelated backup or look past an elided receipt.
        changed = [(row.get("path"), row.get("sha256")) for row in receipt.get("files", ()) if row.get("changed")]
        expected = [(row["path"], digest(unpack(row["after"]))) for row in reversed(records)]
        if receipt.get("batch_id") != records[0]["batch"]["id"] or changed != expected:
            return
    definitions, calls = {}, []
    for row in records:
        tools._check_cancelled()
        path = row["path"]
        tools._parts(path)
        file = PurePosixPath(path)
        if file.suffix != ".py":
            continue
        old = _inspect(tools, unpack(row["before"]) or b"")
        new = _inspect(tools, unpack(row["after"]))
        if (file.stem != "__init__" and file.stem.isidentifier() and file.stem.isascii()
                and len(file.stem) <= 128):
            for name, line in new.public.items():
                if name not in old.bound:
                    key = file.parent, name
                    definitions[key] = None if key in definitions else (path, file.stem, line)
        if not row["before"]:
            continue
        anchors = {}
        for key, line in new.imports.items():
            if key in old.imports:
                anchors.setdefault(key[0], []).append((line, key[1]))
        for name, (line, column, called) in new.unbound.items():
            if called and name not in old.unbound and name not in old.bound:
                calls.append((file.parent, name, path, line, column, anchors))
        if len(definitions) > MAX_NODES or len(calls) > MAX_IMPORTS:
            return
    candidate = None
    for parent, name, path, line, column, anchors in calls:
        tools._check_cancelled()
        match = definitions.get((parent, name))
        if not match:
            continue
        source, module, definition_line = match
        group = anchors.get(module)
        if not group or group[-1][0] >= line or path == source:
            continue
        if candidate is not None:
            return
        # Preserve an existing contiguous, alphabetically sorted group.
        anchor, before_anchor = group[-1][0], False
        if all(n == prev + 1 and a < b for (prev, a), (n, b) in zip(group, group[1:])):
            before_anchor = name < group[0][1]
            anchor = next((n for n, imported in reversed(group) if imported < name), group[0][0])
        statement = f"from .{module} import {name}"
        if any(secret in statement for secret in tools.config.secrets):
            return
        candidate = ImportPlan(records, revisions, path, source, line, column, definition_line,
                               anchor, before_anchor, statement)
    return candidate


def annotate(tools, receipt, reviews):
    """Correlate only a complete successful patch with its transient review."""
    if (receipt.get("approved") is not True or receipt.get("changed_files", 0) < 2
            or receipt.get("files_omitted") or "error" in receipt or not receipt.get("batch_id")
            or any(receipt.get(key) for key in ("partial", "cancelled", "outcome", "skipped", "interrupted"))
            or not any(item["change"] == "unresolved" and item["kind"] == "call"
                       for _, _, review in reviews for item in review["changes"])):
        return reviews
    hint = propose(tools, receipt)
    if not hint:
        return reviews
    number = next(row["file"] for row in receipt["files"] if row.get("path") == hint.source)
    result = []
    for path, sha, review in reviews:
        if path == hint.caller:
            items = []
            for item in review["changes"]:
                if (item["change"] == "unresolved" and item["kind"] == "call"
                        and item["line"] == hint.call_line and item["column"] == hint.column):
                    item = {**item, "sibling_import": {"file": number, "definition_line": hint.definition_line,
                                                       "related_import_line": hint.anchor}}
                    review = {**review, "review": review["review"] +
                              " Compare the new definition in the numbered patch file with the caller's existing "
                              "relative import. Check whether the call needs the same import pattern."}
                items.append(item)
            review = {**review, "changes": items}
        result.append((path, sha, review))
    return result
