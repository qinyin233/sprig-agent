"""Offline replay of overlapping reads on verified repository snapshots. No model or credentials."""

import argparse
from contextlib import closing
import importlib.util
from itertools import pairwise, product
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import request_body
from sprig_agent.json_budget import JSON_OPTIONS
from sprig_agent.tools import Tools


def snapshot(repository, fixture):
    spec = importlib.util.spec_from_file_location("task_map", ROOT / "scripts" / "benchmark-task-map.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    task, files = module.snapshot(repository, fixture)
    path = "src/click/core.py" if repository == "click" else "src/requests/models.py"
    return task, path, files[path]


PATTERNS = {
    "overlap": ((1, 90), (110, 50), (170, 30), (25, 80), (110, 50), (215, 30)),
    "split": ((1, 140), (201, 40), (270, 30), (1, 50), (51, 35), (86, 55)),
}


def proposals(path, pattern="overlap"):
    for number, (offset, limit) in enumerate(PATTERNS[pattern]):
        args = {"path": path, "offset": offset, "limit": limit}
        yield {"role": "assistant", "content": None, "tool_calls": [
            {"id": f"window_{number}", "type": "function",
             "function": {"name": "read_file", "arguments": json.dumps(args)}}]}
    yield {"role": "assistant", "content": "Reviewed"}


def common_history(previous, current):
    """Count only whole leading items. A different tool menu or other envelope yields zero."""
    def parts(body):
        data = json.loads(body)
        rows = data.pop("input" if "input" in data else "messages")
        if "system" in data:
            rows = [data.pop("system"), *rows]
        return data, [json.dumps(item, **JSON_OPTIONS).encode() for item in rows]

    envelope, old = parts(previous)
    other, new = parts(current)
    if envelope != other:
        return 0
    count = 0
    for a, b in zip(old, new):
        if a != b:
            break
        count += len(a)
    return count


def run(config, task, path, pattern="overlap"):
    client = Mock()
    client.complete.side_effect = proposals(path, pattern)
    def deny(*_):
        raise ValueError("an approval was requested by a read-only replay")

    with closing(Tools(config, deny)) as tools:
        history, complete = Agent(config, client, tools, lambda _: None).run(task)
    receipts = [json.loads(m["content"]) for m in history if m["role"] == "tool"]
    requests = [request_body(config, *call.args[:2]) for call in client.complete.call_args_list]
    if (not complete or len(requests) != 7 or len(receipts) != 6
            or not all(r.get("range_complete") and "read_id" in r for r in receipts)
            or any(len(body) > config.max_context_bytes for body in requests)):
        raise ValueError("incomplete or oversized replay")
    return {"wire_api": config.wire_api, "stream": config.stream,
            "deduplicate_reads": config.deduplicate_reads, "stable_prefix": config.stable_prefix,
            "requests": len(requests), "request_bytes": sum(map(len, requests)),
            "final_bytes": len(requests[-1]),
            "final_references": sum(requests[-1].count(field) for field in (b'\\"shared_lines\\"', b'\\"shared_ranges\\"')),
            "multi_range_references": requests[-1].count(b'\\"shared_ranges\\"'),
            "common_history_bytes": sum(common_history(a, b) for a, b in pairwise(requests))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", choices=("click", "requests"))
    parser.add_argument("fixture", type=Path)
    parser.add_argument("--pattern", choices=PATTERNS, default="overlap")
    args = parser.parse_args()
    task, name, data = snapshot(args.repository, args.fixture)
    rows = []
    with tempfile.TemporaryDirectory(prefix="sprig-reads-") as temp:
        root = Path(temp).resolve()
        (root / name).parent.mkdir(parents=True)
        (root / name).write_bytes(data)
        for api, stream, dedup, stable in product(("chat_completions", "messages", "responses"), (False, True),
                                                  (False, True), (False, True)):
            cfg = Config(root, "offline", stream=stream, wire_api=api, compact_context=True,
                         max_steps=12, read_only=True, deduplicate_reads=dedup, stable_prefix=stable)
            rows.append(run(cfg, task, name, args.pattern))
    print(json.dumps({"repository": args.repository, "path": name, "pattern": args.pattern, "offline": True,
                      "rows": rows}, indent=2))


if __name__ == "__main__":
    main()
