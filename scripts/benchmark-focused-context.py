"""Measure historical source visibility in checked requests without executing code from the fixture."""
import argparse
from contextlib import closing
import importlib.util
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import request_size
from sprig_agent.tools import Tools


def fixture(directory):
    spec = importlib.util.spec_from_file_location("pinned_click", ROOT / "scripts/benchmark-edit-repo.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.load(directory, "base")


def proposals(plan):
    for index, (path, start, count) in enumerate(plan):
        arguments = {"path": path, "offset": start, "limit": count}
        yield {"role": "assistant", "content": None, "tool_calls": [
            {"id": f"s{index}", "type": "function",
             "function": {"name": "read_file", "arguments": json.dumps(arguments)}}]}
    yield {"role": "assistant", "content": "Reviewed"}


def lines(messages):
    visible = set()
    for row in messages:
        if row["role"] != "tool":
            continue
        result = json.loads(row["content"])
        if "content" not in result or "offset" not in result or result.get("line_truncated"):
            continue
        if result.get("context_retained") and "read_id" in result:
            raise ValueError("historical read exposed a handle")
        visible.update((result["path"], n) for n in range(result["offset"], result["end_line"] + 1))
    return visible


def measure(config, plan, expected):
    client = Mock()
    client.complete.side_effect = proposals(plan)
    with closing(Tools(config, lambda _: False)) as tools:
        # Fixed unsuccessful results exercise tool selection. No provider,
        # process, test runner, or source from the fixture is executed.
        tools.run = Mock(side_effect=[{"approved": True, "returncode": 1, "output": "fixture baseline failed"},
                                     {"approved": True, "returncode": 1, "output": "fixture unchanged"}])
        agent = Agent(config, client, tools, lambda _: None)
        history, done = agent.run("Read the requested Click source windows")
        if done or tools.run.call_count != 2 or client.complete.call_count != len(plan) + 1:
            raise ValueError("incomplete read replay or unexpected acceptance")
    calls = client.complete.call_args_list
    sizes = [request_size(config, *item.args[:2]) for item in calls]
    if max(sizes) > config.max_context_bytes:
        raise ValueError("request exceeded its wire limit")
    final, schemas = calls[-1].args[:2]
    names = sorted(row["function"]["name"] for row in schemas)
    return {"protocol": config.wire_api, "stream": config.stream, "budget": config.max_context_bytes,
            "requested_unique": len(expected), "read_unique": len(lines(history) & expected),
            "final_visible": len(lines(final) & expected), "final_bytes": sizes[-1], "max_bytes": max(sizes),
            "final_tools": names}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--click", required=True, type=Path, help="private pinned Click fixture directory")
    args = parser.parse_args()
    data = ROOT / "docs/benchmarks/click-feedback-window-20261224.json"
    plan = json.loads(data.read_text("utf-8"))["reads"]["plan"]
    expected = {(path, n) for path, start, count in plan for n in range(start, start + count)}
    source = fixture(args.click)
    with tempfile.TemporaryDirectory(prefix="focused-context-") as tmp:
        root = Path(tmp).resolve()
        for name in {row[0] for row in plan}:
            path = root / name
            if not path.resolve().is_relative_to(root):
                raise ValueError("invalid replay path")
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(source[name])
        rows = []
        for kib, protocol, stream in product((16, 17, 18, 19, 20, 24, 32, 128),
                                             ("chat_completions", "messages", "responses"), (False, True)):
            config = Config(root, "offline", checks=(("test-snapshot",),), check_before_task=True,
                            check_after_edit=True, max_steps=len(plan) + 1, max_tokens=4096,
                            max_context_bytes=kib * 1024, compact_context=True, preserve_reasoning=True,
                            wire_api=protocol, stream=stream)
            rows.append(measure(config, plan, expected))
        if any((root / path).read_bytes() != source[path] for path, _, _ in plan):
            raise ValueError("replay altered the fixture")
    print(json.dumps({"scope": "scripted reads and simulated checks only, no model or repair score",
                      "runs": rows}, indent=2))


if __name__ == "__main__":
    main()
