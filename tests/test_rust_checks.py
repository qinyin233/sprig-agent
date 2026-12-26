"""Cargo and libtest failures from approved, bounded checks."""

from contextlib import closing
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest

from sprig_agent import check_repro
from sprig_agent.agent import Agent
from sprig_agent.check_failures import failure_delta, failure_list
from sprig_agent.check_sources import display, suggestions
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_check_failures import result
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


def report(*names, target="--lib", quiet=False, path="src/impl.rs", line=2):
    # The captured output follows completion order. The final list is sorted.
    rows = [f"running {len(names) + 2} tests"]
    if quiet:
        rows.append("i 1/" + str(len(names) + 2) if names else "i.")
        rows.extend(f"{name} --- FAILED" for name in reversed(names))
        if names:
            rows.append(".")
    else:
        rows.extend(["test slow ... ignored, reason", "test fast ... ok"])
        rows.extend(f"test {name} ... FAILED" for name in reversed(names))
    if names:
        rows.extend(["", "failures:", ""])
        for n, name in reversed(list(enumerate(names))):
            rows.extend([f"---- {name} stdout ----", "",
                         f"thread '{name}' (752) panicked at {path}:{line + n * 10}:9:",
                         "assertion failed", "at unrelated.rs:1:1", ""])
        rows.extend(["", "failures:", *["    " + name for name in sorted(names)]])
    rows.extend(["", f"test result: {'FAILED' if names else 'ok'}. 1 passed; {len(names)} failed; "
                 "1 ignored; 0 measured; 0 filtered out; finished in 0.01s", ""])
    if names and target:
        rows.append(f"error: test failed, to rerun pass `{target}`")
    return "\n".join(rows)


class RustChecks(unittest.TestCase):
    def test_compare_reports_by_target_and_name_not_order_line_or_thread(self):
        for quiet in (True, False):
            baseline = report("tests::first", "tests::second", quiet=quiet)
            current = report("tests::second", "tests::third", quiet=quiet, line=5).replace("(752) ", "")
            a = failure_list(result(baseline.replace("\n", "\r\n"), 101))
            b = failure_list(result(current, 101))
            self.assertEqual(failure_delta(a, b), {"format": "rust", "new": 1, "repeated": 1,
                                                   "no_longer_listed": 1, "first_new_positions_1based": [2]})
            green = failure_list(result(report(quiet=quiet), 0))
            self.assertEqual(failure_delta(b, green)["no_longer_listed"], 2)
            self.assertEqual(failure_delta(green, a)["new"], 2)
            different = failure_list(result(current.replace("--lib", "-p app --test service"), 101))
            self.assertEqual(failure_delta(b, different)["repeated"], 0)

    def test_multiple_targets_with_the_same_case_name_and_an_empty_doctest_run(self):
        second = report("same", target="--test api")
        empty = ("   Doc-tests example\n\nrunning 0 tests\n\n"
                 "test result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s\n")
        multi = "\n".join([report("same"), "     Running tests/api.rs (target/debug/deps/api-abcd)", second,
                           empty, "error: 2 targets failed:", "    `--lib`", "    `--test api`"])
        original = failure_list(result(multi, 101))
        self.assertEqual(failure_delta(original, failure_list(result(second, 101))),
                         {"format": "rust", "new": 0, "repeated": 1, "no_longer_listed": 1})
        self.assertEqual(failure_list(result(report() + "\n" + empty, 0)), ("rust", ()))
        for bad in (multi.replace("2 targets", "1 target"), multi.replace("--test api", "--lib"),
                    multi.rsplit("\n", 1)[0], multi + "\nrunning 1 test", multi + "\nerror: could not compile"):
            self.assertIsNone(failure_list(result(bad, 101)))
        self.assertIsNone(failure_list(result(empty, 0)))

    def test_reject_incomplete_reports_exit_mismatches_and_compilation_errors(self):
        sample = report("tests::failure")
        for malformed in (sample.replace("3 tests", "4 tests"), sample.replace("1 failed", "2 failed"),
                          sample.replace("    tests::failure", "    wrong"),
                          sample.replace("test fast", "test tests::failure"), sample.replace("failures:", ""),
                          sample.replace("test result: FAILED", "test result: ok"), report("x", "x"),
                          sample.replace("tests::failure", "[REDACTED]"), sample + "\nerror: aborting",
                          sample.replace("---- tests::failure stdout ----", "---- other stdout ----"),
                          report("test", quiet=True).replace("1/3", "2/3"),
                          "error: could not compile project\n --> src/lib.rs:3:1",
                          '{"passed":false,"failed":["x"]}', "1 failed in 0.1s", sample + "\n" + sample):
            with self.subTest(detail=malformed[-110:]):
                self.assertIsNone(failure_list(result(malformed, 101)))
        for fields in ({"timed_out": True}, {"output_truncated": True}, {"output_limited": True},
                       {"approved": False}, {"cancelled": True}, {"interrupted": True}):
            self.assertIsNone(failure_list(result(sample, 101, **fields)))
        self.assertIsNone(failure_list(result(sample, 0)))
        self.assertIsNone(failure_list(result(report(), 101)))

    def test_link_sorted_positions_to_matching_panics_and_prioritize_new_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "pkg/src/impl.rs"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"// x\n" * 24)
            (root / "pkg/unrelated.rs").write_bytes(b"// not a panic\n")
            cfg = Config(root, "fixture", check_source_paths=("pkg/src/",))
            with closing(Tools(cfg, self.fail)) as tools:
                command = (("cargo", "test"), "pkg")
                for path in ("src/impl.rs", "src\\impl.rs"):
                    text = report("tests::a", "tests::b", path=path)
                    data = result(text, 101, failure_delta={"first_new_positions_1based": [2]})
                    excerpts = {}
                    first = next(suggestions(tools, command, data, excerpts=excerpts))
                    self.assertEqual([v["path"] for v in first["suggested_read_file"]], ["pkg/src/impl.rs"] * 2)
                    self.assertEqual(first["failure_sources"], [{"positions_1based": [2], "suggestion_1based": 1},
                                                                {"positions_1based": [1], "suggestion_1based": 2}])
                    self.assertIn("报告第 2 项", display(tools, command, data))
                    self.assertEqual(len(excerpts), 2)
                    self.assertEqual(tools.read_versions.snapshot(), ())
                    shared = result(text.replace(":12:9:", ":2:9:"), 101)
                    self.assertEqual(next(suggestions(tools, command, shared))["failure_sources"],
                                     [{"positions_1based": [1, 2], "suggestion_1based": 1}])

    def test_fifth_failure_outranks_repeats_under_the_four_source_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src/impl.rs").write_bytes(b"// line\n" * 50)
            cfg = Config(root, "fixture", check_source_paths=("src/",))
            command = (("cargo", "test"), ".")
            previous = failure_list(result(report("a", "b", "c", "d", "e"), 101))
            with closing(Tools(cfg, self.fail)) as tools:
                for quiet in (False, True):
                    current = result(report("b", "c", "d", "e", "f", quiet=quiet), 101)
                    current["failure_delta"] = failure_delta(previous, failure_list(current))
                    excerpts = {}
                    view = next(suggestions(tools, command, current, excerpts=excerpts))
                    self.assertEqual([link["positions_1based"] for link in view["failure_sources"]],
                                     [[5], [1], [2], [3]])
                    self.assertEqual([ex.target for ex in excerpts.values()], [42, 2, 12, 22])
                    self.assertEqual(tools.read_versions.snapshot(), ())

    def test_no_cross_case_frames_private_paths_or_commands_from_captured_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for path in ("unrelated.rs", "source.rs", "ignored.rs", ".private.rs"):
                (root / path).write_bytes(b"// marker\n// marker\n")
            (root / ".sprigignore").write_bytes(b"ignored.rs\n")
            cfg = Config(root, "fixture", check_source_paths=("source.rs", "unrelated.rs"))
            with closing(Tools(cfg, self.fail)) as tools:
                command = (("cargo", "test"), ".")
                text = report("case", path="source.rs")
                for sample in (text.replace("'case'", "'other'"), text.replace("1 failed", "2 failed"),
                               text.replace("    case", "    [REDACTED]"),
                               text.replace("assertion failed", "thread 'case' panicked at unrelated.rs:1:2:"),
                               *(text.replace("source.rs", path) for path in
                                 ("../source.rs", ".private.rs", "ignored.rs", "missing.rs", "[REDACTED].rs"))):
                    self.assertEqual(list(suggestions(tools, command, result(sample, 101), excerpts={})), [])
                compile_error = result("error[E001]: mismatch\n --> source.rs:2:5\nerror: could not compile", 101)
                self.assertIsNone(failure_list(compile_error))
                self.assertEqual(next(suggestions(tools, command, compile_error))["suggested_read_file"][0]["path"],
                                 "source.rs")
                self.assertEqual(tools.read_versions.snapshot(), ())

    def test_missing_expected_panic_has_a_location_and_a_standalone_test_has_no_cargo_target(self):
        sample = report("guard", target=None).replace("guard ... FAILED", "guard - should panic ... FAILED")
        sample = sample.replace("thread 'guard' (752) panicked at src/impl.rs:2:9:",
                                "note: test did not panic as expected at src/impl.rs:2:9")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src/impl.rs").write_bytes(b"#[test]\nfn guard() {}\n")
            with closing(Tools(Config(root, "fixture"), self.fail)) as tools:
                view = next(suggestions(tools, (("unit-tests",), "."), result(sample, 101)))
                self.assertEqual(view["failure_sources"], [{"positions_1based": [1], "suggestion_1based": 1}])
                self.assertEqual(view["suggested_read_file"][0]["path"], "src/impl.rs")


class RustCheckLoop(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "src").mkdir()
        self.file = self.root / "src/impl.rs"
        self.command = (sys.executable, "-I", "-B", "check.py")
        self.initial = ("// row\n" * 22).splitlines()
        self.partial = list(self.initial)
        self.partial[1] = "// first"
        self.fixed = list(self.partial)
        self.fixed[11] = self.fixed[21] = "// fixed"

        # Replay captured-format reports without requiring the Rust SDK for the Python suite.
        states = [(self.initial, report("alpha", "beta"), 101),
                  (self.partial, report("beta", "gamma", line=12, quiet=True), 101),
                  (self.fixed, report(), 0)]
        script = ("from pathlib import Path\nsource = Path('src/impl.rs').read_text().splitlines()\n"
                  f"for expected, output, code in {states!r}:\n"
                  "    if source == expected:\n        print(output)\n        raise SystemExit(code)\n"
                  "raise SystemExit(2)\n")
        (self.root / "check.py").write_text(script, encoding="utf8")

    def reset_source(self, rows):
        self.file.write_bytes(("\n".join(rows) + "\n").encode())

    def test_repro_compares_only_after_independent_approval(self):
        self.reset_source(self.initial)
        cfg = Config(self.root, "fixture", checks=(self.command,))
        approvals = []
        with closing(Tools(cfg, lambda prompt: approvals.append(prompt) or len(approvals) != 2)) as tools:
            agent = Agent(cfg, None, tools, lambda _: None)
            history, _ = agent.verify()
            position = check_repro.catalog(cfg, history, 0)["failures"][0]["message"]
            self.reset_source(self.partial)
            history, denied = agent.verify(history, reproduction=position)
            self.assertEqual(denied["verification"], "blocked")
            self.assertNotIn("failure_delta", check_repro.card(cfg, history, position))
            history, rerun = agent.verify(history, reproduction=position)
            self.assertEqual(rerun["verification"], "failed")
            self.assertFalse(rerun["overall_acceptance"])
            change = check_repro.card(cfg, validate_history(history), position)["failure_delta"]
            self.assertEqual(change, {"format": "rust", "new": 1, "repeated": 1,
                                      "no_longer_listed": 1, "first_new_positions_1based": [2]})
            self.assertEqual(len(approvals), 3)

    def test_two_responses_use_checked_versions_and_focus_the_new_regression(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.reset_source(self.initial)
                captured, approvals = [], []

                def edit(payload):
                    obs = next(row for row in values(payload) if "source_excerpts" in row)
                    retry = "failure_delta" in obs
                    locations = obs["source_excerpts"]
                    self.assertEqual([item["focus_line"] for item in locations], [22, 12] if retry else [2, 12])
                    if retry:
                        self.assertEqual(obs["failure_delta"], {"format": "rust", "compared_with": "baseline",
                                         "new": 1, "repeated": 1, "no_longer_listed": 1,
                                         "first_new_positions_1based": [2]})
                        self.assertEqual(obs["failure_sources"][0], {"positions_1based": [2], "suggestion_1based": 1})
                    item = locations[0]
                    edits = [{"start_line": n, "end_line": n, "lines": [(self.fixed if retry else self.partial)[n-1]]}
                             for n in ([12, 22] if retry else [2])]
                    return answer(protocol, stream, calls=[("fix" if retry else "first", "edit_lines", {
                        "read_id": item["read_id"], "path": item["path"], "edits": edits})])

                with backend(protocol, [edit, edit], captured, stream=stream) as url:
                    cfg = Config(self.root, "fixture", proxy="direct", max_context_bytes=16384, max_steps=2,
                                 checks=(self.command,), check_before_task=True, check_after_edit=True,
                                 check_source_paths=("src/",), base_url=url, wire_api=protocol, stream=stream)
                    with closing(Tools(cfg, lambda text: approvals.append(text.split()[0]) or True)) as tools:
                        history, complete = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Repair failing tests")
                self.assertTrue(complete)
                self.assertEqual(self.file.read_text(encoding="utf8").splitlines(), self.fixed)
                self.assertEqual(approvals, ["RUN", "WRITE", "RUN", "WRITE", "RUN"])
                self.assertEqual(len(captured), 2)
                self.assertTrue(all(request["bytes"] <= 16384 for request in captured))
                self.assertEqual(history, validate_history(history))
                self.assertNotIn("source_excerpts", json.dumps(history))
                final = next(row for row in values(history) if row.get("returncode") == 0)
                self.assertEqual(final["failure_delta"]["no_longer_listed"], 2)
