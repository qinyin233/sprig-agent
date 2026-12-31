"""Offline visibility of existing declarations in the pinned tasks' first broad map."""

import argparse
from contextlib import closing
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import request_size
from sprig_agent.tools import Tools


def snapshot(repository, directory):
    path = ROOT / "benchmarks" / "repositories" / repository / "task.py"
    spec = importlib.util.spec_from_file_location(repository + "_map", path)
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    loader = adapter.fixture if repository == "click" else adapter
    return adapter.TASK, loader.load(directory, "base")


def measure(config, tools, task):
    client = Mock()
    client.complete.side_effect = [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "overview", "type": "function", "function": {"name": "project_map", "arguments": "{}"}}]},
        {"role": "assistant", "content": "Reviewed"},
    ]
    start = time.perf_counter()
    history, done = Agent(config, client, tools, lambda _: None).run(task)
    elapsed = time.perf_counter() - start
    if not done or client.complete.call_count != 2:
        raise ValueError("map did not reach the next request")
    sizes = [request_size(config, *call.args[:2]) for call in client.complete.call_args_list]
    sent = client.complete.call_args.args[0]
    contents = [row["content"] for row in sent if row.get("tool_call_id") == "overview"]
    if len(contents) != 1 or not any(row.get("content") == contents[0] for row in history):
        raise ValueError("the map result is missing or changed in the follow-up request")
    if max(sizes) > config.max_context_bytes or len(contents[0].encode()) > config.max_output:
        raise ValueError("budget exceeded")
    return json.loads(contents[0]), sizes[-1], round(elapsed * 1000)


def first_request(config, tools, task):
    if config.task_source_bytes:
        from sprig_agent.task_sources import _NOTICE
    else:
        from sprig_agent.task_context import _NOTICE

    client = Mock()
    client.complete.return_value = {"role": "assistant", "content": "Reviewed"}
    start = time.perf_counter()
    history, done = Agent(config, client, tools, lambda _: None).run(task)
    elapsed = time.perf_counter() - start
    if not done or client.complete.call_count != 1 or any(_NOTICE in (row.get("content") or "") for row in history):
        raise ValueError("unexpected call count or saved hint")
    sent, schemas = client.complete.call_args.args
    size = request_size(config, sent, schemas)
    if size > config.max_context_bytes:
        raise ValueError("request exceeded the context cap")
    if sent[-1].get("content") != task:
        raise ValueError("task not preserved")
    if not sent[-2]["content"].startswith(_NOTICE):
        return {"files": []}, size, round(elapsed * 1000)
    if not 0 < size - request_size(config, [*sent[:-2], sent[-1]], schemas) <= (config.task_source_bytes or config.task_map_bytes):
        raise ValueError("hint exceeded its allocation")
    result = json.loads(sent[-2]["content"].removeprefix(_NOTICE))
    if config.task_source_bytes:
        if any(not row["content"] or "read_id" in row for row in result) or tools.read_versions.snapshot():
            raise ValueError("expected read-only source")
        result = {"files": [{"path": row["path"], "symbols": [{"name": row["symbol"]}]} for row in result]}
    return result, size, round(elapsed * 1000)


def run(repository, directory, protocol, *, initial=False, source=False):
    task, files = snapshot(repository, directory)
    results = []
    with tempfile.TemporaryDirectory(prefix="task-map-") as temp:
        root = Path(temp).resolve()
        for name, data in files.items():
            path = root / name
            if not path.resolve().is_relative_to(root):
                raise ValueError("invalid fixture path")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        field = "task_source_bytes" if source else "task_map_bytes" if initial else "max_output"
        limits = (256, 512, 1024, 2048, 4096, 8192, 16384)
        for limit in limits[2 if source else 1 if initial else 0:]:
            options = {field: limit}
            config = Config(root, "offline", read_only=True, max_steps=2, max_context_bytes=16384,
                            wire_api=protocol, **options)
            probe = first_request if initial or source else measure
            with closing(Tools(config, lambda _: False)) as tools:
                result, request_bytes, cold = probe(config, tools, task)
                repeated, _, warm = probe(config, tools, task)
            if result != repeated or "error" in result:
                raise ValueError("failed or inconsistent maps")
            symbols = {(item["path"], symbol["name"]) for item in result["files"] for symbol in item.get("symbols", [])}
            # These probes are used only after ranking. The input is the
            # unmodified benchmark task, never the probe names.
            probes = ([("src/click/exceptions.py", "UsageError"), ("src/click/exceptions.py", "NoSuchOption"),
                       ("src/click/core.py", "Group.resolve_command")] if repository == "click" else
                      [("src/requests/exceptions.py", "JSONDecodeError")])
            results.append({field: limit, "visible": [name for path, name in probes if (path, name) in symbols],
                            "request_bytes": request_bytes, "cold_ms": cold, "warm_ms": warm})
        if {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()} != files:
            raise ValueError("fixture changed")
    return {"file_count": len(files), "runs": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--click", type=Path, required=True, help="prepared private Click fixture directory")
    parser.add_argument("--requests", type=Path, required=True, help="prepared private Requests fixture directory")
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--first-request", action="store_true", help="measure the optional initial hint without a tool request")
    choice.add_argument("--first-source", action="store_true", help="measure visibility of named source on the first request")
    parser.add_argument("--protocol", default="chat_completions", choices=("chat_completions", "messages", "responses"))
    args = parser.parse_args()
    report = {"protocol": args.protocol, "context_bytes": 16384, "live_model": False}
    if args.first_request:
        report["first_request"] = True
    if args.first_source:
        report["first_source"] = True
    for repository in ("click", "requests"):
        report[repository] = run(repository, getattr(args, repository).resolve(), args.protocol,
                                 initial=args.first_request, source=args.first_source)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
