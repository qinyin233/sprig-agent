"""Pinned Commander.js regressions. Use original Node tests in an external verifier."""

from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
import re
import sys
import tarfile
from types import MappingProxyType
import urllib.request

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parents[2]
CASES = json.loads((ROOT / "cases.json").read_text("utf-8"))
SOURCE = "tj/commander.js"
PINS = {
    "base": ("97411c66e29260bff2a0de6c73185336ad6fd7fa",
             "e9dfb6c1c88407497756da95f33a66564c1017090bfdf39267713adef96c4023",
             "34429217e3ad918bfc5f27cfab494d9dca21627c8fd6072923d8e1f3de97bb30"),
    "reference": ("1536d5bb9da38d1d94926aedfa31c8ece1f7dce5",
                  "2a9c73d9142b191d198b203d704cf18d240ccc3e1975740021793508587d35d8",
                  "b110b9b87c5dece04898a4e1fc1aa639483e8394cb017cb4255f0b0f44b07d89"),
}
SOURCES = ("index.js", "lib/argument.js", "lib/command.js", "lib/error.js",
           "lib/help.js", "lib/option.js", "lib/suggestSimilar.js")
INPUTS = {*SOURCES, "Readme.md", "LICENSE", "package.json", "typings/index.d.ts",
          "tests/testHelpers.js", *CASES["commander"]["tests"]}
MAX_ARCHIVE = 2 * 1024 * 1024
INSTRUCTIONS = (" Change the existing JavaScript library source only. Keep tests, documentation, package metadata "
                "and types unchanged. Use the configured fixed check for acceptance. The workspace contains "
                "pre-fix tests while the external verifier also checks the requested changes. No npm install, "
                "network access or external files are needed.")


def unpack(data, pin, digest):
    commit, expected, snapshot = pin
    if len(data) > MAX_ARCHIVE or hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("Commander archive differs from the pin")
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for i, member in enumerate(archive, 1):
            prefix, _, name = member.name.partition("/")
            if i > 1024 or prefix != "commander.js-" + commit:
                raise ValueError("unexpected Commander archive structure")
            if name not in INPUTS:
                continue
            if not member.isfile() or name in files or not 0 <= member.size <= 524288:
                raise ValueError("unexpected Commander archive member")
            body = archive.extractfile(member).read(member.size + 1)
            if len(body) != member.size:
                raise ValueError("incomplete Commander file")
            files[name] = body
    if set(files) != INPUTS or digest(files) != snapshot:
        raise ValueError("Commander source inventory differs from the pin")
    return files


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("unexpected source redirect")


def fetch(root, digest):
    from sprig_agent.filesystem import Directory
    root = root.absolute()
    if root.exists() or root.is_symlink() or not root.parent.is_dir() or root.resolve().is_relative_to(REPO):
        raise ValueError("use a new external fixture directory with an existing parent")
    opener = urllib.request.build_opener(NoRedirect)
    archives = {}
    for phase, pin in PINS.items():
        url = f"https://codeload.github.com/{SOURCE}/tar.gz/{pin[0]}"
        with opener.open(url, timeout=60) as response:
            if response.geturl() != url:
                raise ValueError("unexpected source URL")
            data = response.read(MAX_ARCHIVE + 1)
        unpack(data, pin, digest)
        archives[phase + ".tar.gz"] = data
    if sys.platform == "win32":
        from sprig_agent.windows import private_directory
        private_directory(root)
    else:
        root.mkdir(mode=0o700)
    with Directory(root) as directory:
        directory.check_private()
        for name, data in archives.items():
            directory.write_new(name, data, private=True)
    return {"success": True, "scope": "verified public source only", "repository": SOURCE,
            "commits": [pin[0] for pin in PINS.values()]}


def load(root, phase, digest):
    from sprig_agent.filesystem import Directory
    pin = PINS[phase]
    with Directory(root) as directory:
        directory.check_private()
        return unpack(directory.read(phase + ".tar.gz", MAX_ARCHIVE, private=True), pin, digest)


class CommanderTask:
    def __init__(self, root, key, common, inventory):
        self.common = common
        self.bench = common.fixture.bench
        self.inventory = inventory
        self.root = root
        self.spec = spec = CASES[key]
        self.case = {"id": key, "language": "javascript", "category": "repository-bug",
                     "task": spec["prompt"] + INSTRUCTIONS}
        self.files = MappingProxyType(load(root, "base", self.bench.suite.digest))
        reference = load(root, "reference", self.bench.suite.digest)
        contract = {k: spec[k] for k in ("count", "suite", "missing")}
        contract["tests"] = spec["tests"] + spec["additional"]
        contract["protected"] = {name: hashlib.sha256(body).hexdigest() for name, body in self.files.items()
                                 if name not in SOURCES}
        contract["sources"] = SOURCES
        bundle = {"upstream/" + name: reference[name] for name in ("LICENSE", "tests/testHelpers.js", *spec["tests"])}
        bundle["upstream/package.json"] = self.files["package.json"]
        for name in spec["additional"]:
            bundle["upstream/" + name] = (ROOT / "contracts" / name.removeprefix("tests/stability-")).read_bytes()
        bundle["contract.json"] = json.dumps(contract, sort_keys=True).encode()
        for dep in (ROOT / "oracle.py", ROOT / "reporter.mjs", ROOT.parent / "inventory.py",
                    ROOT.parent / "supervised_worker.py"):
            bundle[dep.name] = dep.read_bytes()
        for path in (REPO / "src").rglob("*.py"):
            bundle["runner/" + path.relative_to(REPO / "src").as_posix()] = path.read_bytes()
        self.oracle = MappingProxyType(bundle)
        self.metadata = {
            "protocol": 1, "repository": SOURCE, "reference_prs": spec["pr"],
            "base_commit": PINS["base"][0], "base_sha256": PINS["base"][2],
            "acceptance_commit": PINS["reference"][0], "acceptance_snapshot_sha256": PINS["reference"][2],
            "task_sha256": hashlib.sha256(self.case["task"].encode()).hexdigest(),
            "snapshot_files": len(self.files), "expected_checks": spec["count"],
            "collection_sha256": spec["suite"], "verifier_parts": self.bench.suite.verifier_parts(self.oracle),
            "comparison_lock_sha256": hashlib.sha256((REPO / "uv.lock").read_bytes()).hexdigest(),
            "adapter_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}

    def bundle(self, parent, case):
        drivers = ["scripts/benchmark-repository-task.py", "scripts/benchmark-tasks.py", "scripts/benchmark-edit-repo.py",
                   "benchmarks/repositories/click/task.py", "benchmarks/repositories/inventory.py",
                   "benchmarks/coding/suite.py", "pyproject.toml", "uv.lock"]
        drivers.extend("benchmarks/repositories/commander/" + name for name in
                       ("cases.json", "task.py", "oracle.py", "reporter.mjs"))
        drivers.extend("benchmarks/repositories/commander/contracts/" + name.removeprefix("tests/stability-")
                       for name in self.spec["additional"])
        return self.common.verified_bundle(self, parent, case, drivers)

    def post_check(self, result):
        if result.get("approved") is False:
            return {"status": "rejected"}
        try:
            data = self.inventory.decode(result)
            node = data.pop("node")
            if not isinstance(node, str) or not re.fullmatch(r"v[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}", node):
                raise ValueError
            report = self.inventory.post_check({**result, "output": json.dumps(data)}, self.spec)
            if report["status"] in ("passed", "failed"):
                return {**report, "node": node}
        except (KeyError, TypeError, ValueError, RecursionError):
            pass
        return {"status": "incomplete"}

    def self_test(self):
        from sprig_agent.config import Config
        from sprig_agent.tools import Tools
        results = []
        for phase in PINS:
            with self.bench.disposable() as parent:
                root = parent / "workspace"
                source = load(self.root, phase, self.bench.suite.digest)
                self.bench.suite.seed(root, {**self.files, **{key: source[key] for key in SOURCES}})
                argv, _, intact = self.bundle(parent, self.case)
                # The explicit --self-test action covers only these two pinned verifier runs.
                with closing(Tools(Config(root, "offline-calibration"), lambda _: intact())) as tools:
                    result = tools.run(list(argv), timeout=30)
                report = self.post_check(result)
                expected = self.spec["missing"] if phase == "base" else []
                if (not intact() or report["status"] != ("failed" if expected else "passed")
                        or report["failed"] != expected or report["other_failures"] or report["skipped"]):
                    raise ValueError("Commander calibration differs from the pinned test inventory")
                results.append({"phase": phase, **report})
        return {"scope": "Commander calibration only, no model", "case": self.case["id"], "success": True,
                "results": results, "repository_task": self.metadata}
