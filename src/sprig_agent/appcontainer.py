"""Read-only, explicitly scoped source snapshots for Windows AppContainer checks."""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import stat
import sys

from .filesystem import is_link

MAX_ENTRIES = 4096
MAX_DEPTH = 32
MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
CACHES = frozenset({"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"})


def validate_sources(paths, secrets):
    if not isinstance(paths, tuple) or not 1 <= len(paths) <= 32:
        raise ValueError("AppContainer requires 1 to 32 execution.sandbox_sources entries")
    roots = []
    for item in paths:
        if (not isinstance(item, str) or not item or len(item) > 1024 or not item.isprintable()
                or "\\" in item or ":" in item or any(s in item for s in secrets)):
            raise ValueError("sandbox_sources must contain credential-free relative workspace paths")
        key = tuple(item.casefold().split("/"))
        if (any(part in ("", ".", "..") or part.endswith((" ", ".")) for part in key) or len(key) > MAX_DEPTH
                or any(key[:len(other)] == other or other[:len(key)] == key for other in roots)):
            raise ValueError("choose non-overlapping sources below the workspace without dot or empty components")
        roots.append(key)


@dataclass(frozen=True)
class Snapshot:
    digest: str
    file_count: int
    byte_count: int
    directories: frozenset


def snapshot(tools, destination=None):
    """Fail a whole selection on unreadable input. Never issue read IDs or persist source bytes."""
    config = tools.config
    validate_sources(config.sandbox_sources, config.credential_secrets)
    tools._require_tool("read_file")
    forbidden = [Path(p).resolve() for p in (config.config_path, *config.config_paths, config.session_dir,
                 config.change_history_dir, config.command_log_dir, Path.home() / ".sprig",
                 Path.home() / ".local/state/sprig-agent") if p is not None]
    root = tools.root.path.resolve()
    manifest, folders = {}, {()}
    size = files = visited = 0

    def accept(parent, parts, info):
        nonlocal size, files, visited
        tools._check_cancelled()
        visited += 1
        if visited > MAX_ENTRIES or len(parts) > MAX_DEPTH:
            raise ValueError("AppContainer source selection exceeds entry or depth limit")
        relative = "/".join(parts)
        if (not relative.isprintable() or len(relative) > 4096
                or any(phrase in relative for phrase in config.credential_secrets)
                or tools.policy.excluded(parts, ignore_case=True)
                or any(root.joinpath(*parts).is_relative_to(p) for p in forbidden)):
            raise ValueError("AppContainer selection includes a private path")
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            raise ValueError("AppContainer sources cannot contain links or reparse points")
        if os.name == "nt":
            from .windows import validate_component
            validate_component(parts[-1])
        key = relative.casefold()
        if key in manifest:
            raise ValueError("AppContainer sources contain ambiguous file names")
        out = destination.joinpath(*parts) if destination is not None else None
        if stat.S_ISDIR(info.st_mode):
            tools._require_tool("list_files")
            manifest[key] = relative, None
            folders.add(parts)
            if out is not None:
                out.mkdir(parents=True, exist_ok=True)
            with parent.child(parts[-1]) as directory, directory.scandir() as entries:
                for entry in entries:
                    tools._check_cancelled()
                    if is_link(entry):
                        raise ValueError("AppContainer sources cannot contain links or reparse points")
                    if entry.name.casefold() in CACHES and entry.is_dir(follow_symlinks=False):
                        continue
                    accept(directory, (*parts, entry.name), entry.stat(follow_symlinks=False))
            return
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("AppContainer sources must be ordinary files or directories")
        with parent.open_read(parts[-1]) as handle:
            opened = os.fstat(handle.fileno())
            if opened.st_nlink != 1:
                raise ValueError("AppContainer cannot stage hard-linked files")
            if opened.st_size + size > MAX_SNAPSHOT_BYTES:
                raise ValueError("AppContainer sources exceed the total snapshot size limit")
            raw, text = tools._validated_contents(handle, opened, 8 * 1024 * 1024)
        if any(secret in text for secret in config.credential_secrets):
            raise ValueError("AppContainer source contains protected content")
        files += 1
        size += len(raw)
        manifest[key] = relative, hashlib.sha256(raw).hexdigest()
        if out is not None:
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open("xb") as stream:
                stream.write(raw)

    for source in config.sandbox_sources:
        parts = tools._parts(source)
        if os.name == "nt":
            from .windows import long_path
            path = root.joinpath(*parts)
            if long_path(path) != path:
                raise ValueError("use full file names in AppContainer selections")
        folders.update(parts[:n] for n in range(1, len(parts)))
        with tools._scope_parent(parts) as (parent, info):
            accept(parent, parts, info)
    tools._check_cancelled()
    if not files:
        raise ValueError("AppContainer needs at least one selected source file")
    encoded = json.dumps(sorted(manifest.values()), ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return Snapshot(hashlib.sha256(encoded).hexdigest(), files, size, frozenset(folders))


def _program(name, env, root):
    """Resolve only approved native executables, without a workspace or shell search."""
    from .windows_appcontainer import folder_path, require_local

    if name.casefold() in {"python", "python3", "python.exe", "python3.exe"} or Path(name) in (
            Path(sys.executable), Path(sys._base_executable)):
        return None
    source = Path(name)
    if (not source.is_absolute() and (name != source.name or "/" in name or "\\" in name)
            or name.startswith(("\\", "/")) or ":" in name[len(source.drive):]):
        raise ValueError("AppContainer needs Python, a system executable or a full local executable path")
    if not source.suffix:
        source = source.with_suffix(".exe")
    if source.suffix.casefold() != ".exe":
        raise ValueError("AppContainer requires a native executable")
    if not source.is_absolute():
        # No implicit shell and no resolution from the workspace or current directory.
        locations = [Path(env["PATH"])]
        if source.name.casefold() == "node.exe":
            locations.append(folder_path(0x26) / "nodejs")
        for directory in locations:
            require_local(directory)
        source = next((directory / source for directory in locations if (directory / source).is_file()), None)
        if source is None:
            raise ValueError("AppContainer executable not found. Use a full local .exe path.")
    from .windows import check_command_launcher
    require_local(source)
    check_command_launcher(source)
    actual = source.resolve(strict=True)
    if (actual != source or actual.is_relative_to(root) or actual.drive.startswith("\\")
            or not actual.is_file()):
        raise ValueError("use a local executable outside the workspace without links")
    info = actual.stat()
    return actual, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


class AppContainerSandbox:
    def __init__(self, tools, parts, argv):
        if sys.platform != "win32" or os.name != "nt":
            raise ValueError("AppContainer command isolation is available only on Windows")
        from .windows_appcontainer import environment, require_local
        self.tools, self.parts = tools, tuple(parts)
        self.owner = tools.config
        self.version = tools._conversation_version
        require_local(tools.root.path)
        self.root = tools.root.path.resolve()
        require_local(self.root)
        self.env = environment()
        self.program = _program(argv[0], self.env, self.root)
        if any(s in value for value in (*self.env.values(), str(self.program)) for s in self.owner.credential_secrets):
            raise ValueError("AppContainer system paths cannot contain credentials")
        self.approved = snapshot(tools)
        if self.parts not in self.approved.directories:
            raise ValueError("AppContainer cwd must be in the selected workspace snapshot")

    def description(self):
        executable = ("Sprig CPython with copied standard library only" if self.program is None
                      else json.dumps(str(self.program[0])))
        return ("RUN (Windows AppContainer, new temporary profile, no network capability)\n"
                "System and other resources granted to Windows application packages may remain accessible.\n"
                f"Program: {executable}\n"
                f"Read-only UTF-8 copy: {json.dumps(self.owner.sandbox_sources)} "
                f"({self.approved.file_count} files, {self.approved.byte_count} bytes, "
                f"SHA256 {self.approved.digest}). No changes copied back. Excludes Python and test caches.")

    def verify(self, argv, destination=None):
        if (self.tools.config is not self.owner or self.version != self.tools._conversation_version
                or self.tools.jobs.unsettled()
                or _program(argv[0], self.env, self.root) != self.program
                or snapshot(self.tools, destination) != self.approved):
            raise ValueError("AppContainer sources or execution context changed. Request fresh approval.")
        self.tools._check_cancelled()

    @contextmanager
    def launch(self, argv):
        from .command_sandbox import Launch
        from .windows_appcontainer import profile, staging
        self.verify(argv)
        with profile() as container, staging(self.root) as base:
            source = base / "workspace"
            container.directory(source)
            self.verify(argv, source)
            if self.program is None:
                from .windows_runtime import stage_python
                runtime = base / "python"
                container.directory(runtime)
                executable = stage_python(runtime, self.parts, argv, self.tools._check_cancelled, self.root)
            else:
                executable = self.program[0]
            self.verify(argv)
            # Runtime diagnostics (including CPython startup) can contain the
            # host user name. Keep the diagnostic but mask the disposable root.
            paths = (str(base), base.as_posix(), str(base).replace("\\", "\\\\"))
            yield Launch([str(executable), *argv[1:]], source.joinpath(*self.parts), self.env, (), container, paths)
            # A successful test of an outdated copy cannot certify current files.
            self.verify(argv)
