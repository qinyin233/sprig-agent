"""Exercise Commander setup, workspace separation and strict post-checks without downloading code."""

import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
from contextlib import redirect_stdout
import unittest
from unittest.mock import patch

from tests.test_repository_task import driver


task = driver.repository_module("commander/task")
oracle = driver.repository_module("commander/oracle")
inventory = driver.repository_module("inventory")


def fake_source():
    return {name: ("// " + name).encode() for name in task.INPUTS}


def adapter(folder, key="commander"):
    base, reference = fake_source(), fake_source()
    reference["index.js"] = b"not-for-the-workspace"
    with patch.object(task, "load", side_effect=[base, reference]):
        return task.CommanderTask(folder, key, driver.task_module, inventory)


class CommanderTests(unittest.TestCase):
    def test_combined_contract_is_exact_union_of_the_three_tasks(self):
        all_tasks = task.CASES["commander"]
        parts = [v for k, v in task.CASES.items() if k != "commander"]
        self.assertEqual(all_tasks["count"], 66)
        self.assertEqual(len(all_tasks["missing"]), 9)
        self.assertEqual(sum(item["count"] for item in parts), 66)
        for field in ("tests", "missing", "additional", "pr"):
            self.assertCountEqual(all_tasks[field], [name for part in parts for name in part[field]])

    def test_pinned_archive_checks_source_inventory_and_rejects_replacement_links(self):
        files = fake_source()
        digest = driver.bench.suite.digest

        def archive(link=False):
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode="w:gz") as bundle:
                for name, body in files.items():
                    entry = tarfile.TarInfo("commander.js-hash/" + name)
                    if link and name == "index.js":
                        entry.type, entry.linkname = tarfile.SYMTYPE, "../external"
                    else:
                        entry.size = len(body)
                    bundle.addfile(entry, io.BytesIO(body))
            data = stream.getvalue()
            return data, ("hash", hashlib.sha256(data).hexdigest(), digest(files))

        data, pin = archive()
        self.assertEqual(task.unpack(data, pin, digest), files)
        for raw, identity in ((data + b"x", pin), (data, (*pin[:2], "0" * 64)), archive(True)):
            with self.assertRaises(ValueError):
                task.unpack(raw, identity, digest)

    def test_prepared_workspace_never_receives_solution_and_verifier_fails_closed_on_tamper(self):
        with tempfile.TemporaryDirectory() as temp:
            case = adapter(Path(temp))
            target = Path(temp) / "copy"
            result = driver.prepare(target, case)
            self.assertEqual(result["fixture_sha256"], driver.bench.suite.digest(case.files))
            self.assertEqual(result["acceptance_argv"][1:3], ["-I", "-B"])
            self.assertEqual((target / "workspace/index.js").read_bytes(), fake_source()["index.js"])
            self.assertNotIn(b"not-for-the-workspace", case.oracle.values())
            self.assertFalse((target / "verification/upstream/index.js").exists())
            self.assertFalse((target / "workspace/tests/stability-globals.mjs").exists())
            self.assertEqual(len(list((target / "verification/upstream/tests").iterdir())), 7)
            _, _, intact = case.bundle(Path(temp), case.case)
            self.assertTrue(intact())
            reporter = Path(temp) / "verification/reporter.mjs"
            reporter.write_bytes(reporter.read_bytes().replace(b"failed", b"passed"))
            self.assertFalse(intact())

    def test_worker_copies_only_reviewed_library_paths_and_rejects_edited_tests_and_private_files(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp).resolve()
            case = adapter(folder)
            root, target = folder / "workspace", folder / "worker"
            target.mkdir()
            driver.bench.suite.seed(root, case.files)
            case.bundle(folder, case.case)
            (root / "unexpected.js").write_bytes(b"ignore")
            (root / "index.js").write_bytes(b"// proposed change")
            contract = json.loads(case.oracle["contract.json"])
            with patch.object(oracle, "ROOT", folder / "verification"):
                oracle.copy_inputs(root, target, contract)
                self.assertEqual((target / "index.js").read_bytes(), b"// proposed change")
                self.assertFalse((target / "unexpected.js").exists())
                test = root / "tests/testHelpers.js"
                test.write_bytes(b"// changed")
                with self.assertRaisesRegex(ValueError, "fixture changed"):
                    oracle.copy_inputs(root, target, contract)
                test.write_bytes(case.files["tests/testHelpers.js"])
                (root / ".sprigignore").write_bytes(b"index.js\n")
                from sprig_agent.tools import ToolError
                with self.assertRaisesRegex(ToolError, "excluded"):
                    oracle.copy_inputs(root, target, contract)

    def test_incomplete_reports_do_not_leak_values_or_claim_an_independent_pass(self):
        with tempfile.TemporaryDirectory() as temp:
            case = adapter(Path(temp))
        data = dict(node="v24.11.1", schema=1, passed=False, checks_passed=57, collected=66,
                    skipped=0, failed=case.spec["missing"], other_failures=0)

        def check(code=1, **overrides):
            return case.post_check({"returncode": code, "approved": True,
                                    "output": json.dumps({**data, **overrides})})

        self.assertEqual(check()["status"], "failed")
        self.assertEqual(check(0, checks_passed=66, failed=[], passed=True)["node"], "v24.11.1")
        self.assertEqual(case.post_check({"approved": False}), {"status": "rejected"})
        for report in (check(0), check(node="opaque"), check(node=True), check(checks_passed=58),
                       check(failed=["private output"] * 9), check(passed=True), check(extra="opaque")):
            self.assertEqual(report, {"status": "incomplete"})

    def test_no_model_or_credentials_for_offline_modes(self):
        for mode in (["--fetch"], ["--prepare", "copy"], ["--self-test"]):
            args = ["bench", "--repository", "commander", "--fixture", "fixture", *mode]
            with (patch.object(sys, "argv", args), patch.object(driver, "repository_module") as module,
                  patch.object(driver, "environment_api_key") as key, patch.object(driver, "load_mini") as mini,
                  patch.object(driver, "prepare", return_value={"success": True}), redirect_stdout(io.StringIO())):
                module.return_value.fetch.return_value = {"success": True}
                module.return_value.CommanderTask.return_value.self_test.return_value = {"success": True}
                self.assertEqual(driver.main(), 0)
                key.assert_not_called()
                mini.assert_not_called()

    def test_clients_share_approved_independent_check_without_pytest_dependency(self):
        for client in ("sprig", "mini", "pi", "opencode"):
            args = ["bench", "--repository", "commander-help", "--fixture", "fixture", "--run",
                    "--model", "fixture", "--client", client, "--independent-post-check"]
            fake = {"acceptance_passed": True, "independent_post_check": {"node": "v22.22.1"}}
            with (patch.object(sys, "argv", args), patch.object(driver, "repository_module") as module,
                  patch.object(driver, "environment_api_key", return_value="fixture"),
                  patch.object(sys.stdin, "isatty", return_value=True),
                  patch.object(driver.bench, "run_case", return_value=fake) as sprig,
                  patch("pi_task.run_case", return_value=fake) as pi,
                  patch("opencode_task.run_case", return_value=fake) as opencode,
                  patch.object(driver, "load_mini") as mini,
                  patch("importlib.metadata.version", side_effect=AssertionError("unexpected Python pin")),
                  redirect_stdout(io.StringIO()) as output, patch.object(sys.stdout, "isatty", return_value=True)):
                mini.return_value.run_case.return_value = fake
                self.assertEqual(driver.main(), 0)
                self.assertEqual(json.loads(output.getvalue())["node"], "v22.22.1")
                entry = {"sprig": sprig, "mini": mini.return_value.run_case, "pi": pi, "opencode": opencode}[client]
                case = module.return_value.CommanderTask.return_value
                self.assertIs(entry.call_args.kwargs["case_adapter"], case)
                self.assertIs(entry.call_args.kwargs["post_check"], case.post_check)
