"""Reproducible Flask tasks with external tests, separate fixtures and no solution in the workspace."""

import hashlib
from importlib.metadata import version
import io
import json
from pathlib import Path, PurePosixPath
import sys
import tarfile
from types import MappingProxyType
import urllib.request

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[2]
CASES = json.loads((ROOT / "cases.json").read_text(encoding="utf-8"))
CASES["flask-routes-v2"] = {**CASES["flask-routes"], **CASES["flask-routes-v2"]}
MAX_ARCHIVE = 2 * 1024 * 1024
MAX_FILE = 1024 * 1024
MAX_EXPANDED = 8 * 1024 * 1024
EXTRAS = {"pyproject.toml", "LICENSE.rst", "README.rst", "CHANGES.rst", "tox.ini", "requirements/tests.in"}
INSTRUCTIONS = (" Modify the library source in this workspace. Do not change tests, dependencies or the "
                "external verifier. Verify with the configured fixed acceptance command. No server or network is needed.")


def unpack(data, pin, digest):
    commit, checksum, snapshot = pin
    if len(data) > MAX_ARCHIVE or hashlib.sha256(data).hexdigest() != checksum:
        raise ValueError("Flask archive does not match its pin")
    files, total = {}, 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for index, member in enumerate(archive, 1):
            parts = PurePosixPath(member.name).parts
            if (index > 2000 or not parts or parts[0] != "flask-" + commit or ".." in parts
                    or "\\" in member.name or ":" in member.name):
                raise ValueError("unsafe Flask archive path")
            name = "/".join(parts[1:])
            if member.isdir() or not (name.startswith(("src/flask/", "tests/")) or name in EXTRAS):
                continue
            if not member.isfile() or name in files or not 0 <= member.size <= MAX_FILE:
                raise ValueError("unsupported Flask archive entry")
            total += member.size
            if total > MAX_EXPANDED:
                raise ValueError("oversized Flask source tree")
            body = archive.extractfile(member).read(member.size + 1)
            if len(body) != member.size:
                raise ValueError("incomplete Flask source file")
            files[name] = body
    if digest(files) != snapshot:
        raise ValueError("Flask source inventory differs from the pin")
    return files


def fetch(root, key, digest):
    from sprig_agent.filesystem import Directory
    root = root.absolute()
    if root.exists() or root.is_symlink() or not root.parent.is_dir() or root.resolve().is_relative_to(REPO):
        raise ValueError("use a new external fixture directory with an existing parent")
    case = CASES[key]
    files = {}
    for phase in ("base", "reference"):
        pin = case[phase]
        url = "https://codeload.github.com/pallets/flask/tar.gz/" + pin[0]
        with urllib.request.urlopen(url, timeout=60) as response:
            if response.geturl() != url:
                raise ValueError("unexpected source redirect")
            data = response.read(MAX_ARCHIVE + 1)
        unpack(data, pin, digest)
        files[phase + ".tar.gz"] = data
    if sys.platform == "win32":
        from sprig_agent.windows import private_directory
        private_directory(root)
    else:
        root.mkdir(mode=0o700)
    with Directory(root) as directory:
        directory.check_private()
        for name, data in files.items():
            directory.write_new(name, data, private=True)
    return {"success": True, "scope": "verified public source only", "case": key,
            "commits": [case[p][0] for p in ("base", "reference")]}


def load(root, case, phase, digest):
    from sprig_agent.filesystem import Directory
    if phase not in ("base", "reference"):
        raise ValueError("unknown Flask task phase")
    with Directory(root) as directory:
        directory.check_private()
        return unpack(directory.read(phase + ".tar.gz", MAX_ARCHIVE, private=True), case[phase], digest)


class FlaskTask:
    def __init__(self, root, key, common, oracle):
        self.common = common
        self.bench = common.fixture.bench
        self.validator = oracle
        self.spec = spec = CASES[key]
        self.root = root
        self.case = {"id": key, "language": "python", "category": "repository-bug",
                     "task": spec["prompt"] + INSTRUCTIONS}
        self.files = MappingProxyType(load(root, spec, "base", self.bench.suite.digest))
        reference = load(root, spec, "reference", self.bench.suite.digest)
        # Keep pinned tests, test data and licensing. Never stage fixed source
        # or the merged change log in a candidate or its verifier.
        bundle = {"upstream/" + name: data for name, data in reference.items()
                  if name.startswith("tests/") or name in ("pyproject.toml", "LICENSE.rst")}
        if key in ("flask-routes", "flask-routes-v2"):
            bundle["upstream/route_contract.py"] = (ROOT / "route_contract.py").read_bytes()
        if key == "flask-routes-v2":
            bundle["upstream/route_layout.py"] = (ROOT / "route_layout.py").read_bytes()
        contract = {field: spec[field] for field in ("tests", "count", "suite", "missing")}
        bundle["contract.json"] = json.dumps(contract, sort_keys=True).encode()
        bundle["oracle.py"] = (ROOT / "oracle.py").read_bytes()
        bundle["supervised_worker.py"] = (ROOT.parent / "supervised_worker.py").read_bytes()
        bundle["inventory.py"] = (ROOT.parent / "inventory.py").read_bytes()
        for path in (REPO / "src").rglob("*.py"):
            bundle["runner/" + path.relative_to(REPO / "src").as_posix()] = path.read_bytes()
        self.oracle = MappingProxyType(bundle)
        self.metadata = {
            "protocol": spec.get("protocol", 1), "repository": "pallets/flask", "issue": spec["issue"], "reference_pr": spec["pr"],
            "base_commit": spec["base"][0], "base_sha256": spec["base"][2],
            "acceptance_commit": spec["reference"][0], "acceptance_snapshot_sha256": spec["reference"][2],
            "task_sha256": hashlib.sha256(self.case["task"].encode()).hexdigest(),
            "snapshot_files": len(self.files), "expected_checks": spec["count"],
            "collection_sha256": spec["suite"], "verifier_parts": self.bench.suite.verifier_parts(self.oracle),
            "comparison_lock_sha256": hashlib.sha256((ROOT / "uv.lock").read_bytes()).hexdigest(),
            "adapter_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "comparison_environment_versions": {name: version(name) for name in
                ("sprig-agent", "mini-swe-agent", "litellm", "Werkzeug", "click", "pytest")}}

    def bundle(self, parent, case):
        drivers = ["scripts/benchmark-repository-task.py", "scripts/benchmark-tasks.py",
                   "scripts/benchmark-edit-repo.py", "benchmarks/repositories/click/task.py",
                   "benchmarks/coding/suite.py", "benchmarks/repositories/inventory.py", "pyproject.toml", "uv.lock"]
        drivers.extend("benchmarks/repositories/flask/" + name for name in
                       ("cases.json", "task.py", "route_contract.py", "oracle.py", "pyproject.toml", "uv.lock"))
        if "upstream/route_layout.py" in self.oracle:
            drivers.append("benchmarks/repositories/flask/route_layout.py")
        return self.common.verified_bundle(self, parent, case, drivers)

    def post_check(self, result):
        return self.validator.post_check(result, self.spec)

    def self_test(self):
        from sprig_agent.config import Config
        from sprig_agent.tools import Tools
        results = []
        for phase in ("base", "reference"):
            with self.bench.disposable() as parent:
                root = parent / "workspace"
                self.bench.suite.seed(root, load(self.root, self.spec, phase, self.bench.suite.digest))
                argv, _, intact = self.bundle(parent, self.case)
                # --self-test authorizes just these two fixed calibration commands.
                tools = Tools(Config(root, "offline-calibration"), lambda _: intact())
                try:
                    result = tools.run(list(argv), timeout=30)
                finally:
                    tools.close()
                report = self.post_check(result)
                expected = self.spec["missing"] if phase == "base" else []
                if (not intact() or report["status"] != ("failed" if expected else "passed")
                        or report["checks_passed"] != self.spec["count"] - len(expected)
                        or report["failed"] != expected or report["other_failures"] or report["skipped"]):
                    raise ValueError("Flask calibration differs from the published test inventory")
                results.append({"phase": phase, **report})
        return {"scope": "Flask calibration only, no model", "case": self.case["id"], "success": True,
                "results": results, "repository_task": self.metadata}
