"""Verify the exact Flask test inventory. Export only bounded counts and fixed failure names."""

from contextlib import redirect_stderr, redirect_stdout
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
        for additional in ("route_contract.py", "route_layout.py"):
            if (upstream / additional).is_file():
                args.append(str(upstream / additional))
        outcomes = Outcomes()
        code = int(pytest.main(args, plugins=[outcomes]))
    if not outcomes.valid or code not in (0, 1):
        raise ValueError("incomplete collection")
    return code, outcomes.rows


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
            from inventory import validate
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
