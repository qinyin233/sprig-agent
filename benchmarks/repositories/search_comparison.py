"""Compare two search sequences using fixed localhost replies and pinned source."""

import argparse
from contextlib import closing
import hashlib
from itertools import product
import json
from pathlib import Path

from benchmarks.repositories.requests import task as requests
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


QUERIES = {
    "click": ("No such command", "No such option:", "Did you mean {possibility}", "possibilities = get_close_matches"),
    "requests": ("CompatJSONDecodeError.__init__", "raise RequestsJSONDecodeError", "raise InvalidJSONError",
                 "raise ConnectionError(err, request=request)"),
}


def measure(root, files, queries, api, stream):
    def request_read(body):
        hint, = next(item["match_symbols"] for item in values(body) if item.get("match_symbols"))
        args = {"path": hint["path"], "symbol": hint["symbol"]}
        return answer(api, stream, calls=[("read", "read_file", args)])

    responses, captured = [], []
    for query in queries:
        args = {"path": "src", "pattern": query, "literal": True, "glob": "*.py"}
        combined = {**args, "output_mode": "symbols", "matches_per_file": 8}
        responses.extend([answer(api, stream, calls=[("find", "grep", args)]), request_read,
                          answer(api, stream, text="Inspected."),
                          answer(api, stream, calls=[("find", "grep", combined)]),
                          answer(api, stream, text="Inspected.")])
    totals = {mode: dict(requests=0, request_bytes=0, tool_bytes=0) for mode in ("grep_then_read", "symbols")}
    with backend(api, responses, captured, stream=stream) as url:
        cfg = Config(root, "fixture", wire_api=api, base_url=url, stream=stream, max_steps=3, proxy="direct")
        for query in queries:
            expected = None
            for mode, count in (("grep_then_read", 3), ("symbols", 2)):
                start = len(captured)
                with closing(Tools(cfg, lambda _: False)) as tools:
                    history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Inspect: " + query)
                validate_history(history)
                sent = captured[start:]
                if not done or len(sent) != count:
                    raise ValueError("unexpected search sequence")
                # Compare exactly what reached the last HTTP request.
                if mode == "symbols":
                    result = next(r for r in values(sent[-1]["body"]) if r.get("output_mode") == mode and "files" in r)
                    row, = result["files"]
                    hit, = row["hits"]
                else:
                    row = hit = next(r for r in values(sent[-1]["body"]) if "symbol_complete" in r and "content" in r)
                if not hit["symbol_complete"] or not row["read_id"] or row["sha256"] != hashlib.sha256(files[row["path"]]).hexdigest():
                    raise ValueError("incomplete or unversioned method")
                observed = row["path"], row["content"], hit["symbol"]
                if expected is not None and observed != expected:
                    raise ValueError("source differs between search sequences")
                expected = observed
                totals[mode]["requests"] += count
                totals[mode]["request_bytes"] += sum(item["bytes"] for item in sent)
                totals[mode]["tool_bytes"] += sum(len(item["content"].encode()) for item in history if item["role"] == "tool")
    return {"api": api, "stream": stream, **totals}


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
            report[name] = [measure(root, files, QUERIES[name], api, stream)
                            for api, stream in product(("chat_completions", "messages", "responses"), (False, True))]
            if any((root / path).read_bytes() != raw for path, raw in files.items()):
                raise ValueError("source changed during the comparison")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
