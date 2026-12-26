"""Measure cold and repeated ranked maps on the same three disposable snapshots."""

import argparse
from contextlib import closing
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import tarfile
import tempfile
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("map_probe", Path(__file__).with_name("benchmark-task-map.py"))
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)

from sprig_agent import index

TASK = ("Explain how the project_map tool and read_file select source for Tools. "
        "Inspect SymbolIndex and use the right context budget before editing.")
PACKAGE_SHA256 = "e7828bd4ec19ee488debe31435f099b899747e78bc60cf13cc3dee2312d83cd7"


def modules(archive):
    """Only read a local git archive of the fixed, flat Python package. Never import a fixture."""
    files = {}
    if archive.stat().st_size > 8 * 1024 * 1024:
        raise ValueError("unexpected archive size")
    with tarfile.open(archive, "r:") as package:
        for member in package:
            if member.isdir():
                continue
            if (not member.isfile() or member.issparse() or not 0 <= member.size <= 524288 or member.name in files or
                    not re.fullmatch(r"src/sprig_agent/[a-z0-9_]+\.py", member.name)):
                raise ValueError("use git archive of src/sprig_agent only")
            files[member.name] = package.extractfile(member).read()
    return files


def trial(root, task, protocol, initial):
    option = {"task_map_bytes": 2048} if initial else {"max_output": 2048}
    config = probe.Config(root, "offline", wire_api=protocol, read_only=True,
                          max_steps=2, max_context_bytes=16384, **option)
    run = probe.first_request if initial else probe.measure
    parses = 0
    original = index._parse_python

    def counted(text):
        nonlocal parses
        parses += 1
        return original(text)

    times, counts, maps = [], [], []
    with patch.object(index, "_parse_python", counted), closing(probe.Tools(config, lambda _: False)) as tools:
        for _ in range(3):
            parses = 0
            result, wire, elapsed = run(config, tools, task)
            if not result.get("files"):
                raise ValueError("empty map")
            maps.append((json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode(), wire))
            times.append(elapsed)
            counts.append(parses)
        size, entries = tools.index.bytes, len(tools.index.entries)
    if len(set(maps)) != 1 or size > index.MAX_CACHE_BYTES or entries > index.MAX_CACHE_ENTRIES:
        raise ValueError("inconsistent result or cache overflow")
    payload, wire = maps[0]
    return {"map_sha256": hashlib.sha256(payload).hexdigest(), "request_bytes": wire,
            "python_parses": counts, "elapsed_ms": times, "entries": entries, "cache_bytes": size}


def compare(task, files, protocol, *, expected=None):
    with tempfile.TemporaryDirectory(prefix="ranked-") as temp:
        root = Path(temp).resolve()
        digest = hashlib.sha256()
        for name, data in sorted(files.items()):
            path = root / name
            if not path.resolve().is_relative_to(root):
                raise ValueError("invalid fixture path")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            digest.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
        if expected is not None and digest.hexdigest() != expected:
            raise ValueError("expected the 121-module reference snapshot")
        result = {"input_sha256": digest.hexdigest(), "files": len(files),
                  "initial": trial(root, task, protocol, True), "overview": trial(root, task, protocol, False)}
        if {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()} != files:
            raise ValueError("fixture changed")
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--click", required=True, type=Path)
    parser.add_argument("--requests", required=True, type=Path)
    parser.add_argument("--sprig-archive", required=True, type=Path)
    parser.add_argument("--protocol", choices=("chat_completions", "messages", "responses"), default="chat_completions")
    args = parser.parse_args()
    results = {name: compare(*probe.snapshot(name, getattr(args, name)), args.protocol)
               for name in ("click", "requests")}
    results["sprig"] = compare(TASK, modules(args.sprig_archive), args.protocol, expected=PACKAGE_SHA256)
    print(json.dumps({"protocol": args.protocol, "results": results}, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
