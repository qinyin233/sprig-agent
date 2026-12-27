"""Run immutable upstream Node tests against the candidate's bounded library files."""

from contextlib import chdir, closing
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile

ROOT = Path(__file__).resolve().parent


def runtime(workspace):
    executable = "node.exe" if os.name == "nt" else "node"
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not Path(directory).is_absolute():
            continue
        candidate = Path(directory) / executable
        if candidate.is_file() and os.access(candidate, os.X_OK):
            node = candidate.resolve(strict=True)
            if not node.is_relative_to(workspace.parent):
                return node
    raise ValueError("requires a Node.js installation outside the candidate")


def copy_inputs(workspace, target, contract):
    from sprig_agent.config import Config
    from sprig_agent.tools import Tools

    config = Config(workspace, "offline-verifier", read_only=True, project_instructions=False)
    with closing(Tools(config, lambda _: False)) as tools:
        for name, expected in contract["protected"].items():
            body, _ = tools._read_validated(name, scan_limit=524288)
            if hashlib.sha256(body).hexdigest() != expected:
                raise ValueError("fixed fixture changed")
        for name in contract["sources"]:
            body, _ = tools._read_validated(name, scan_limit=524288)
            dest = target / name
            dest.parent.mkdir(exist_ok=True)
            dest.write_bytes(body)

    # Use the original relative imports unchanged. The source tree in the
    # worker contains only the fixed inputs and the candidate library files.
    for name in ["package.json", "tests/testHelpers.js", *contract["tests"]]:
        dest = target / name
        dest.parent.mkdir(exist_ok=True)
        dest.write_bytes((ROOT / "upstream" / name).read_bytes())
    (target / "reporter.mjs").write_bytes((ROOT / "reporter.mjs").read_bytes())


def verify():
    from inventory import decode, validate
    from supervised_worker import run_worker

    contract = json.loads((ROOT / "contract.json").read_text("utf-8"))
    workspace = Path.cwd().resolve()
    node = runtime(workspace)
    env = {name: value for name, value in os.environ.items() if name.upper() in {"SYSTEMROOT", "WINDIR"}}
    env["NODE_NO_WARNINGS"] = "1"
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory).resolve()
        copy_inputs(workspace, target, contract)
        argv = [str(node), "--permission", "--allow-fs-read=" + str(target),
                "--experimental-test-isolation=none", "--test",
                "--test-reporter=" + (target / "reporter.mjs").as_uri(), *contract["tests"]]
        with chdir(target):
            worker = run_worker(argv, env=env, timeout=20)
        payload = decode(worker)
        if (set(payload) != {"node", "rows"} or not isinstance(payload["node"], str)
                or not re.fullmatch(r"v[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}", payload["node"])):
            raise ValueError("unexpected test runtime")
        report = validate({**worker, "output": json.dumps(payload["rows"])}, contract)
        return {**report, "node": payload["node"]}


def main():
    sys.path[:0] = [str(ROOT / "runner"), str(ROOT)]
    try:
        result = verify()
    except (Exception, KeyboardInterrupt):
        result = {"passed": False, "reason": "verification_incomplete"}
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
