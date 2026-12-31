"""Repository task preflights and result validation; no network or model calls."""

import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


driver = load("repository_task_driver", REPO / "scripts/benchmark-repository-task.py")
oracle = load("click_task_oracle", REPO / "benchmarks/repositories/click/oracle.py")


class RepositoryTaskTests(unittest.TestCase):
    def test_comparison_clients_refuse_sprig_fast_before_install_or_fixture_access(self):
        clients = REPO / "benchmarks/clients"
        with patch.object(sys, "path", [str(clients), *sys.path]):
            for name, dependency in (("pi", "installation"), ("opencode", "installation"), ("mini", "private_process")):
                module = load(name + "_fast_validation", clients / (name + "_task.py"))
                with self.subTest(name=name), patch.object(module, dependency) as setup:
                    with self.assertRaises(ValueError):
                        module.run_case({}, {"fast": True, "model": "fixture"}, case_adapter=None)
                    if name in {"pi", "opencode"}:
                        with self.assertRaises(ValueError):
                            module.run_case({}, {"reasoning_effort": "low", "model": "fixture"}, case_adapter=None)
                    setup.assert_not_called()

    def test_invalid_output_cap_is_rejected_before_credentials_or_fixture_access(self):
        for value in ("0", "-1", "65537"):
            with self.subTest(value=value), patch.object(sys, "argv", [
                "repository-task", "--run", "--fixture", "unused", "--max-tokens", value
            ]), patch.object(driver.task_module, "ClickTask") as adapter, \
                    patch.object(driver, "environment_api_key") as key, patch("sys.stderr", io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    driver.main()
                self.assertEqual(error.exception.code, 2)
                adapter.assert_not_called()
                key.assert_not_called()

    def test_invalid_request_timeout_is_rejected_before_fixture_or_model_access(self):
        for value in ("0", "-1", "121", "nan", "inf"):
            with self.subTest(value=value), patch.object(sys, "argv", [
                "repository-task", "--self-test", "--fixture", "unused", "--request-timeout", value
            ]), patch.object(driver.task_module, "ClickTask") as adapter, patch("sys.stderr", io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    driver.main()
                self.assertEqual(error.exception.code, 2)
                adapter.assert_not_called()

    def test_runtime_options_reach_the_sprig_loop_and_validate_before_fixture_access(self):
        argv = ["repository-task", "--run", "--fixture", "unused", "--request-timeout", "120",
                "--command-timeout", "60", "--request-deadline", "180", "--max-steps", "12",
                "--max-tokens", "2048", "--wire-api", "responses", "--stream", "--request-usage",
                "--check-before-task", "--check-after-edit", "--finish-on-checks", "--compact-context", "--syntax-guard",
                "--model-commands", "checks-only", "--max-output-recoveries", "2",
                "--focus-after-inspections", "3", "--fast", "--task-source-bytes", "8192",
                "--preserve-reasoning", "--recover-output-limit", "--independent-post-check", "--task-map-bytes", "2048"]
        with (patch.object(sys, "argv", argv), patch.object(sys, "version_info", (3, 12, 12)),
              patch.object(sys.stdin, "isatty", return_value=True), patch.object(sys.stdout, "isatty", return_value=True),
              patch.object(driver, "environment_api_key", return_value="fixture-private-marker"),
              patch("importlib.metadata.version", return_value="8.4.2"),
              patch.object(driver.task_module, "ClickTask", return_value=SimpleNamespace(case={})) as adapter,
              patch.object(driver.bench, "run_case", return_value={"acceptance_passed": False,
                           "independent_post_check": {"status": "passed"}}) as run, patch("builtins.print")):
            self.assertEqual(driver.main(), 1)
            adapter.assert_called_once()
            options = run.call_args.args[1]
            self.assertEqual((options["request_timeout"], options["timeout"], options["request_deadline"]), (120, 60, 180))
            self.assertEqual((options["max_steps"], options["max_tokens"], options["wire_api"]), (12, 2048, "responses"))
            self.assertEqual(options["task_map_bytes"], 2048)
            self.assertEqual(options["task_source_bytes"], 8192)
            self.assertEqual(options["model_commands"], "checks-only")
            self.assertEqual(options["max_output_recoveries"], 2)
            for flag in ("stream", "request_usage", "check_before_task", "check_after_edit", "finish_on_checks", "fast",
                         "compact_context", "preserve_reasoning", "recover_output_limit", "syntax_guard"):
                self.assertIs(options[flag], True)
            self.assertEqual(options["focus_after_inspections"], 3)
            self.assertIs(run.call_args.kwargs["post_check"], driver.click_post_check)
            self.assertTrue(callable(run.call_args.kwargs["emit_delta"]))
            with patch.object(sys, "argv", [flag for flag in argv if flag != "--fast"]
                              + ["--reasoning-effort", "low", "--fast-after-seconds", "120", "--fast-after-cutoff", "--fast-if-reasoning", "45",
                                 "--repair-source", "src/", "--check-source", "tests/test_cli.py"]):
                self.assertEqual(driver.main(), 1)
                self.assertEqual(run.call_args.args[1]["reasoning_effort"], "low")
                self.assertEqual(run.call_args.args[1]["fast_after_seconds"], 120)
                self.assertEqual(run.call_args.args[1]["fast_if_reasoning"], 45)
                self.assertTrue(run.call_args.args[1]["fast_after_cutoff"])
                self.assertEqual(run.call_args.args[1]["repair_source_paths"], ("src/",))
                self.assertEqual(run.call_args.args[1]["check_source_paths"], ("tests/test_cli.py",))
                self.assertIs(run.call_args.args[1]["fast"], False)
        for flags in (["--client", "mini", "--recover-output-limit"], ["--request-deadline", "nan"],
                      ["--finish-on-checks"], ["--client", "mini", "--check-after-edit", "--finish-on-checks"],
                      ["--task-source-bytes", "512"], ["--client", "opencode", "--task-source-bytes", "2048"],
                      ["--client", "opencode", "--fast"], ["--fast", "--thinking"],
                      ["--fast-after-cutoff"], ["--fast-after-cutoff", "--recover-output-limit", "--fast"],
                      ["--repair-source", "src/"], ["--check-source", "../private"],
                      ["--client", "opencode", "--check-source", "src/"],
                      ["--fast-if-reasoning", "-1"], ["--fast-if-reasoning", "2"],
                      ["--client", "opencode", "--stream", "--fast-if-reasoning", "5"],
                      ["--stream", "--fast", "--fast-if-reasoning", "3"],
                      ["--fast-after-seconds", "-1"], ["--fast-after-seconds", "86401"],
                      ["--fast", "--fast-after-seconds", "1"], ["--client", "pi", "--fast-after-seconds", "1"],
                      ["--fast", "--reasoning-effort", "low"], ["--reasoning-effort", "invalid"],
                      ["--client", "pi", "--reasoning-effort", "low"],
                      ["--focus-after-inspections", "-1"], ["--client", "pi", "--focus-after-inspections", "2"],
                      ["--max-output-recoveries", "2"], ["--max-output-recoveries", "4"],
                      ["--recover-output-limit", "--max-output-recoveries", "2"],
                      ["--client", "mini", "--task-map-bytes", "1024"],
                      ["--client", "mini", "--syntax-guard"],
                      ["--client", "pi", "--model-commands", "ask"],
                      ["--client", "opencode", "--check-before-task"],
                      ["--client", "opencode", "--thinking"],
                      ["--client", "opencode", "--model-commands", "checks-only"],
                      ["--client", "opencode", "--wire-api", "messages"],
                      ["--client", "mini", "--model-commands", "checks-only"],
                      ["--client", "pi", "--thinking"], ["--client", "pi", "--check-before-task"],
                      ["--client", "pi", "--wire-api", "messages"], ["--client", "pi", "--request-usage", "--stream"],
                      ["--command-timeout", "0"], ["--request-usage"]):
            with (self.subTest(flags=flags), patch.object(sys, "argv", argv[:4] + flags),
                  patch.object(driver.task_module, "ClickTask") as adapter, patch("sys.stderr", io.StringIO()),
                  self.assertRaises(SystemExit) as stopped):
                try:
                    driver.main()
                finally:
                    adapter.assert_not_called()
            self.assertEqual(stopped.exception.code, 2)

    def test_independent_post_check_does_not_replace_the_original_outcome_or_run_model_tools(self):
        for approved in (True, False):
            asks, seen = [], []

            class TruncatedProvider:
                def __init__(self, config):
                    pass

                def complete(self, messages, tools):
                    seen.append(1)
                    raise driver.bench.ProviderError("fixture output limit", code="output_limit")

            with self.subTest(approved=approved):
                report = driver.bench.run_case(driver.bench.suite.cases()["py-interval"], {
                    "model": "fixture", "request_timeout": 120, "timeout": 60, "request_deadline": 180,
                    "max_steps": 1, "recover_output_limit": True,
                }, provider_factory=TruncatedProvider, confirm=lambda description: asks.append(description) or approved,
                    post_check=lambda result: {"status": "fixture", "approved": result.get("approved")})
                self.assertEqual(report["outcome"], "provider_error")
                self.assertFalse(report["acceptance_passed"])
                self.assertEqual(report["approvals"]["requests"], 0)
                self.assertEqual(report["independent_post_check"], {"status": "fixture", "approved": approved})
                self.assertEqual(len(asks), 1)
                self.assertEqual(len(seen), 1)
                self.assertEqual(report["tools"], [])
                self.assertEqual((report["request_timeout_seconds"], report["command_timeout_seconds"],
                                  report["request_deadline_seconds"]), (120, 60, 180))
                self.assertTrue(report["recover_output_limit"])

    def test_repository_driver_forwards_independent_check_to_mini(self):
        argv = ["repository-task", "--run", "--fixture", "unused", "--client", "mini", "--independent-post-check"]
        with (patch.object(sys, "argv", argv), patch.object(sys, "version_info", (3, 12, 12)),
              patch.object(sys.stdin, "isatty", return_value=True), patch.object(sys.stdout, "isatty", return_value=True),
              patch.object(driver, "environment_api_key", return_value="fixture-private-marker"),
              patch("importlib.metadata.version", return_value="8.4.2"),
              patch.object(driver.task_module, "ClickTask", return_value=SimpleNamespace(case={})),
              patch.object(driver, "load_mini") as mini, patch("builtins.print")):
            mini.return_value.run_case.return_value = {"acceptance_passed": False}
            self.assertEqual(driver.main(), 1)
            self.assertIs(mini.return_value.run_case.call_args.kwargs["post_check"], driver.click_post_check)

    def adapter(self, **options):
        base = {"src/click/__init__.py": b"baseline-source", "tests/test_commands.py": b"initial-test"}
        reference = {"src/click/__init__.py": b"reference-implementation-marker",
                     "tests/test_commands.py": b"fixed-external-test", "pyproject.toml": b"fixed-config"}
        with patch.object(driver.task_module.fixture, "load", side_effect=[base, reference]):
            return driver.task_module.ClickTask(Path("unused"), **options)

    def test_explicit_diagnostics_variant_changes_only_case_and_contract_not_oracle(self):
        base, exact = self.adapter(), self.adapter(explicit_format=True)
        self.assertEqual(base.metadata["task_sha256"], "2908db436a3b9ac92c17b2d60eed48baae6c6549b9a1c83bb775bc816bcf6273")
        self.assertNotEqual(base.metadata["task_sha256"], exact.metadata["task_sha256"])
        self.assertEqual(base.case["id"], "click-command-suggestions")
        self.assertEqual(exact.case["id"], "click-command-suggestions-format")
        self.assertTrue(exact.case["task"].startswith(base.case["task"] + "\n"))
        self.assertIn("No such option 'name'.", exact.case["task"])
        self.assertIn("No such command 'name'.", exact.case["task"])
        self.assertEqual(base.files, exact.files)
        self.assertEqual(base.oracle, exact.oracle)
        self.assertEqual({**base.metadata, "task_sha256": exact.metadata["task_sha256"]}, exact.metadata)
        with driver.bench.disposable() as parent, self.assertRaises(ValueError):
            exact.bundle(parent, base.case)

    def test_explicit_variant_never_fetches_another_repository(self):
        with patch.object(sys, "argv", ["repository-task", "--fetch", "--fixture", "unused",
                                       "--repository", "click-format"]), patch.object(sys, "stderr", io.StringIO()), \
                patch.object(driver, "flask_module", side_effect=self.fail), self.assertRaises(SystemExit) as caught:
            driver.main()
        self.assertEqual(caught.exception.code, 2)

    def test_diagnostic_groups_distinguish_no_progress_from_regressions_at_equal_total(self):
        original = sorted(driver.task_module.fixture.FAILED_BEFORE)

        def evaluate(failed, other, passes=635, skipped=0, pytest=1, contract=False):
            payload = {"schema": 1, "collected": 642, "checks_passed": passes, "skipped": skipped, "failed": failed,
                       "public_exception_contract": contract, "passed": passes == 642 and contract,
                       "other_failures": other, "pytest_returncode": pytest}
            return driver.click_post_check({"approved": True, "returncode": int(not payload["passed"]),
                                            "output": json.dumps(payload)})

        before = evaluate(original, 0)
        self.assertEqual(before["progress"], {"fixed": 0, "regressions": 0, "remaining_command_suggestions": 2,
                                             "remaining_unknown_options": 2, "remaining_option_suggestions": 3})
        exchanged = evaluate([name for name in original if "test_unknown_options" in name], 5)
        self.assertEqual(before["checks_passed"], exchanged["checks_passed"])
        self.assertEqual(exchanged["progress"]["fixed"], 5)
        self.assertEqual(exchanged["progress"]["regressions"], 5)
        self.assertEqual(exchanged["progress"]["remaining_unknown_options"], 2)
        self.assertEqual(evaluate([], 0, passes=642, pytest=0, contract=True)["progress"]["fixed"], 7)
        no_export = evaluate([], 0, passes=642, pytest=0)
        self.assertEqual(no_export["progress"]["fixed"], 7)
        self.assertEqual(no_export["status"], "failed")
        for item in (evaluate(original, 1), evaluate(original, False), evaluate(original, 0, pytest=2),
                     evaluate(original, 0, skipped=1, passes=634), evaluate(original[:-1] + original[:1], 0),
                     evaluate([["invalid"]], 6), evaluate(original[:-1]+["private-marker"], 0)):
            self.assertNotIn("progress", item)
            self.assertNotIn("private-marker", json.dumps(item))


    def test_prepare_exports_only_initial_source_and_external_oracle(self):
        adapter = self.adapter()
        with driver.bench.disposable() as parent:
            report = driver.prepare(parent / "prepared", adapter)
            root = Path(report["workspace"])
            files = {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}
            self.assertEqual(files, dict(adapter.files))
            self.assertEqual(report["fixture_sha256"], driver.bench.suite.digest(files))
            self.assertEqual(report["repository_task"]["verifier_parts"],
                             driver.bench.suite.verifier_parts(adapter.oracle))
            self.assertEqual(report["acceptance_argv"][1:3], ["-I", "-B"])
            self.assertFalse(Path(report["acceptance_argv"][-1]).is_relative_to(root))
            self.assertFalse(any(b"reference-implementation-marker" in body for body in adapter.oracle.values()))
            self.assertNotIn("upstream/src/click/__init__.py", adapter.oracle)
            self.assertEqual(len(report["verifier_sha256"]), 64)
            with self.assertRaises(ValueError):
                driver.prepare(parent / "prepared", adapter)
            self.assertEqual(files["src/click/__init__.py"], (root / "src/click/__init__.py").read_bytes())

    def test_fixed_bytes_and_verifier_inventory_cannot_change_silently(self):
        adapter = self.adapter()
        with self.assertRaises(TypeError):
            adapter.oracle["oracle.py"] = b"changed"
        with self.assertRaises(TypeError):
            adapter.files["src/click/__init__.py"] = b"changed"
        with driver.bench.disposable() as parent:
            argv, _, intact = adapter.bundle(parent, adapter.case)
            self.assertTrue(intact())
            path = Path(argv[-1])
            body = path.read_bytes()
            path.write_bytes(b"raise SystemExit(0)")
            self.assertFalse(intact())
            path.write_bytes(body)
            self.assertTrue(intact())
            extra = path.parent / "extra.py"
            extra.write_bytes(b"")
            self.assertFalse(intact())
            extra.unlink()
            self.assertTrue(intact())
            (path.parent / "empty").mkdir()
            self.assertFalse(intact())

    def test_replaced_verifier_directory_with_identical_bytes_is_rejected(self):
        adapter = self.adapter()
        with driver.bench.disposable() as parent:
            argv, _, intact = adapter.bundle(parent, adapter.case)
            directory = Path(argv[-1]).parent
            # Both paths are inside this harness-owned disposable root.
            directory.rename(parent / "original-verification")
            driver.bench.suite.seed(directory, adapter.oracle)
            self.assertFalse(intact())

    def test_changed_task_contract_is_rejected_before_export(self):
        adapter = self.adapter()
        with driver.bench.disposable() as parent, self.assertRaises(ValueError):
            adapter.bundle(parent, {**adapter.case, "task": "different task"})
        self.assertEqual(adapter.metadata["expected_upstream_checks"], 642)

    def test_relative_prepare_destination_uses_absolute_guarded_verifier(self):
        adapter = self.adapter()
        original = Path.cwd()
        with driver.bench.disposable() as parent:
            try:
                os.chdir(parent)
                report = driver.prepare(Path("prepared"), adapter)
            finally:
                os.chdir(original)
            self.assertTrue(Path(report["acceptance_argv"][-1]).is_absolute())
            self.assertEqual(Path(report["workspace"]), parent / "prepared/workspace")

    def test_live_preflights_stop_before_fixture_loading_and_do_not_print_secrets(self):
        scenarios = ({"SPRIG_API_KEY": "", "OPENAI_API_KEY": "", "AGNES_API_KEY": ""},
                     {"SPRIG_API_KEY": "fixture-private-marker", "OPENAI_API_KEY": ""})
        for values in scenarios:
            errors = io.StringIO()
            with self.subTest(values=bool(values["SPRIG_API_KEY"])), patch.dict(os.environ, values), \
                    patch.object(sys, "argv", ["repository-task", "--run", "--fixture", "missing"]), \
                    patch.object(sys.stdin, "isatty", return_value=False), \
                    patch.object(driver.task_module, "ClickTask") as adapter, patch("sys.stderr", errors):
                with self.assertRaises(SystemExit) as stopped:
                    driver.main()
                self.assertEqual(stopped.exception.code, 2)
                adapter.assert_not_called()
            self.assertNotIn("fixture-private-marker", errors.getvalue())

    def test_existing_report_stops_before_loading_fixture_or_launching_client(self):
        with driver.bench.disposable() as parent:
            report = parent / "report.json"
            report.write_bytes(b"preserve")
            with patch.object(sys, "argv", ["repository-task", "--run", "--fixture", "missing", "--report", str(report)]), \
                    patch.object(driver.task_module, "ClickTask") as adapter, patch("sys.stderr", io.StringIO()):
                with self.assertRaises(SystemExit):
                    driver.main()
                adapter.assert_not_called()
            self.assertEqual(report.read_bytes(), b"preserve")

    def test_dependency_error_is_sanitized_and_setup_cancellation_is_preserved(self):
        for error, code in ((ImportError("fixture-private-marker"), 1), (KeyboardInterrupt(), 130)):
            errors = io.StringIO()
            with patch.object(sys, "argv", ["repository-task", "--self-test", "--fixture", "missing"]), \
                    patch.object(driver.task_module, "ClickTask", side_effect=error), patch("sys.stderr", errors):
                self.assertEqual(driver.main(), code)
            self.assertNotIn("fixture-private-marker", errors.getvalue())


class OracleResultTests(unittest.TestCase):
    def result(self, **changes):
        value = {"schema": 1, "passed": True, "collected": 642, "checks_passed": 642, "skipped": 0,
                 "failed": [], "pytest_returncode": 0, "public_exception_contract": True}
        value.update(changes)
        return {"returncode": 0, "output": json.dumps(value)}

    def test_supervisor_recomputes_counts_and_contract_instead_of_trusting_passed(self):
        self.assertTrue(oracle.validate_result(self.result(), set())["passed"])
        changes = [{"collected": 641}, {"checks_passed": 641}, {"skipped": 1}, {"failed": ["known"]},
                   {"public_exception_contract": False}, {"pytest_returncode": 1}, {"schema": True},
                   {"collected": True}, {"passed": 1}, {"failed": ["known", "known"]}]
        for change in changes:
            with self.subTest(change=change):
                self.assertFalse(oracle.validate_result(self.result(**change), {"known"})["passed"])

    def test_independent_report_only_keeps_counts_and_checks_returncode(self):
        payload = {"schema": 1, "collected": 642, "checks_passed": 638, "skipped": 0,
                   "public_exception_contract": False, "passed": False, "failed": ["private-marker"]}
        result = {"approved": True, "returncode": 1, "output": json.dumps(payload)}
        self.assertEqual(driver.click_post_check(result), {"status": "failed", "collected": 642,
                         "checks_passed": 638, "skipped": 0, "public_exception_contract": False})
        for extra in ({"output_truncated": True}, {"returncode": 0}, {"approved": None},
                      {"output": json.dumps({**payload, "checks_passed": True})}):
            self.assertEqual(driver.click_post_check({**result, **extra}), {"status": "incomplete"})
        self.assertEqual(driver.click_post_check({"approved": False}), {"status": "rejected"})

    def test_empty_zero_exit_or_bounded_child_failure_never_passes(self):
        outcomes = [{"returncode": 0, "output": ""}, {"returncode": True, "output": self.result()["output"]},
                    {**self.result(), "timed_out": True}, {**self.result(), "output_limited": True},
                    {**self.result(), "returncode": -1}, {**self.result(), "error": "private-marker"}]
        for result in outcomes:
            with self.subTest(result=result):
                checked = oracle.validate_result(result, set())
                self.assertFalse(checked["passed"])
                self.assertNotIn("private-marker", json.dumps(checked))

    def test_duplicate_json_fields_and_candidate_identifiers_are_not_exported(self):
        raw = self.result()["output"].replace('"schema": 1', '"schema": 1, "schema": 1')
        self.assertEqual(oracle.validate_result({"returncode": 0, "output": raw}, set())["reason"], "candidate_result_invalid")
        result = self.result(passed=False, checks_passed=640, failed=["known", "private-marker"], pytest_returncode=1)
        result["returncode"] = 1
        checked = oracle.validate_result(result, {"known"})
        self.assertEqual(checked["failed"], ["known"])
        self.assertEqual(checked["other_failures"], 1)
        self.assertNotIn("private-marker", json.dumps(checked))


if __name__ == "__main__":
    unittest.main()
