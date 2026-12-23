"""Replay bounded source reads on pinned repositories, with no model or network."""

import argparse
import ast
from contextlib import closing
import copy
from itertools import product
import json
from pathlib import Path

from benchmarks.repositories.requests import task as requests
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import request_body
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_folded_read_context import APIS, append


def observations(root, files):
    locations = sorted({(path, node.lineno) for path, raw in files.items()
                        if path.startswith("src/") and path.endswith(".py")
                        for node in ast.walk(ast.parse(raw)) if isinstance(node, ast.Raise)})
    with closing(Tools(Config(root, "offline"), lambda _: False)) as tools:
        rows = []
        for i in range(32):
            path, line = locations[i * len(locations) // 32]
            arguments = {"path": path, "offset": max(1, line - 2), "limit": 6, "line_numbers": True}
            result = tools.execute("read_file", arguments)
            if not result.get("range_complete") or not result["offset"] <= line <= result["end_line"]:
                raise ValueError("source window unavailable")
            rows.append((arguments, result))
    return rows


def measure(root, rows, api, stream, reasoning):
    cfg = Config(root, "offline", wire_api=api, stream=stream, compact_context=True, max_context_bytes=16384,
                 preserve_reasoning=api == "chat_completions" and reasoning)
    history = [{"role": "system", "content": ""}, {"role": "user", "content": "Review exception handling."}]
    for i, (args, result) in enumerate(rows):
        append(history, api, [(f"inspect_{i}", "read_file", args, result)], reasoning=reasoning)
    with closing(Tools(cfg, lambda _: False)) as tools:
        agent = Agent(cfg, None, tools, lambda _: None)
        agent._refresh_instructions(history)
        original = copy.deepcopy(history)
        request = agent._request_messages(history, 1)
        selected, report = agent.project_context(request, resume_reads=True)
        schemas = agent.schemas
        if report["within_budget"]:
            schemas = agent._finalize_request(selected, report, step=1, resume_reads=True)
        if report["after_bytes"] != len(request_body(cfg, selected, schemas)):
            raise ValueError("wire budget mismatch")
    if history != original or selected[-6:] != original[-6:] or validate_history(selected) != selected:
        raise ValueError("unexpected history or protected tail change")
    seen = {item["tool_call_id"]: json.loads(item["content"]) for item in selected if item["role"] == "tool"}
    paths = set()
    for kept in report["retained_reads"]:
        key = kept["tool_call_id"]
        snapshot = seen[key]
        prior = json.loads(original[kept["message"]]["content"])
        if (not snapshot.get("context_retained") or "read_id" in snapshot
                or any(snapshot[k] != prior[k] for k in ("path", "content", "sha256", "offset", "end_line"))):
            raise ValueError("source snapshot mismatch")
        paths.add(snapshot["path"])
    system = selected[0]["content"]
    versions = json.loads(system.rsplit("\n", 1)[-1]) if "Revalidated source" in system else []
    return {"api": api, "stream": stream, "reasoning": reasoning, "reads": len(rows),
            "within_budget": report["within_budget"], "request_bytes": report["after_bytes"],
            "retained": len(report["retained_reads"]), "refreshed": bool(versions),
            "matched_version": any(row["path"] in paths and row.get("read_id") for row in versions)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--click", required=True, type=Path)
    parser.add_argument("--requests", required=True, type=Path)
    args = parser.parse_args()
    report = {}
    for name, loader in (("click", requests.common.fixture), ("requests", requests)):
        files = loader.load(getattr(args, name).resolve(), "base")
        with requests.bench.disposable() as root:
            requests.bench.suite.seed(root, files)
            reads = observations(root, files)
            settings = product(range(12, 33, 2), APIS, (False, True), (False, True))
            report[name] = [measure(root, reads[:count], api, stream, reasoning)
                            for count, api, stream, reasoning in settings]
            if any((root / path).read_bytes() != raw for path, raw in files.items()):
                raise ValueError("source changed")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
