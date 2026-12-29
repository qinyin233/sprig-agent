"""Compare joint and independent scheduling on the same local two-turn workload."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import statistics
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.investigation_command import parse, run
from sprig_agent.provider import Provider
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer
from tests.test_native_protocols import backend

API = "chat_completions"


def sample(root, *, joint, delay):
    # One slow request in each task. They can overlap only with independent scheduling.
    traces, captured, approved = {}, [], []
    started = threading.Barrier(2, timeout=8)

    def reply(body):
        who = "alpha" if "inspect alpha" in json.dumps(body) else "beta"
        first = bool(body.get("tools"))
        if first:
            started.wait()
        before = time.perf_counter()
        if (who == "alpha") == first:
            time.sleep(delay)
        traces[(who, first)] = (before, time.perf_counter())
        if first:
            return answer(API, False, calls=[("read", "read_file", {"path": who + "/file.py"})])
        return answer(API, False, text=f"checked {who}")

    tasks = parse(" --also ".join(f"--path {name} --requests 2 inspect {name}" for name in ("alpha", "beta")))
    with backend(API, [reply] * 4, captured) as url:
        cfg = Config(root, "fixture", proxy="direct", wire_api=API, base_url=url, stream=False, read_only=True,
                     explore_enabled=True, explore_parallelism=2, max_session_requests=4,
                     max_session_request_bytes=2_000_000 if joint else None)

        def approve(prompt):
            scopes = ("alpha", "beta")
            if len(approved) >= len(scopes):
                raise RuntimeError("unexpected approval")
            name = scopes[len(approved)]
            if (not prompt.startswith(f'EXPLORE "{name}" with fixture at {url}\nUp to 2 extra')
                    or f'Task: "inspect {name}"' not in prompt):
                raise RuntimeError("unexpected approval")
            approved.append(name)
            return True

        with closing(Tools(cfg, approve)) as tools:
            agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
            start = time.perf_counter()
            _, rows = run(agent, None, tasks)
            elapsed = time.perf_counter() - start
            usage = agent.usage_ledger.report()
    sent = sum(row["bytes"] for row in captured)
    if (len(approved) != 2 or len(captured) != 4 or len(traces) != 4 or usage["attempts"] != 4
            or usage["request_bytes"] != sent or usage["pending_request"]
            or [row.get("findings") for row in rows] != ["checked alpha", "checked beta"]):
        raise RuntimeError("unexpected dispatch, usage or result")
    a, b = traces["alpha", True], traces["beta", False]
    overlap = max(0, min(a[1], b[1]) - max(a[0], b[0]))
    return {"elapsed_ms": round(1000 * elapsed, 2), "overlap_ms": round(1000 * overlap, 2),
            "requests": len(captured), "request_bytes": sent}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=5, choices=range(1, 21))
    parser.add_argument("--delay-ms", type=int, default=500)
    args = parser.parse_args()
    if not 1 <= args.delay_ms <= 5000:
        parser.error("--delay-ms must be between 1 and 5000")
    runs = {"joint": [], "independent": []}
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        for name in ("alpha", "beta"):
            (root / name).mkdir()
            (root / name / "file.py").write_bytes(b"def value(): return 42\n")
        for i in range(args.repeats):
            for mode in (runs if i % 2 == 0 else reversed(runs)):
                runs[mode].append(sample(root, joint=mode == "joint", delay=args.delay_ms / 1000))
    medians = {mode: statistics.median(r["elapsed_ms"] for r in values) for mode, values in runs.items()}
    print(json.dumps({"delay_ms": args.delay_ms, "median_ms": medians, "samples": runs}, indent=2))


if __name__ == "__main__":
    main()
