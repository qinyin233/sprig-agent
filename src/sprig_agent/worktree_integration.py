"""Preflight delivery of a linked checkout's committed changes."""

from contextlib import ExitStack
import hashlib
import os
from pathlib import PurePosixPath
import time

from .worktrees import COMMIT, WorktreeError, _GitDirectory, _safe_path

METADATA_LIMIT = 16 * 1024 * 1024
CONTENT_LIMIT = 128 * 1024 * 1024
ORDINARY_MODES = {"100644", "100755", "000000"}
OPERATION_MARKERS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_START", "rebase-merge", "rebase-apply", "sequencer")


def merge_preview(output, code, tools):
    tree, separator, suffix = output.partition("\0")
    if not separator or not COMMIT.fullmatch(tree) or (code == 0 and suffix):
        raise WorktreeError("Git could not produce an exact merge preview")
    paths = suffix.split("\0")
    if paths.pop() or len(paths) > 256:
        raise WorktreeError("Git conflict output is incomplete or exceeds the review limit")
    for path in paths:
        _reviewable_path(path, tools)
    return tree, paths


def _reviewable_path(path, tools):
    if not path or str(PurePosixPath(path)) != path or any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        raise WorktreeError("worktree integration requires ordinary file changes with reviewable paths")
    tools._parts(path)


def changed_paths(output, tools):
    if not output:
        return {}
    fields = output.split("\0")
    if fields.pop() or len(fields) % 2 or len(fields) > 512:
        raise WorktreeError("Git changed paths are incomplete or exceed the review limit")
    changes = {}
    for header, path in zip(fields[::2], fields[1::2]):
        columns = header.removeprefix(":").split()
        if (not header.startswith(":") or len(columns) != 5 or set(columns[:2]) - ORDINARY_MODES
                or not all(COMMIT.fullmatch(identity) for identity in columns[2:4])
                or columns[4] not in {"A", "M", "D"} or path in changes):
            raise WorktreeError("worktree integration requires ordinary file changes with reviewable paths")
        _reviewable_path(path, tools)
        changes[path] = (columns[4], columns[2])
    return changes


def _metadata(path, name):
    with ExitStack() as stack:
        directory = stack.enter_context(_GitDirectory(path))
        parts = PurePosixPath(name).parts
        try:
            for part in parts[:-1]:
                directory = stack.enter_context(directory.child(part))
            content = directory.read(parts[-1], METADATA_LIMIT)
        except FileNotFoundError:
            return None
        if len(content) > METADATA_LIMIT:
            raise WorktreeError("Git metadata exceeds the integration inspection limit")
        return content


def _head_state(root, gitdir, common, record):
    head = _metadata(gitdir, "HEAD")
    branch = record.get("branch")
    state = {(gitdir, "HEAD"): head}
    if gitdir != common:
        marker = _metadata(root, ".git")
        common_marker = _metadata(gitdir, "commondir")
        back_marker = _metadata(gitdir, "gitdir")
        if (marker is None or not marker.startswith(b"gitdir: ")
                or _safe_path(marker[8:].decode("utf-8").rstrip("\r\n"), root) != gitdir
                or not common_marker or _safe_path(common_marker.decode("utf-8").rstrip("\r\n"), gitdir) != common
                or not back_marker or _safe_path(back_marker.decode("utf-8").rstrip("\r\n"), gitdir) != root / ".git"):
            raise WorktreeError("linked worktree registration changed")
        state[root, ".git"] = marker
        state[gitdir, "commondir"] = common_marker
        state[gitdir, "gitdir"] = back_marker
    elif root / ".git" != gitdir:
        raise WorktreeError("worktree integration requires a Git directory registered to this checkout")
    if branch:
        if (not isinstance(branch, str) or not branch.startswith("refs/heads/") or branch == "refs/heads/"
                or PurePosixPath(branch).as_posix() != branch or ".." in PurePosixPath(branch).parts
                or any(ord(ch) < 33 or ch in "\\:" for ch in branch)
                or head != ("ref: " + branch + "\n").encode("utf-8")):
            raise WorktreeError("worktree branch identity changed or is unsupported")
        loose = _metadata(common, branch)
        state[common, branch] = loose
        if _metadata(common, branch + ".lock") is not None:
            raise WorktreeError("worktree branch is locked")
        if loose is None:
            packed = _metadata(common, "packed-refs")
            state[common, "packed-refs"] = packed
            loose = next((line.split(b" ", 1)[0] for line in (packed or b"").splitlines()
                          if line.endswith(b" " + branch.encode("utf-8"))), b"")
        commit = loose.strip().decode("ascii")
    else:
        commit = (head or b"").strip().decode("ascii")
    if not COMMIT.fullmatch(commit) or commit != record["head"]:
        raise WorktreeError("worktree HEAD moved during integration preparation")
    return state


class IntegrationGuard:
    def __init__(self, tools, root, gitdir, common, record, target, target_git, target_record, changes):
        self.tools, self.changes = tools, changes
        self.destination = (root, gitdir, common, record)
        self.source = (target, target_git, common, target_record)
        self.before = self.snapshot()

    def snapshot(self):
        deadline = time.monotonic() + 15
        remaining = CONTENT_LIMIT
        _, gitdir, common, _ = self.destination
        for name in (*OPERATION_MARKERS, "HEAD.lock", "index.lock"):
            if os.path.lexists(gitdir / name):
                raise WorktreeError("finish the current Git operation before integrating another worktree")
        if os.path.lexists(common / "info" / "grafts"):
            raise WorktreeError("local grafts modify commit ancestry; review integration in Git")
        states = (_head_state(*self.destination), _head_state(*self.source), _metadata(gitdir, "index"))
        files = {}
        for path, (action, _) in self.changes.items():
            self.tools._check_cancelled()
            try:
                with self.tools._parent(path) as (parent, name), parent.open_read(name) as reader:
                    opened, named = os.fstat(reader.fileno()), parent.stat(name)
                    if (not os.path.samestat(opened, named) or opened.st_size != named.st_size
                            or opened.st_mtime_ns != named.st_mtime_ns):
                        raise WorktreeError("affected file changed during integration preparation")
                    digest = hashlib.sha256()
                    for chunk in iter(lambda: reader.read(65536), b""):
                        self.tools._check_cancelled()
                        remaining -= len(chunk)
                        if remaining < 0 or time.monotonic() > deadline:
                            raise WorktreeError("affected files exceed the integration inspection limit")
                        digest.update(chunk)
                    file_revision = self.tools._revision(named)
                    if (self.tools._revision(opened) != self.tools._revision(os.fstat(reader.fileno()))
                            or file_revision != self.tools._revision(parent.stat(name))):
                        raise WorktreeError("affected file changed during integration preparation")
                    files[path] = (file_revision, digest.digest())
            except FileNotFoundError:
                files[path] = None
            if (files[path] is None) != (action == "A"):
                raise WorktreeError("affected path collides with a local file or an expected tracked file is missing")
        return states, files

    def check(self):
        if self.snapshot() != self.before:
            raise WorktreeError("affected files, worktree commits or the destination index changed during approval")

    def verify(self, tip):
        root, gitdir, common, record = self.destination
        _head_state(root, gitdir, common, {**record, "head": tip})
