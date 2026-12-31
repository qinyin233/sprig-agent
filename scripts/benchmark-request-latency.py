"""Offline JSON sizing and tool selection. No provider, credentials, commands or file edits."""

import argparse
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import request_body
from sprig_agent.tools import Tools


def run(root, protocol, rounds):
    config = Config(root, "offline", wire_api=protocol, stream=True, project_instructions=False,
                    max_context_bytes=524288, checks=((sys.executable, "-V"),))
    text = '你好 "quote" 🙂\n' * 88
    history = [{"role": "system", "content": "Review the changes."}]
    for index in range(128):
        history.extend([{"role": "user", "content": f"Part {index}\n{text}"},
                        {"role": "assistant", "content": "Checked."}])
    history.append({"role": "user", "content": "Review both files."})

    def deny(_):
        raise AssertionError("Unexpected approval during offline sizing")

    def project():
        selected, report = agent.project_context(history)
        schemas = agent._request_schemas(selected, report, resumed_paths=("a.py", "b.py"), git=True)
        return selected, schemas, report["after_bytes"]

    with closing(Tools(config, deny)) as tools:
        agent = Agent(config, None, tools, lambda _: None)
        selected, schemas, _ = project()  # Untimed warmup.
        names = {row["function"]["name"] for row in schemas}
        if not {"run_check", "patch_files", "git_status", "git_diff"} <= names:
            raise ValueError("optional definition missing")
        expected = request_body(config, selected, schemas, max_bytes=config.max_context_bytes)
        durations = []
        for _ in range(rounds):
            start = perf_counter_ns()
            selected, schemas, size = project()
            durations.append((perf_counter_ns() - start) / 1_000_000)
            if size != len(expected) or request_body(config, selected, schemas) != expected:
                raise ValueError("request body or byte count changed")
    return {"wire_api": protocol, "request_bytes": len(expected),
            "body_sha256": hashlib.sha256(expected).hexdigest(), "messages": len(history),
            "median_ms": round(statistics.median(durations), 3),
            "p95_ms": round(sorted(durations)[math.ceil(rounds * 0.95) - 1], 3)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=31)
    args = parser.parse_args()
    if not 1 <= args.rounds <= 1000:
        parser.error("--rounds must be between 1 and 1000")
    with TemporaryDirectory() as workspace:
        rows = [run(Path(workspace).resolve(), api, args.rounds)
                for api in ("chat_completions", "messages", "responses")]
    print(json.dumps({"offline": True, "rounds": args.rounds, "rows": rows}, indent=2))


if __name__ == "__main__":
    main()
