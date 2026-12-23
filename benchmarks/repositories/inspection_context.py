"""Replay bounded source reads on pinned repositories, with no model or network."""

import argparse
import ast
from contextlib import closing
import copy
from dataclasses import replace
from itertools import product
import json
from pathlib import Path

from benchmarks.repositories.requests import task as requests
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import request_body
from sprig_agent.provider import ProviderError
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_folded_read_context import APIS, append
from tests.test_summary import fields
from tests.test_tui import response


def observations(root, files, *, long=False):
    categories = (ast.Raise, ast.ExceptHandler) if long else (ast.Raise,)
    count = 128 if long else 32
    locations = sorted({(path, node.lineno) for path, raw in files.items()
                        if path.startswith("src/") and path.endswith(".py")
                        for node in ast.walk(ast.parse(raw)) if isinstance(node, categories)})
    if len(locations) < count:
        raise ValueError("not enough distinct source locations")
    with closing(Tools(Config(root, "offline"), lambda _: False)) as tools:
        rows = []
        for i in range(count):
            path, line = locations[i * len(locations) // count]
            arguments = {"path": path, "offset": max(1, line - 2), "limit": 6, "line_numbers": True}
            result = tools.execute("read_file", arguments)
            if not result.get("range_complete") or not result["offset"] <= line <= result["end_line"]:
                raise ValueError("source window unavailable")
            rows.append((arguments, result))
    return rows


def recovery(cfg, history, limit):
    """Reach the first task request with fixed summaries, without grading the reply."""
    cfg = replace(cfg, max_steps=4, recover_context_budget=True, max_recovery_summaries=limit)
    original = copy.deepcopy(history)
    summaries, tasks, approvals = [], [], []

    def approve(prompt):
        if "ONE additional model request" not in prompt:
            raise ValueError("unexpected approval")
        approvals.append(json.loads(prompt.rsplit("\n", 1)[1]))
        return True

    class Scripted:
        def complete(self, messages, tools, on_text=None):
            size = len(request_body(cfg if tools else agent._summary_config(), messages, tools))
            if size > cfg.max_context_bytes:
                raise ValueError("request exceeded budget")
            if tools:
                tasks.append(size)
                return response("Received.")
            frame = json.loads(messages[-1]["content"])
            start = summaries[-1][-1] + 1 if summaries else 2
            if (len(approvals) != len(summaries) + 1 or approvals[-1]["input_bytes"] != size
                    or frame["source_start"] != start or frame["source_end"] < start
                    or frame.get("previous_summary") != (fields() if summaries else None)):
                raise ValueError("unexpected summary approval or source range")
            summaries.append([size, start, frame["source_end"]])
            return response(json.dumps(fields()))

    with closing(Tools(cfg, approve)) as tools:
        agent = Agent(cfg, Scripted(), tools, lambda _: None)
        try:
            _, done = agent.run(messages=history)
        except ProviderError as error:
            if error.code != "request_budget":
                raise
            done = False
    if (history[1:len(original)] != original[1:] or len(tasks) != int(done)
            or len(approvals) != len(summaries) or len(summaries) > limit):
        raise ValueError("history or recovery count mismatch")
    return {"summaries": summaries, "task": tasks}


def measure(root, rows, api, stream, reasoning, *, recovery_summaries=None):
    cfg = Config(root, "offline", wire_api=api, stream=stream, compact_context=True, max_context_bytes=16384,
                 preserve_reasoning=api == "chat_completions" and reasoning)
    history = [{"role": "system", "content": ""}, {"role": "user", "content": "Review exception handling."}]
    for i, (args, result) in enumerate(rows):
        append(history, api, [(f"inspect_{i}", "read_file", args, result)], reasoning=reasoning)
    settings = {"api": api, "stream": stream, "reasoning": reasoning, "reads": len(rows)}
    if recovery_summaries is not None:
        return {**settings, **recovery(cfg, history, recovery_summaries)}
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
    return {**settings, "within_budget": report["within_budget"], "request_bytes": report["after_bytes"],
            "retained": len(report["retained_reads"]), "refreshed": bool(versions),
            "matched_version": any(row["path"] in paths and row.get("read_id") for row in versions)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--click", required=True, type=Path)
    parser.add_argument("--requests", required=True, type=Path)
    parser.add_argument("--recovery-summaries", type=int, choices=(1, 2, 3),
                        help="replay longer histories with fixed summary replies and four total steps")
    args = parser.parse_args()
    long = args.recovery_summaries is not None
    counts = range(32, 129, 16) if long else range(12, 33, 2)
    report = {}
    for name, loader in (("click", requests.common.fixture), ("requests", requests)):
        files = loader.load(getattr(args, name).resolve(), "base")
        with requests.bench.disposable() as root:
            requests.bench.suite.seed(root, files)
            reads = observations(root, files, long=long)
            settings = product(counts, APIS, (False, True), (False, True))
            report[name] = [measure(root, reads[:count], api, stream, reasoning,
                                    recovery_summaries=args.recovery_summaries)
                            for count, api, stream, reasoning in settings]
            if any((root / path).read_bytes() != raw for path, raw in files.items()):
                raise ValueError("source changed")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
