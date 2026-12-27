"""Verify the exact Flask test inventory. Export only bounded counts and fixed failure names."""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
from importlib.metadata import version
import io
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent


class Discard(io.TextIOBase):
    def write(self, text):
        return len(text)


class Outcomes:
    def __init__(self):
        self.rows = {}
        self.valid = True

    def pytest_collection_finish(self, session):
        self.rows = {item.nodeid: "unknown" for item in session.items}
        self.valid = self.valid and len(self.rows) == len(session.items)

    def pytest_runtest_logreport(self, report):
        name = report.nodeid
        if name not in self.rows:
            self.valid = False
        elif report.failed:
            self.rows[name] = "failed"
        elif report.skipped:
            self.rows[name] = "skipped"
        elif report.when == "call" and report.passed and self.rows[name] == "unknown":
            self.rows[name] = "passed"


def worker(contract):
    if sys.version_info[:2] != (3, 11) or version("pytest") != "8.4.2" or version("Werkzeug") != "2.3.8":
        raise ValueError("unexpected test runtime")
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    for key in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_DEBUG", "PYTEST_CURRENT_TEST"):
        os.environ.pop(key, None)
    upstream = ROOT / "upstream"
    source = Path.cwd().resolve() / "src"
    with redirect_stdout(Discard()), redirect_stderr(Discard()):
        import pytest
        sys.path.insert(0, str(source))
        import flask
        if Path(flask.__file__).resolve() != source / "flask" / "__init__.py":
            raise ValueError("wrong candidate")
        args = ["-c", str(upstream / "pyproject.toml"), "--confcutdir", str(upstream),
                "-p", "no:cacheprovider", "--import-mode=prepend", "-q", str(upstream / contract["tests"])]
        if (upstream / "route_contract.py").is_file():
            args.append(str(upstream / "route_contract.py"))
        outcomes = Outcomes()
        code = int(pytest.main(args, plugins=[outcomes]))
    if not outcomes.valid or code not in (0, 1):
        raise ValueError("incomplete collection")
    return code, outcomes.rows


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate result key")
        result[key] = value
    return result


def decode(result):
    if (type(result.get("returncode")) is not int or result["returncode"] not in (0, 1)
            or any(result.get(key) for key in ("timed_out", "output_limited", "output_truncated", "error", "outcome"))
            or not isinstance(result.get("output"), str) or len(result["output"]) > 65536):
        raise ValueError("invalid process result")
    data = json.loads(result["output"], object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise ValueError("expected an object")
    return data


def validate(result, contract):
    """The supervisor derives counts and releases only predefined test names."""
    rows = decode(result)
    if (len(rows) != contract["count"] or any(len(name) > 1024 for name in rows)
            or hashlib.sha256("\n".join(sorted(rows)).encode()).hexdigest() != contract["suite"]
            or any(v not in ("passed", "failed", "skipped") for v in rows.values())):
        raise ValueError("unexpected test inventory")
    failed = {k for k, v in rows.items() if v == "failed"}
    skipped = sum(v == "skipped" for v in rows.values())
    if bool(result["returncode"]) != bool(failed):
        raise ValueError("inconsistent test return code")
    known = sorted(failed.intersection(contract["missing"]))
    return {"schema": 1, "passed": not failed and not skipped, "collected": len(rows),
            "checks_passed": len(rows) - len(failed) - skipped, "skipped": skipped, "failed": known,
            "other_failures": len(failed) - len(known)}


def post_check(result, contract):
    if result.get("approved") is False:
        return {"status": "rejected"}
    try:
        data = decode(result)
        count = contract["count"]
        if (result.get("approved") is not True or set(data) != {
                "schema", "passed", "collected", "checks_passed", "skipped", "failed", "other_failures"}
                or type(data["schema"]) is not int or data["schema"] != 1
                or any(type(data[key]) is not int or not 0 <= data[key] <= count
                       for key in ("collected", "checks_passed", "skipped", "other_failures"))
                or data["collected"] != count or not isinstance(data["failed"], list)
                or any(name not in contract["missing"] for name in data["failed"])
                or data["failed"] != sorted(set(data["failed"]))
                or data["checks_passed"] + len(data["failed"]) + data["other_failures"] + data["skipped"] != count
                or data["passed"] is not (data["checks_passed"] == count)
                or data["passed"] is not (result["returncode"] == 0)):
            raise ValueError
        return {"status": "passed" if data.pop("passed") else "failed", **data}
    except (KeyError, ValueError, TypeError, RecursionError):
        return {"status": "incomplete"}


def main():
    try:
        contract = json.loads((ROOT / "contract.json").read_text("utf-8"))
        if sys.argv[1:] == ["--worker"]:
            code, result = worker(contract)
        elif not sys.argv[1:]:
            sys.path[:0] = [str(ROOT / "runner"), str(ROOT)]
            from sprig_agent.config import Config
            from sprig_agent.policy import command_environment
            from supervised_worker import run_worker
            env = command_environment(Config(Path.cwd(), "offline-verifier"))
            argv = [sys.executable, "-I", "-B", str(ROOT / "oracle.py"), "--worker"]
            result = validate(run_worker(argv, env=env, timeout=20), contract)
            code = 0 if result["passed"] else 1
        else:
            raise ValueError
    except (Exception, KeyboardInterrupt):
        code, result = 1, {"passed": False, "reason": "verification_incomplete"}
    print(json.dumps(result, ensure_ascii=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
