"""Preflight file edits and review one complete proposal per pinned target."""

from contextlib import contextmanager, nullcontext
import copy
from dataclasses import dataclass, field, replace
import hashlib
import os
from pathlib import PurePosixPath
import uuid

from .edit_match import with_edit_failure


MAX_BATCH_FILES = 16


def path_key(parts):
    return tuple(part.casefold() if os.name == "nt" else part for part in parts)


def digest(raw):
    return hashlib.sha256(raw).hexdigest() if raw is not None else None


def deferred_result(destination):
    return {"changed": False, "deferred_to_call": destination,
            "note": "No write yet. See that call for the combined edit result."}


def _locate_fragment(result, group, lengths, requests):
    """Translate a joined edit ordinal back to the model's original call."""
    position = result.get("edit_failure", {}).get("position")
    if not position:
        return
    key = "edit" if "edit" in position else "nearest_edit"
    ordinal = position[key]
    for index in group:
        if ordinal <= lengths[index]:
            if "patch" in requests[index][1]:
                del position[key]
                key = key.replace("edit", "hunk")
            position.update(call=index + 1, **{key: ordinal})
            return
        ordinal -= lengths[index]


@dataclass(frozen=True)
class EditPreview:
    path: str
    parts: tuple
    revision: tuple | None
    before: str | None
    after: str
    rules: dict | None
    line_edits: list | None = field(default=None, repr=False)
    calls: tuple = ()


def _line_groups(requests):
    paths = {}
    for index, (_, arguments, _) in enumerate(requests):
        if isinstance(arguments, dict) and isinstance(arguments.get("path"), str):
            key = path_key(PurePosixPath(arguments["path"]).parts)
            paths.setdefault(key, []).append(index)
    repeated = [indices for indices in paths.values() if len(indices) > 1]
    # Text replacements may depend on preceding writes. Never simulate their
    # intermediate files or treat a new read_id as permission to rebase.
    if any(requests[i][0] != "edit_lines" for group in repeated for i in group):
        return None
    return {i: group for group in repeated for i in group}


class EditBatch:
    def __init__(self, previews, guard=None, *, requests=(), groups=None, combined=None):
        self.pending = {path_key(item.parts): item for item in previews}
        self.groups = groups
        self.combined = combined
        self.order = iter(enumerate(copy.deepcopy(requests))) if groups else None
        self.identity = uuid.uuid4().hex
        self.failed = False
        self.completed = 0
        self.syntax_errors = {}
        self.guard = guard or (lambda: None)

    def route(self, name, arguments):
        """Defer earlier calls so steering can still cancel the whole file."""
        if self.order is None:
            return arguments, None
        index, expected = next(self.order, (None, None))
        if expected != (name, arguments, None):
            raise ValueError("calls changed after edit batch preflight; request a fresh batch")
        group = self.groups.get(index)
        if group is None:
            return arguments, None
        if index != group[-1]:
            return None, deferred_result(group[-1] + 1)
        return self.combined[index], None

    def backup_label(self):
        return {"id": self.identity, "index": self.completed + 1}

    def stopped_result(self):
        return {"error": "Edit batch stopped after an error, refusal or uncertain outcome; "
                         "inspect earlier tool results before proposing further edits.",
                "skipped": True, "changed": False, "batch_writes_completed": self.completed}

    def check_source(self, tools, parts, raw, info):
        self.guard()
        expected = self.pending.get(path_key(parts))
        if (expected is None or expected.revision != tools._revision(info)
                or expected.before != digest(raw)):
            raise ValueError("file changed after edit batch preflight; request a fresh batch")

    def check_proposal(self, parts, after):
        item = self.pending[path_key(parts)]
        if item.after != digest(after):
            raise ValueError("proposal changed after edit batch preflight; request a fresh batch")
        return item.calls

    def check_pending(self, tools):
        self.guard()
        # Reopen and revalidate every remaining target after EACH approval. This
        # catches changes in a later file before committing the current file.
        # External writers can still race; this is not a cross-file transaction.
        for item in self.pending.values():
            tools._check_cancelled()
            tools._parts(item.path)
            tools.instructions.recheck_action(item.parts[:-1], item.rules)
            with tools._parent(item.path) as (fd, name):
                raw, info = tools._snapshot(fd, name)
                tools._decode(raw or b"")
                if item.revision != tools._revision(info) or item.before != digest(raw):
                    raise ValueError("file changed after edit batch preflight; request a fresh batch")

    def finish(self, arguments, result):
        if ("error" in result or result.get("approved") is False
                or any(result.get(flag) for flag in ("outcome", "skipped", "cancelled", "interrupted"))):
            self.failed = True
        else:
            self.pending.pop(path_key(PurePosixPath(arguments["path"]).parts), None)
            if result.get("approved") is True and result.get("changed") is True:
                self.completed += 1


@contextmanager
def preflight(tools, requests, guard=None, *, model_action=True):
    """Yield per-call failures or None; requests contain (name, arguments, error)."""
    if len(requests) > MAX_BATCH_FILES:
        raise ValueError(f"edit batch exceeds {MAX_BATCH_FILES} tool calls")
    if (len(requests) < 2 and guard is None) or any(name not in {"edit_file", "edit_lines"} for name, _, _ in requests):
        yield None
        return
    groups = _line_groups(requests)
    if groups is None:
        yield None
        return
    if tools._edit_preview or tools._edit_batch is not None:
        raise RuntimeError("nested edit batch")
    previews, combined, lengths, failure = [], {}, {}, None
    tools._edit_preview = "file"
    try:
        with (tools.instructions.model_action() if model_action else nullcontext()):
            for index, (name, arguments, error) in enumerate(requests):
                if guard is not None:
                    guard()
                tools._check_cancelled()
                group = groups.get(index)
                # A single fragment may be invalid until its siblings are joined.
                tools._edit_preview = "fragment" if group else "file"
                result = error if error is not None else tools.execute(name, arguments)
                if not isinstance(result, EditPreview):
                    failure = index, result
                    break
                if group:
                    # Validate each original call first, including its read_id,
                    # before checking the union for overlaps and aggregate limits.
                    joined = combined.setdefault(group[-1], {
                        "path": requests[group[-1]][1]["path"], "read_id": arguments["read_id"], "edits": []})
                    if arguments["read_id"] != joined["read_id"]:
                        failure = index, {"error": "Use one current read_id for all edits to a file.", "changed": False}
                        break
                    joined["edits"].extend(result.line_edits)
                    lengths[index] = len(result.line_edits)
                    if index != group[-1]:
                        continue
                    tools._edit_preview = "file"
                    result = tools.execute(name, joined)
                    if not isinstance(result, EditPreview):
                        _locate_fragment(result, group, lengths, requests)
                        failure = index, result
                        break
                    result = replace(result, calls=tuple(i + 1 for i in group))
                previews.append(replace(result, line_edits=None))
    finally:
        tools._edit_preview = False
    if failure is not None:
        index, result = failure
        skipped = {"error": f"Edit batch preflight failed at call {index + 1}; no batch writes executed. "
                            "Read the failure and propose a corrected batch.",
                   "skipped": True, "changed": False, "batch_writes_completed": 0}
        failed = dict(result, batch_preflight="failed", batch_writes_completed=0)
        if "edit_failure" in failed:
            detail = failed.pop("edit_failure")
            failed = with_edit_failure(tools.config, failed, detail)
        yield [failed if offset == index else dict(skipped) for offset in range(len(requests))]
        return
    tools._edit_batch = EditBatch(previews, guard, requests=requests, groups=groups, combined=combined)
    try:
        yield None
    finally:
        tools._edit_batch = None
