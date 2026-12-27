"""Replay two fixed broad searches on pinned Commander source without a model or network."""
import argparse
from contextlib import closing
from dataclasses import replace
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
from sprig_agent.context import provider_messages, request_body
from sprig_agent.tools import Tools


def snapshot(fixture):
    spec = importlib.util.spec_from_file_location("driver", ROOT / "scripts" / "benchmark-repository-task.py")
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    adapter = driver.repository_module("commander/task")
    files = adapter.load(fixture, "base", driver.bench.suite.digest)
    return adapter.PINS["base"][0], {name: files[name] for name in adapter.SOURCES}


def proposals():
    for number, pattern in enumerate(("option", "help")):
        args = {"path": "lib", "pattern": pattern, "ignore_case": True, "limit": 200}
        yield {"role": "assistant", "content": None, "tool_calls": [
            {"id": f"find_{number}", "type": "function", "function": {"name": "grep", "arguments": json.dumps(args)}}]}
    yield {"role": "assistant", "content": "Reviewed"}


def unpack(data):
    rows = data.pop("matches")
    columns = data.pop("match_columns")
    data["matches"] = [{"path": group["path"], **dict(zip(columns, row, strict=True))}
                       for group in rows for row in group["rows"]]
    return data


def replay(config):
    client = Mock()
    client.complete.side_effect = proposals()

    def deny(*_):
        raise ValueError("unexpected action approval")

    with closing(Tools(config, deny)) as tools:
        history, done = Agent(config, client, tools, lambda _: None).run("Inspect option and help usage.")
    results = [json.loads(m["content"]) for m in history if m["role"] == "tool"]
    requests = [call.args[:2] for call in client.complete.call_args_list]
    if not done or len(results) != 2 or len(requests) != 3:
        raise ValueError("incomplete search replay")

    grouped = replace(config, deduplicate_reads=True)
    shown = [unpack(json.loads(m["content"])) for m in provider_messages(grouped, requests[-1][0])
             if m["role"] == "tool"]
    if shown != results:
        raise ValueError("projected matches differ from the original observations")
    sizes = [[len(request_body(setting, *args, max_bytes=config.max_context_bytes)) for args in requests]
             for setting in (config, grouped)]
    return {"wire_api": config.wire_api, "stream": config.stream, "matches": [len(v["matches"]) for v in results],
            "truncated": [v["truncated"] for v in results], "plain_bytes": sizes[0], "grouped_bytes": sizes[1]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    args = parser.parse_args()
    commit, files = snapshot(args.fixture.resolve())
    with tempfile.TemporaryDirectory(prefix="sprig-grep-") as work:
        root = Path(work).resolve()
        for name, data in files.items():
            (root / name).parent.mkdir(exist_ok=True, parents=True)
            (root / name).write_bytes(data)
        rows = [replay(Config(root, "offline", wire_api=api, stream=stream, read_only=True))
                for api, stream in product(("chat_completions", "messages", "responses"), (False, True))]
    totals = {key: sum(sum(row[key]) for row in rows) for key in ("plain_bytes", "grouped_bytes")}
    print(json.dumps({"repository": "tj/commander.js", "base": commit, "offline": True, **totals, "rows": rows},
                     indent=2))


if __name__ == "__main__":
    main()
