"""Inspect a few root manifests and offer fixed, explicitly selected check recipes."""

import json
import os
import re
import tomllib

from .filesystem import is_link
from .tools import ToolError


_MANIFEST_LIMIT = 128 * 1024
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


def _test_dir(tools):
    try:
        with tools._directory(tools._parts("tests")) as directory, directory.scandir() as entries:
            for index, entry in enumerate(entries):
                tools._check_cancelled()
                if index >= 256:
                    break
                if (entry.name.startswith("test_") and entry.name.endswith(".py")
                        and not tools.policy.excluded(("tests", entry.name)) and not is_link(entry)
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


def _node_manager(tools, package):
    if "packageManager" in package:
        identity = package["packageManager"]
        if isinstance(identity, str):
            manager = identity.partition("@")[0]
            if manager in _LOCKFILES:
                return manager, ("package.json",)
        return None, ()
    markers = {manager: next((name for name in names if _present(tools, name)), None)
               for manager, names in _LOCKFILES.items()}
    present = [(manager, lock) for manager, lock in markers.items() if lock]
    if len(present) == 1:
        manager, lock = present[0]
        return manager, ("package.json", lock)
    return ("npm", ("package.json",)) if not present else (None, ())


def discover(tools):
    if not tools.config.tool_enabled("read_file"):
        return []
    candidates = []

    def add(identity, *evidence):
        candidates.append({"id": identity, "argv": list(CHECK_PRESETS[identity]), "evidence": list(evidence)})

    python = _document(tools, "pyproject.toml", tomllib.loads)
    if python and _present(tools, "uv.lock"):
        evidence = ("pyproject.toml", "uv.lock")
        if _declares_pytest(python):
            add("uv-pytest", *evidence)
        elif _present(tools, "pytest.ini"):
            add("uv-pytest", *evidence, "pytest.ini")
        elif _test_dir(tools):
            add("uv-unittest", *evidence, "tests/")

    package = _document(tools, "package.json", json.loads)
    script = _mapping(package.get("scripts")).get("test")
    if isinstance(script, str) and script.strip() and "no test specified" not in script.casefold():
        manager, evidence = _node_manager(tools, package)
        if manager:
            add(f"{manager}-test", *evidence)

    cargo = _document(tools, "Cargo.toml", tomllib.loads)
    if isinstance(cargo.get("package"), dict) or isinstance(cargo.get("workspace"), dict):
        if _present(tools, "Cargo.lock"):
            add("cargo-test-locked", "Cargo.toml", "Cargo.lock")
        else:
            add("cargo-test", "Cargo.toml")
    go = _manifest(tools, "go.mod")
    if go and any(re.match(r"^\s*module[ \t]+\S", line) for line in go.splitlines()):
        add("go-test", "go.mod")
    return candidates


def report(tools):
    return {"fixed_checks": len(tools.config.checks),
            "can_select": (not tools.config.read_only and tools.config.tool_enabled("run")
                           and tools.config.tool_enabled("read_file")),
            "suggested": discover(tools), "network_contacted": False}
