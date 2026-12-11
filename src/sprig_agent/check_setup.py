"""Inspect bounded project metadata and offer explicitly selected check recipes."""

import json
import os
from pathlib import PurePosixPath, PureWindowsPath
import re
import tomllib

from .config import redact
from .file_glob import discover as discover_files
from .filesystem import is_link
from .references import reference_paths
from .search import FileGlob
from .tools import ToolError, skip_directory


_MANIFEST_LIMIT = 128 * 1024
_PROJECT_MANIFESTS = {"pyproject.toml", "package.json", "cargo.toml" if os.name == "nt" else "Cargo.toml", "go.mod"}
_DISCOVERY_DEPTH = 2
_MAX_MANIFESTS = 32
_LOCKFILES = {"npm": ("package-lock.json", "npm-shrinkwrap.json"), "pnpm": ("pnpm-lock.yaml",),
              "yarn": ("yarn.lock",), "bun": ("bun.lock", "bun.lockb")}
_WINDOWS_SHELL = ("cmd.exe", "/d", "/c") if os.name == "nt" else ()
_UNITTEST = ("import sys, unittest; tests = unittest.defaultTestLoader.discover('tests'); "
             "result = unittest.TextTestRunner(verbosity=1).run(tests); "
             "sys.exit(not result.wasSuccessful() or result.testsRun <= len(result.skipped))")
CHECK_PRESETS = {
    "uv-pytest": ("uv", "run", "--locked", "python", "-m", "pytest", "-q"),
    "uv-unittest": ("uv", "run", "--locked", "python", "-c", _UNITTEST),
    "cargo-test": ("cargo", "test"),
    "cargo-test-locked": ("cargo", "test", "--locked"),
    "go-test": ("go", "test", "./..."),
    **{f"{manager}-test": (*_WINDOWS_SHELL, manager, "test") for manager in ("npm", "pnpm", "yarn")},
    "bun-test": (*_WINDOWS_SHELL, "bun", "run", "test"),
}


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _scope(path):
    if path == ".":
        return path
    if not isinstance(path, str) or PureWindowsPath(path).drive:
        raise ValueError("check scope must be a workspace-relative POSIX directory")
    answer = reference_paths((path,))[0]
    if len(PurePosixPath(answer).parts) > 32:
        raise ValueError("check scope exceeds 32 directory components")
    return answer


def _manifest(tools, path):
    try:
        _, text = tools._read_validated(path, scan_limit=_MANIFEST_LIMIT)
        if not any(secret in text for secret in tools.config.secrets):
            return text
    except (OSError, ValueError, ToolError):
        pass
    return None


def _document(tools, path, parse):
    text = _manifest(tools, path)
    if text is not None:
        try:
            return _mapping(parse(text))
        except (ValueError, RecursionError):
            pass
    return {}


def _present(tools, path):
    tools._check_cancelled()
    try:
        with tools._open_read(path):
            return True
    except (OSError, ValueError, ToolError):
        return False


def _test_dir(tools, path):
    try:
        parts = tools._parts(path)
        with tools._directory(parts) as directory, directory.scandir() as entries:
            for index, entry in enumerate(entries):
                tools._check_cancelled()
                if index >= 256:
                    break
                if (entry.name.startswith("test_") and entry.name.endswith(".py")
                        and not tools.policy.excluded((*parts, entry.name)) and not is_link(entry)
                        and entry.is_file(follow_symlinks=False)):
                    return True
    except (OSError, ValueError, ToolError):
        pass
    return False


def _declares_pytest(data):
    tools = _mapping(data.get("tool"))
    if isinstance(tools.get("pytest"), dict):
        return True
    project = _mapping(data.get("project"))
    groups = [project.get("dependencies"), *_mapping(project.get("optional-dependencies")).values(),
              *_mapping(data.get("dependency-groups")).values()]
    return any(isinstance(requirement, str)
               and re.split(r"[\s\[<>=!~@;]", requirement.strip().lower(), maxsplit=1)[0] == "pytest"
               for group in groups if isinstance(group, list) for requirement in group)


def _node_manager(tools, package, at):
    if "packageManager" in package:
        identity = package["packageManager"]
        if isinstance(identity, str):
            manager = identity.partition("@")[0]
            if manager in _LOCKFILES:
                return manager, ("package.json",)
        return None, ()
    markers = {manager: next((name for name in names if _present(tools, at(name))), None)
               for manager, names in _LOCKFILES.items()}
    present = [(manager, lock) for manager, lock in markers.items() if lock]
    if len(present) == 1:
        manager, lock = present[0]
        return manager, ("package.json", lock)
    return ("npm", ("package.json",)) if not present else (None, ())


def _uv_member(tools, cwd, project):
    name = _mapping(project.get("project")).get("name")
    if cwd == "." or not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", name):
        return None
    root = _document(tools, "pyproject.toml", tomllib.loads)
    uv = _mapping(_mapping(root.get("tool")).get("uv"))
    workspace = _mapping(uv.get("workspace"))
    parts = PurePosixPath(cwd).parts

    def matching(patterns):
        if not isinstance(patterns, list) or len(patterns) > 128:
            raise ValueError("unsupported uv workspace patterns")
        globs = [FileGlob(pattern) for pattern in patterns]
        return any((len(parts) == 1 or len(glob.parts) > 1 or glob.parts == ["**"]) and glob.matches(parts)
                   for glob in globs)

    try:
        if matching(workspace.get("members", [])) and not matching(workspace.get("exclude", [])) and _present(tools, "uv.lock"):
            return name
    except ValueError:
        pass
    return None


def discover(tools, cwd="."):
    if not tools.config.tool_enabled("read_file"):
        return []
    try:
        parts = tools._parts(cwd)
        with tools._directory(parts):
            pass
    except (ToolError, OSError) as error:
        raise ValueError("check scope is excluded, missing or not a permitted directory") from error
    candidates = []

    def at(name):
        return "/".join((*parts, name))

    def add(identity, evidence, *, member=None):
        argv = list(CHECK_PRESETS[identity])
        if member is not None:
            argv[3:3] = ["--package", member]
        candidates.append({"id": identity if cwd == "." else f"{identity}@{cwd}", "cwd": cwd,
                           "argv": argv, "evidence": list(evidence)})

    python = _document(tools, at("pyproject.toml"), tomllib.loads)
    local_lock = bool(python) and _present(tools, at("uv.lock"))
    member = _uv_member(tools, cwd, python) if python and not local_lock else None
    if local_lock or member:
        evidence = (at("pyproject.toml"), at("uv.lock")) if local_lock else (at("pyproject.toml"), "pyproject.toml", "uv.lock")
        if _declares_pytest(python):
            add("uv-pytest", evidence, member=member)
        elif _present(tools, at("pytest.ini")):
            add("uv-pytest", (*evidence, at("pytest.ini")), member=member)
        elif _test_dir(tools, at("tests")):
            add("uv-unittest", (*evidence, at("tests/")), member=member)

    package = _document(tools, at("package.json"), json.loads)
    script = _mapping(package.get("scripts")).get("test")
    if isinstance(script, str) and script.strip() and "no test specified" not in script.casefold():
        manager, evidence = _node_manager(tools, package, at)
        if manager:
            add(f"{manager}-test", (at(name) for name in evidence))

    cargo = _document(tools, at("Cargo.toml"), tomllib.loads)
    if isinstance(cargo.get("package"), dict) or isinstance(cargo.get("workspace"), dict):
        if _present(tools, at("Cargo.lock")):
            add("cargo-test-locked", (at("Cargo.toml"), at("Cargo.lock")))
        else:
            add("cargo-test", (at("Cargo.toml"),))
    go = _manifest(tools, at("go.mod"))
    if go and any(re.match(r"^\s*module[ \t]+\S", line) for line in go.splitlines()):
        add("go-test", (at("go.mod"),))
    return candidates


class _Manifests:
    def matches(self, parts):
        name = parts[-1].casefold() if os.name == "nt" else parts[-1]
        return len(parts) > 1 and name in _PROJECT_MANIFESTS

    def could_descend(self, parts):
        return len(parts) <= _DISCOVERY_DEPTH


def report(tools, path="."):
    cwd = _scope(path)
    config = tools.config
    result = {"fixed_checks": len(config.checks), "scope": cwd,
              "can_select": not config.read_only and config.tool_enabled("run") and config.tool_enabled("read_file"),
              "suggested": [], "truncated": False, "network_contacted": False}
    if not config.tool_enabled("read_file"):
        return result
    root_checks = discover(tools, cwd)
    projects = [cwd]
    if config.tool_enabled("glob"):
        try:
            found = discover_files(tools, tools._parts(cwd), _Manifests(), False, _MAX_MANIFESTS, skip_directory)
        except (OSError, ToolError):
            result["truncated"] = True
        else:
            projects.extend(sorted({str(PurePosixPath(path).parent) for path in found["files"]}))
            result["truncated"] = found["truncated"]
    for directory in projects:
        tools._check_cancelled()
        try:
            rows = root_checks if directory == cwd else discover(tools, directory)
        except ValueError:
            result["truncated"] = True
            continue
        for row in rows:
            result["suggested"].append(row)
            if len(json.dumps(redact(result, config.secrets), ensure_ascii=False, indent=2).encode("utf-8")) > min(config.max_output, 16384):
                result["suggested"].pop()
                result["truncated"] = True
                return result
    return result


def select(tools, identities):
    if len(identities) > 16 or len(set(identities)) != len(identities):
        raise ValueError("--use-check requires up to 16 distinct suggestion IDs")
    selected, seen = [], set()
    for identity in identities:
        recipe, separator, path = identity.partition("@")
        if recipe not in CHECK_PRESETS:
            raise ValueError("unknown --use-check recipe; use --suggest-checks to list IDs")
        cwd = _scope(path) if separator else "."
        key = (recipe, cwd.casefold() if os.name == "nt" else cwd)
        if key in seen:
            raise ValueError("--use-check repeats a recipe and directory")
        seen.add(key)
        row = next((row for row in discover(tools, cwd) if row["id"] == identity), None)
        if row is None:
            raise ValueError(f"project check {recipe} is not suggested for this scope; use --suggest-checks or --check")
        selected.append({"argv": row["argv"], "cwd": cwd})
    return selected
