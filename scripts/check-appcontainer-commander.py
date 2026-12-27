"""Run the pinned Commander.js regression suite on two disposable Windows snapshots."""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile

from sprig_agent.cli import approve
from sprig_agent.config import Config
from sprig_agent.tools import Tools

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "benchmarks" / "repositories" / "commander"))
import task


def digest(files):
    output = hashlib.sha256()
    for name, body in sorted(files.items()):
        output.update(name.encode("utf-8") + b"\0" + body)
    return output.hexdigest()


def check(root, phase, reference, command):
    spec = task.CASES["commander"]
    files = task.load(root, phase, digest)
    with tempfile.TemporaryDirectory() as temporary:
        workspace = Path(temporary).resolve()
        for name in (*task.SOURCES, "package.json", "tests/testHelpers.js", *spec["tests"], *spec["additional"]):
            target = workspace / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if name in spec["additional"]:
                data = (task.ROOT / "contracts" / target.name.removeprefix("stability-")).read_bytes()
            else:
                data = (reference if name.startswith("tests/") else files)[name]
            target.write_bytes(data)
        config = Config(workspace, "offline", command_sandbox="appcontainer",
                        sandbox_sources=("lib", "index.js", "package.json", "tests"), checks=(command,),
                        model_commands="checks-only", timeout=45, max_output=120000)
        with closing(Tools(config, approve)) as tools:
            result = tools.execute("run_check", {"index": 1})
        if not result.get("approved") or result.get("error"):
            raise ValueError(result.get("error", "check declined"))
        counts = re.findall(r"^# (tests|pass|fail|cancelled|skipped|todo) (\d+)\s*$", result.get("output", ""), re.M)
        values = {key: int(value) for key, value in counts}
        expected = len(spec["missing"]) if phase == "base" else 0
        complete = (len(counts) == 6 and values == {"tests": spec["count"], "pass": spec["count"] - expected,
                    "fail": expected, "cancelled": 0, "skipped": 0, "todo": 0}
                    and result.get("returncode") == (1 if expected else 0)
                    and not any(result.get(key) for key in ("timed_out", "output_limited", "output_truncated")))
        print(json.dumps({"phase": phase, "matched_expected_counts": complete, "counts": values}))
        if not complete:
            raise ValueError("the expected test counts were not confirmed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", required=True, type=Path)
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("requires native Windows")
    spec = task.CASES["commander"]
    command = ("node", "--preserve-symlinks", "--preserve-symlinks-main", "--experimental-test-isolation=none",
               "--test", "--test-reporter=tap", *spec["tests"], *spec["additional"])
    try:
        ref = task.load(args.fixture, "reference", digest)
        for phase in ("base", "reference"):
            check(args.fixture, phase, ref, command)
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
