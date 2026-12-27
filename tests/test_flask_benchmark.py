"""Fail-closed validation and adapter separation without network or a Flask runtime."""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("flask_driver", REPO / "scripts/benchmark-repository-task.py")
driver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(driver)
task = driver.flask_module("task")
oracle = driver.repository_module("inventory")


class FlaskOracleTests(unittest.TestCase):
    def setUp(self):
        names = ["case", "existing", "private identifier"]
        self.inventory = {"count": len(names), "missing": ["case"],
                          "suite": hashlib.sha256("\n".join(sorted(names)).encode()).hexdigest()}
        self.rows = {name: "passed" for name in names}

    def result(self, code=0, rows=None, **extra):
        return {"approved": True, "returncode": code, "output": json.dumps(self.rows if rows is None else rows), **extra}

    def test_exact_inventory_and_consistent_exit_required(self):
        report = oracle.validate(self.result(), self.inventory)
        self.assertTrue(report["passed"])
        self.assertEqual(oracle.post_check(self.result(rows=report), self.inventory)["status"], "passed")
        for value in (self.result(1), self.result(rows={}), self.result(rows={**self.rows, "more": "passed"}),
                      self.result(rows={**self.rows, "existing": True}), self.result(rows={"a": 1, "b": 2, "c": 3}),
                      self.result(output='{"case":"passed",' + json.dumps(self.rows)[1:]),
                      self.result(output_truncated=True), self.result(timed_out=True), self.result(output_limited=True),
                      self.result(code=False), self.result(output="x" * 65537)):
            with self.subTest(value=list(value)), self.assertRaises(ValueError):
                oracle.validate(value, self.inventory)

    def test_count_skips_and_unknown_regressions_without_releasing_candidate_text(self):
        rows = {"case": "failed", "existing": "skipped", "private identifier": "failed"}
        report = oracle.validate(self.result(1, rows), self.inventory)
        self.assertFalse(report["passed"])
        self.assertEqual(report["failed"], ["case"])
        self.assertEqual((report["skipped"], report["other_failures"]), (1, 1))
        self.assertNotIn("private", json.dumps(report))
        self.assertEqual(oracle.post_check(self.result(1, report), self.inventory)["status"], "failed")
        self.assertFalse(oracle.validate(self.result(rows={**self.rows, "existing": "skipped"}), self.inventory)["passed"])
        for change in ({"failed": ["other"]}, {"failed": ["case", "case"]}, {"passed": True},
                       {"collected": 4}, {"checks_passed": True}, {"other_failures": 0},
                       {"extra": "sensitive"}, {"schema": 1.0}, {"skipped": -1}):
            bad = self.result(1, {**report, **change})
            self.assertEqual(oracle.post_check(bad, self.inventory), {"status": "incomplete"})
        self.assertEqual(oracle.post_check({"approved": False}, self.inventory), {"status": "rejected"})
        for bad in (self.result(1, report, approved=None), self.result(0, report), self.result(1, report, outcome="error")):
            self.assertEqual(oracle.post_check(bad, self.inventory), {"status": "incomplete"})

    def test_verify_archive_before_extraction_and_expanded_inventory_after(self):
        def archive(name, *, link=False):
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode="w:gz") as tf:
                entry = tarfile.TarInfo(name)
                if link:
                    entry.type, entry.linkname = tarfile.SYMTYPE, "../elsewhere"
                else:
                    entry.size = 4
                tf.addfile(entry, io.BytesIO(b"test"))
            data = stream.getvalue()
            return data, ("id", hashlib.sha256(data).hexdigest(), expected)

        digest = driver.bench.suite.digest
        files = {"src/flask/main.py": b"test"}
        expected = digest(files)
        name = "flask-id/src/flask/main.py"
        data, pin = archive(name)
        self.assertEqual(task.unpack(data, pin, digest), files)
        for raw, test_pin in ((data + b"bad", pin), (data, (*pin[:2], "f" * 64)), archive(name, link=True),
                              archive("flask-id/../main.py"), archive("flask-id/src\\bad.py"), archive("other/name")):
            with self.assertRaises(ValueError):
                task.unpack(raw, test_pin, digest)

    def test_reference_not_staged_and_guard_covers_external_checks(self):
        base = {"src/flask/main.py": b"original"}
        fixed = {"src/flask/main.py": b"private solution", "tests/test_config.py": b"# upstream regression",
                 "CHANGES.rst": b"solution log"}
        with (tempfile.TemporaryDirectory() as temp, patch.object(task, "load", side_effect=[base, fixed]),
              patch.object(task, "version", return_value="fixture")):
            adapter = task.FlaskTask(Path(temp), "flask-config", driver.task_module, oracle)
            self.assertEqual(dict(adapter.files), base)
            self.assertNotIn("upstream/src/flask/main.py", adapter.oracle)
            self.assertNotIn("upstream/CHANGES.rst", adapter.oracle)
            argv, _, intact = adapter.bundle(Path(temp), adapter.case)
            self.assertTrue(intact())
            self.assertEqual(argv[1:3], ("-I", "-B"))
            target = Path(argv[-1]).parent / "upstream/tests/test_config.py"
            target.write_bytes(b"x" * target.stat().st_size)
            self.assertFalse(intact())

    def test_layout_protocol_keeps_the_same_task_and_a_separate_verified_inventory(self):
        base = {"src/flask/cli.py": b"# original\n"}
        fixed = {"src/flask/cli.py": b"# solution\n", "tests/test_cli.py": b"# pinned checks\n"}
        metadata = []
        for key, number, count in (("flask-routes", 1, 9), ("flask-routes-v2", 2, 14)):
            with (tempfile.TemporaryDirectory() as temp, patch.object(task, "load", side_effect=[base, fixed]),
                  patch.object(task, "version", return_value="fixture")):
                adapter = task.FlaskTask(Path(temp), key, driver.task_module, oracle)
                self.assertEqual(dict(adapter.files), base)
                meta = adapter.metadata
                self.assertEqual((meta["protocol"], meta["expected_checks"]), (number, count))
                metadata.append(meta)
                self.assertIn("upstream/route_contract.py", adapter.oracle)
                self.assertNotIn("upstream/src/flask/cli.py", adapter.oracle)
                argv, _, intact = adapter.bundle(Path(temp), adapter.case)
                extra = Path(argv[-1]).parent / "upstream/route_layout.py"
                self.assertEqual(extra.is_file(), number == 2)
                self.assertTrue(intact())
                if extra.exists():
                    extra.write_bytes(b"x" * extra.stat().st_size)
                    self.assertFalse(intact())
        a, b = metadata
        for key in ("base_sha256", "acceptance_snapshot_sha256", "task_sha256", "comparison_lock_sha256"):
            self.assertEqual(a[key], b[key])
        self.assertNotEqual(a["collection_sha256"], b["collection_sha256"])

    def test_layout_protocol_reports_new_regressions_only_as_counts(self):
        contract = task.CASES["flask-routes-v2"]
        self.assertEqual(contract["count"], 14)
        self.assertEqual(len(contract["missing"]), 7)
        self.assertTrue(set(task.CASES["flask-routes"]["missing"]) < set(contract["missing"]))
        self.assertFalse(any("test_plain_table_alignment" in name for name in contract["missing"]))
        report = {"schema": 1, "passed": False, "collected": 14, "checks_passed": 9, "skipped": 0,
                  "failed": [name for name in contract["missing"] if name.startswith("route_layout.py")],
                  "other_failures": 2}
        result = oracle.post_check(self.result(1, report), contract)
        self.assertEqual((result["status"], result["checks_passed"], result["other_failures"]), ("failed", 9, 2))
        self.assertEqual(oracle.post_check(self.result(1, report), task.CASES["flask-routes"])["status"], "incomplete")

    def test_no_credentials_or_client_access_for_fetch_prepare_or_self_test(self):
        base = ["repository-task", "--repository", "flask-config", "--fixture", "fixture"]
        for mode in (["--fetch"], ["--self-test"], ["--prepare", "fixture-copy"]):
            with (patch.object(sys, "argv", base + mode), patch.object(sys, "version_info", (3, 11)),
                  patch.object(driver, "environment_api_key") as key, patch.object(driver, "load_mini") as mini,
                  patch.object(driver, "prepare", return_value={"success": True}),
                  patch.object(driver, "flask_module") as module, redirect_stdout(io.StringIO())):
                module.return_value.fetch.return_value = {"success": True}
                module.return_value.FlaskTask.return_value.self_test.return_value = {"success": True}
                self.assertEqual(driver.main(), 0)
                key.assert_not_called()
                mini.assert_not_called()

    def test_both_clients_use_same_pinned_task_and_independent_post_check(self):
        for client in ("mini", "sprig"):
            args = ["repository-task", "--repository", "flask-routes", "--fixture", "fixture", "--client", client,
                    "--run", "--model", "fixture", "--independent-post-check"]
            with (patch.object(sys, "argv", args), patch.object(sys, "version_info", (3, 11)),
                  patch.object(driver, "environment_api_key", return_value="fixture"),
                  patch.object(driver, "flask_module") as module, patch.object(driver, "load_mini") as mini,
                  patch.object(driver.bench, "run_case") as run, patch.object(sys.stdin, "isatty", return_value=True),
                  patch("importlib.metadata.version", return_value="8.4.2"), patch("builtins.print"),
                  patch.object(sys.stdout, "isatty", return_value=True), redirect_stderr(io.StringIO())):
                actual = run if client == "sprig" else mini.return_value.run_case
                actual.return_value = {"acceptance_passed": False}
                self.assertEqual(driver.main(), 1)
                adapter = module.return_value.FlaskTask.return_value
                self.assertEqual(actual.call_args.args[0], adapter.case)
                self.assertIs(actual.call_args.kwargs["post_check"], adapter.post_check)
                if client == "mini":
                    self.assertEqual(actual.call_args.kwargs["environment_lock"], task.ROOT / "uv.lock")
                else:
                    mini.assert_not_called()
