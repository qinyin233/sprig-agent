"""Current-workspace locations from untrusted, user-configured checks."""
from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from sprig_agent import check_repro, check_sources, cli
from sprig_agent.agent import Agent
from sprig_agent.check_sources import display, locations
from sprig_agent.config import Config
from sprig_agent.context import latest_failed_check, prepare_context, request_size
from sprig_agent.provider import Provider
from sprig_agent.syntax import IndexUnavailable
from sprig_agent.tools import MAX_FILE, Tools
from sprig_agent.tui import ApprovalScreen, TaskInput
from tests import test_tui as ui
from tests.test_check_failures import report, result
from tests.test_glob_protocols import answer, values
from tests.test_named_reads import call
from tests.test_native_protocols import backend


CHECK = (sys.executable, "-I", "-B", "check.py")
SCRIPT = "print('source.py:2:3: failed assertion')\nraise SystemExit(1)\n"


class CheckSourceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.config = Config(self.root, "fixture", checks=(CHECK,))
        self.stop = threading.Event()
        self.tools = Tools(self.config, self.fail, self.stop)
        self.addCleanup(self.tools.close)
        self.command = CHECK, "."
        self.source = self.root / "source.py"
        self.source.write_bytes(b"def broken():\r\n    return 3\r\n")

    def test_named_tests_prioritize_new_cases_and_deduplicate_parameters(self):
        package = self.root / "services" / "api"
        package.mkdir(parents=True)
        path = package / "test_api.py"
        path.write_bytes(b"def test_old(): pass\nclass Test:\n    @staticmethod\n    def test_new(): pass\n")
        command = CHECK, "services/api"
        observation = report("test_api.py::test_old", "test_api.py::Test::test_new[private value]",
                             "test_api.py::Test::test_new[other]", "test_api.py::unknown")
        observation["failure_delta"] = {"first_new_positions_1based": [2]}
        with patch.object(self.tools, "_read_validated", wraps=self.tools._read_validated) as read:
            hints = locations(self.tools, command, observation)
            self.assertEqual(read.call_count, 1)
        self.assertEqual(hints, [({"path": "services/api/test_api.py", "symbol": name}, [])
                                 for name in ("Test.test_new", "test_old")])
        self.assertFalse(self.tools.read_versions.snapshot())
        self.assertIn("@staticmethod", display(self.tools, command, observation))
        self.assertNotIn("private value", display(self.tools, command, observation))
        path.write_bytes(b"def test_old(): pass\ndef test_old(): pass\n")
        self.assertEqual(locations(self.tools, command, observation), [])

    def test_parameter_groups_keep_report_positions_and_leave_room_for_late_tests(self):
        path = self.root / "test_cases.py"
        path.write_bytes(b"def test_first(): pass\ndef test_last(): pass\n")
        observation = report(*(f"test_cases.py::test_first[case{i}]" for i in range(100)),
                             "test_cases.py::test_last")
        with patch.object(self.tools, "_read_validated", wraps=self.tools._read_validated) as read:
            hints = locations(self.tools, self.command, observation)
            self.assertEqual([args["symbol"] for args, _ in hints], ["test_first", "test_last"])
            self.assertEqual(read.call_count, 1)
        observation["failure_delta"] = {"first_new_positions_1based": [101, 91]}
        rows = next(check_sources.suggestions(self.tools, self.command, observation))
        self.assertEqual(rows["failure_sources"], [
            {"positions_1based": list(range(1, 101)), "suggestion_1based": 1},
            {"positions_1based": [101], "suggestion_1based": 2}])
        observation["failure_delta"] = {"first_new_positions_1based": [101]}
        rows = next(check_sources.suggestions(self.tools, self.command, observation))
        self.assertEqual(rows["suggested_read_file"][0]["symbol"], "test_last")
        self.assertEqual(rows["failure_sources"][0], {"positions_1based": [101], "suggestion_1based": 1})
        self.assertNotIn("case91", json.dumps(rows))
        self.assertFalse(self.tools.read_versions.snapshot())

    def test_test_names_only_report_verified_absence_or_ambiguity(self):
        path = self.root / "test_cases.py"
        path.write_bytes(b"def test_twice(): pass\ndef test_twice(): pass\n")
        observation = report("test_cases.py::test_external[private value]", "test_cases.py::test_twice")
        info = next(check_sources.suggestions(self.tools, self.command, observation))
        self.assertNotIn("suggested_read_file", info)
        self.assertEqual(info["failure_sources"], [
            {"positions_1based": [1], "status": "not_declared_in_file"},
            {"positions_1based": [2], "status": "ambiguous_in_file"}])
        self.assertNotIn("private value", json.dumps(info))
        text = display(self.tools, self.command, observation)
        self.assertIn("报告第 1 项", text)
        self.assertIn("同名声明", text)
        self.assertNotIn("private value", text)
        self.assertNotIn("def test_twice", text)
        self.assertFalse(self.tools.read_versions.snapshot())
        for data in (b"def syntax error:\n", b"\xff", b"x" * (MAX_FILE + 1), b"sk-" + b"a" * 30):
            path.write_bytes(data)
            self.assertFalse(list(check_sources.suggestions(self.tools, self.command, observation)))
        path.write_bytes(b"")
        self.assertTrue(list(check_sources.suggestions(self.tools, self.command, observation)))
        for error in (IndexUnavailable(), RecursionError(), MemoryError()):
            with patch.object(self.tools.index, "symbols", side_effect=error):
                self.assertFalse(list(check_sources.suggestions(self.tools, self.command, observation)))
        self.assertFalse(list(check_sources.suggestions(self.tools, ((*CHECK, str(path)), "."), observation)))
        self.assertFalse(list(check_sources.suggestions(self.tools, self.command,
                                                       {**observation, "output_truncated": True})))
        path.unlink()
        self.assertFalse(list(check_sources.suggestions(self.tools, self.command, observation)))

    def test_discovery_uses_the_failing_method_frame_even_with_a_same_named_file(self):
        folder = self.root / "component tests"
        folder.mkdir()
        shadow = self.root / "test_cases.py"
        shadow.write_bytes(b"class Cases:\n    def test_value(self): pass  # wrong file\n")
        actual = folder / shadow.name
        actual.write_bytes(b"import unittest\nclass Cases(unittest.TestCase):\n    def test_value(self):\n"
                           + b"        value = 1\n" * 37 + b"        self.fail('broken')\n")
        argv = (sys.executable, "-I", "-B", "-m", "unittest", "discover", "-s", folder.name, "-q")
        with closing(Tools(replace(self.config, checks=(argv,)), lambda _: True)) as tools:
            observation = tools.run_check(1)
            self.assertEqual(observation["returncode"], 1)
            with patch.object(tools, "_read_validated", wraps=tools._read_validated) as reads:
                rows = locations(tools, (argv, "."), observation)
                self.assertEqual([item.args[0] for item in reads.call_args_list], ["component tests/test_cases.py"])
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], {"path": "component tests/test_cases.py", "symbol_line": 41})
            self.assertEqual(tools.read_file(**rows[0][0])["symbol"], "Cases.test_value")
            text = display(tools, (argv, "."), observation)
            self.assertIn("> 41:         self.fail", text)
            self.assertNotIn("wrong file", text)
            (self.root / ".sprigignore").write_text("component tests/\n", encoding="utf-8")
            self.assertFalse(list(check_sources.suggestions(tools, (argv, "."), observation)))

    def test_adjacent_failure_frames_do_not_hide_later_tests(self):
        names = ("test_a", "test_b", "test_c")
        (self.root / "test_cases.py").write_text("class Cases:\n" + "".join(
            f"    def {name}(self): pass\n" for name in names), encoding="utf-8")
        output = "".join(f'FAIL: {name} (test_cases.Cases.{name})\n'
                         f'  File "test_cases.py", line {line}, in {name}\nAssertionError\n'
                         for line, name in enumerate(names, 2)) + 'Ran 3 tests in 0.01s\n\nFAILED (failures=3)'
        info = next(check_sources.suggestions(self.tools, self.command, result(output)))
        self.assertEqual(info["failure_sources"], [{"positions_1based": [i], "suggestion_1based": i}
                                                   for i in (1, 2, 3)])
        self.assertEqual([row["symbol"] for row in info["suggested_read_file"]], ["Cases." + n for n in names])
        text = display(self.tools, self.command, result(output))
        self.assertTrue(all(text.count(f"> {i}:") == 1 for i in (2, 3, 4)))

    def test_compiler_coordinates_and_frames_require_actual_lines_in_the_workspace(self):
        for path in ("service.go", "ui.ts", "lib.rs"):
            (self.root / path).write_bytes(b"line\r" * 16)
        diagnostics = result('service.go:6:9: undefined name\nui.ts(1,9): error TS2304: missing\n'
                             '--> lib.rs:16:9\n  File "' + str(self.source) + '", line 2, in broken\n', 2)
        rows = locations(self.tools, self.command, diagnostics)
        self.assertEqual([args for args, _ in rows], [
            {"path": "source.py", "offset": 1, "limit": 2},
            {"path": "service.go", "offset": 3, "limit": 7},
            {"path": "ui.ts", "offset": 1, "limit": 4},
            {"path": "lib.rs", "offset": 13, "limit": 4}])
        self.assertFalse(self.tools.read_versions.snapshot())
        for args, _ in rows:
            self.assertTrue(self.tools.read_file(**args)["range_complete"])
        for name in ("../source.py", r"..\source.py", "/other/source.py", r"D:\other\source.py",
                     "//example/share/source.py", ".git/config.py", ".venv/source.py", "missing.py"):
            self.assertEqual(locations(self.tools, self.command, result(name + ":1: blocked")), [])
        self.assertEqual(locations(self.tools, self.command, result("source.py:3: beyond EOF")), [])
        self.assertEqual(locations(self.tools, ((*CHECK, str(self.source)), "."), result(
            f'File "{self.source}", line 2')), [])
        self.assertEqual(locations(self.tools, ((*CHECK, str(self.source)), "."), result("source.py:2: failure")), [])

    def test_pytest_summary_and_traceback_keep_the_test_and_implementation(self):
        (self.root / "test_app.py").write_bytes(b"class TestApp:\n    def test_total(self):\n        pass\n")
        output = ("test_app.py:3: AssertionError\nsource.py:2: ValueError\n"
                  "======= short test summary info =======\n"
                  "FAILED test_app.py::TestApp::test_total[one] - ValueError\n"
                  "FAILED test_app.py::TestApp::test_total[two] - ValueError\n"
                  "2 failed, 3 passed in 0.04s")
        rows = locations(self.tools, self.command, result(output))
        self.assertEqual([args for args, _ in rows], [{"path": "test_app.py", "symbol": "TestApp.test_total"},
                                                     {"path": "source.py", "offset": 1, "limit": 2}])
        self.assertIn("> 3:         pass", display(self.tools, self.command, result(output)))

    def test_frame_keeps_the_failing_line_and_selects_the_innermost_function(self):
        self.source.write_bytes(b"class Service:\r\n    def outer(self):\r\n        def inner():\r\n"
                                + b"            value = 1\r\n" * 42 + b"            raise ValueError(value)\r\n")
        observed = result('File "source.py", line 2, in outer\nFile "source.py", line 46, in inner')
        hints = locations(self.tools, self.command, observed)
        self.assertEqual(hints[0], ({"path": "source.py", "symbol_line": 46}, []))
        preview = display(self.tools, self.command, observed)
        self.assertIn("> 46:             raise ValueError(value)", preview)
        self.assertFalse(self.tools.read_versions.snapshot())
        read = self.tools.read_file(**hints[0][0])
        self.assertEqual(read["symbol"], "Service.outer.inner")
        self.assertTrue(read["symbol_complete"])
        self.assertEqual((read["offset"], read["end_line"]), (3, 46))

    def test_non_function_or_unavailable_index_preserves_line_reads(self):
        expected = [({"path": "source.py", "offset": 5, "limit": 7}, [])]
        observed = result("source.py:8: failure")
        for first in (b"class A:\n", b"def syntax error:\n", b"if True:\n"):
            self.source.write_bytes(first + b"    pass\n" * 16)
            self.assertEqual(locations(self.tools, self.command, observed), expected)
        self.source.write_bytes(b"def f():\n" + b"    pass\n" * 16)
        for issue in (IndexUnavailable(), MemoryError(), RecursionError()):
            with patch.object(self.tools.index, "symbols", side_effect=issue) as parse:
                outputs = result("source.py:8: failure\nsource.py:9: failure\nsource.py:10: failure")
                self.assertEqual(locations(self.tools, self.command, outputs), expected)
                self.assertEqual(parse.call_count, 1)
        with patch.object(self.tools.index, "symbols", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                locations(self.tools, self.command, observed)

    def test_actual_node_stack_with_spaces_parentheses_and_nested_workdir(self):
        folder = self.root / "package (local)"
        folder.mkdir()
        for extension in ("cjs", "mjs"):
            name = f"math (test) 1.{extension}"
            (folder / name).write_bytes(b"function fail() {\n" + b"  // implementation\n" * 9 +
                                        b"  throw new Error('bad');\n}\nfail();\n")
            argv = (shutil.which("node"), name)
            self.assertIsNotNone(argv[0])
            cfg = replace(self.config, checks=(argv,), check_cwds=(folder.name,))
            approvals = []
            with self.subTest(extension=extension), closing(Tools(cfg, lambda p: approvals.append(p) or True)) as tools:
                observation = tools.run_check(1)
                self.assertEqual(observation["returncode"], 1)
                self.assertIn("at fail (", observation["output"])
                rows = locations(tools, (argv, folder.name), observation)
                self.assertEqual(rows, [({"path": f"{folder.name}/{name}", "symbol_line": 11}, [])])
                self.assertFalse(tools.read_versions.snapshot())
                self.assertEqual(tools.read_file(**rows[0][0])["symbol"], "fail")
                self.assertEqual(len(approvals), 1)

    def test_runtime_frames_keep_order_and_use_check_cwd(self):
        folder = self.root / "app"
        folder.mkdir()
        fixtures = {"service.go": ("package main\nfunc report() {", "panic(0)"),
                    "lib.rs": ("fn report() {", 'panic!("bad");'),
                    "main.ts": ("async function run() {", "throw 1;")}
        for name, (head, tail) in fixtures.items():
            (folder / name).write_bytes((head + "\n" + "  // body\n" * 8 + tail + "\n}\n").encode())
        for frames in ("    at async ./main.ts:10:2\n\t./service.go:11 +0x2a\n    at ./lib.rs:10:1",
                       "    at run (main.ts:10:2)\n\tservice.go:11 +0x2a\nthread 'main' panicked at lib.rs:10:1:",
                       "    at main.ts:10:2\n\tservice.go:11 +0x2a\nthread 'main' (21) panicked at lib.rs:10:1:"):
            rows = locations(self.tools, (CHECK, folder.name), result(frames, 2))
            self.assertEqual([args for args, _ in rows], [{"path": "app/main.ts", "symbol_line": 10},
                {"path": "app/service.go", "symbol_line": 11}, {"path": "app/lib.rs", "symbol_line": 10}])
            self.assertEqual([self.tools.read_file(**args)["symbol"] for args, _ in rows], ["run", "report", "report"])

    def test_file_frames_reject_remote_ambiguous_masked_and_excluded_paths(self):
        path = self.root / "检查 (1).js"
        path.write_bytes(b"function run() {}\n")
        url = path.as_uri()
        def event(item):
            return result(f"    at run ({item}:1:2)")

        self.assertEqual(locations(self.tools, self.command, event(url)),
                         [({"path": path.name, "offset": 1, "limit": 1}, [])])
        hidden = (*CHECK, str(path))
        for uri in (url, url.replace("%28", "(").replace("%29", ")")):
            self.assertEqual(check_repro.hide_check_paths(uri, hidden), "[check path]")
            self.assertFalse(locations(self.tools, (hidden, "."), event(uri)))
        base = self.root.as_uri()
        with patch.object(self.tools, "_read_validated", side_effect=AssertionError("unsafe diagnostic")):
            for item in ("https://remote/a.js", "node:internal/foo", "file://remote/a.js", "file:source.py",
                         "file:////remote/foo.js", url + "?key=1", url + "#x", base + "/%2e%2e/source.py",
                         base + "/%FF.py", base + "/%xx.py", base + "/%00a.py", base + "/a%2Fb.js",
                         base + "/a%5Cb.js", base + "/%2Egit/config.js", (self.root.parent / path.name).as_uri()):
                with self.subTest(item=item):
                    self.assertFalse(locations(self.tools, self.command, event(item)))
        (self.root / ".sprigignore").write_text("*.js\n", encoding="utf-8")
        self.assertFalse(locations(self.tools, self.command, event(url)))

    def test_recheck_exclusions_after_collecting_last_location(self):
        other = self.root / "second.py"
        other.write_bytes(b"visible\n")
        read = self.tools._read_validated
        def change_policy(path, **options):
            observed = read(path, **options)
            if path == other.name:
                (self.root / ".sprigignore").write_text("source.py\n", encoding="utf-8")
            return observed
        with patch.object(self.tools, "_read_validated", side_effect=change_policy):
            text = display(self.tools, self.command, result("source.py:2: failure\nsecond.py:1: failure"))
        self.assertIn("visible", text)
        self.assertNotIn("source.py", text)
        self.assertNotIn("broken", text)

    def test_exclusion_recheck_removes_both_kinds_of_finding_and_renumbers_links(self):
        (self.root / "test_a.py").write_bytes(b"def test_a(): pass\n")
        (self.root / "test_b.py").write_bytes(b"def test_b(): pass\n")
        read = self.tools._read_validated
        def exclude_first(path, **options):
            contents = read(path, **options)
            if path == "test_b.py":
                (self.root / ".sprigignore").write_text("test_a.py\n", encoding="utf-8")
            return contents
        output = report("test_a.py::test_a", "test_a.py::test_other", "test_b.py::test_b")
        with patch.object(self.tools, "_read_validated", side_effect=exclude_first):
            info = next(check_sources.suggestions(self.tools, self.command, output))
        self.assertEqual(info["failure_sources"], [{"positions_1based": [3], "suggestion_1based": 1}])
        self.assertEqual(info["suggested_read_file"], [{"path": "test_b.py", "symbol": "test_b"}])
        self.assertFalse(self.tools.read_versions.snapshot())

    def test_tight_budget_keeps_usable_reads_without_dangling_report_links(self):
        data = {**report("source.py::missing", "source.py::broken[one]", "source.py::broken[two]"),
                "check": 1, "overall_acceptance": False}
        messages = [{"role": "system", "content": "system"}, {"role": "user", "content": "check"},
                    call("check", "run_check", {"index": 1}),
                    {"role": "tool", "tool_call_id": "check", "content": json.dumps(data)}]
        agent = Agent(self.config, None, self.tools, self.fail)
        rich, short = check_sources.suggestions(self.tools, self.command, data)
        self.assertEqual(rich["failure_sources"], [
            {"positions_1based": [1], "status": "not_declared_in_file"},
            {"positions_1based": [2, 3], "suggestion_1based": 1}])
        self.assertNotIn("failure_sources", short)
        self.assertEqual(short["suggested_read_file"], [{"path": "source.py", "symbol": "broken"}])
        for extra in (rich, short, {}):
            expected = {**data, **extra}
            selected, stats = prepare_context(self.config, messages, agent.schemas)
            candidate = [*messages[:-1], {**messages[-1], "content": json.dumps(expected)}]
            stats["budget_bytes"] = request_size(self.config, candidate, agent.schemas)
            agent._show_check_locations(selected, stats, agent.schemas)
            self.assertEqual(json.loads(selected[-1]["content"]), expected)
            self.assertEqual(stats["after_bytes"], stats["budget_bytes"])
            self.assertEqual(json.loads(messages[-1]["content"]), data)

    def test_ignores_incomplete_output_protected_files_and_configured_values(self):
        observation = result("source.py:1: failure")
        with patch.object(self.tools, "_read_validated", side_effect=AssertionError("unexpected read")):
            for flag in ("interrupted", "output_truncated", "output_limited", "cancelled", "timed_out", "skipped",
                         "context_elided", "output_context_truncated", "error", "outcome"):
                self.assertFalse(locations(self.tools, self.command, {**observation, flag: True}))
            for extra in ({"approved": False}, {"returncode": 0}, {"returncode": -1}, {"output": "x" * 65537}):
                self.assertFalse(locations(self.tools, self.command, {**observation, **extra}))
        with closing(Tools(replace(self.config, disabled_tools=("read_file",)), self.fail)) as tools:
            self.assertFalse(locations(tools, self.command, observation))
            with self.assertRaisesRegex(ValueError, "disabled"):
                display(tools, self.command, observation)
        with closing(Tools(replace(self.config, api_key="private-value"), self.fail)) as tools:
            for tail in (b"\xff", b"\0", b"x" * MAX_FILE, b"private-value", b"sk-" + b"x" * 30):
                self.source.write_bytes(b"public\n" + tail)
                self.assertEqual(locations(tools, self.command, observation), [])
        self.source.write_bytes(b"public\n")
        (self.root / ".sprigignore").write_text("source.py\n", encoding="utf-8")
        self.assertFalse(locations(self.tools, self.command, observation))
        self.stop.set()
        with self.assertRaises(KeyboardInterrupt):
            locations(self.tools, self.command, observation)

    def test_work_per_check_bounded(self):
        paths = [f"file{i}.py" for i in range(15)]
        for path in paths:
            (self.root / path).write_bytes(b"pass\n")
        with patch.object(self.tools, "_read_validated", wraps=self.tools._read_validated) as read:
            rows = locations(self.tools, self.command, result("\n".join(p + ":1: failed" for p in paths)))
            self.assertEqual((len(rows), read.call_count), (4, 4))

    def test_symlink_rejected(self):
        try:
            (self.root / "link.py").symlink_to(self.source)
        except OSError:
            self.skipTest("symlink creation unavailable")
        self.assertEqual(locations(self.tools, self.command, result("link.py:1: bad")), [])

    def test_request_budget_and_unrelated_or_superseded_checks(self):
        check = call("selected", "run_check", {"index": 1})
        data = {**result("source.py:2: failed"), "check": 1, "overall_acceptance": False}
        messages = [{"role": "system", "content": "system"}, {"role": "user", "content": "x" * 4096}, check,
                    {"role": "tool", "tool_call_id": "selected", "content": json.dumps(data)}]
        self.assertIsNotNone(latest_failed_check(self.config, messages))
        self.assertIsNone(latest_failed_check(self.config, [*messages, {"role": "user", "content": "new"}]))
        self.assertIsNone(latest_failed_check(self.config, [*messages[:2],
                          call("selected", "run", {"argv": list(CHECK)}), messages[-1]]))
        self.assertIsNone(latest_failed_check(replace(self.config, check_cwds=("other",)), messages))
        agent = Agent(self.config, None, self.tools, self.fail)
        selected, stats = prepare_context(self.config, messages, agent.schemas)
        stats["budget_bytes"] = request_size(self.config, selected, agent.schemas)
        agent._show_check_locations(selected, stats, agent.schemas)
        self.assertEqual(selected, messages)
        stats["budget_bytes"] += 256
        agent._show_check_locations(selected, stats, agent.schemas)
        self.assertEqual(json.loads(selected[-1]["content"])["suggested_read_file"],
                         [{"path": "source.py", "offset": 1, "limit": 2}])
        self.assertEqual(stats["after_bytes"], request_size(self.config, selected, agent.schemas))
        self.assertNotIn("suggested_read_file", messages[-1]["content"])

    def test_chat_source_is_local_current_bounded_and_has_no_edit_id(self):
        (self.root / "check.py").write_text(SCRIPT, encoding="utf-8")
        outputs, approvals = [], []
        cfg = replace(self.config, max_output=400)
        with closing(Tools(cfg, lambda prompt: approvals.append(prompt) or True)) as tools:
            agent = Agent(cfg, None, tools, lambda _: None)
            history, _ = agent.verify()
            position = check_repro.catalog(cfg, history, 0)["failures"][0]["message"]
            original = json.dumps(history)
            self.source.write_bytes(b"updated\n\x1b[2J" + "界".encode() * 500)
            with patch("builtins.input", side_effect=[f"/repro source {position}", "/exit"]):
                cli.chat(agent, None, history, outputs.append, autostart=False)
            preview = next(item for item in outputs if "updated" in item)
            self.assertLessEqual(len(preview.encode()), cfg.max_output)
            self.assertNotIn("\x1b", preview)
            self.assertTrue(preview.endswith("..."))
            self.assertEqual(json.dumps(history), original)
            self.assertFalse(tools.read_versions.snapshot())
            self.assertEqual(len(approvals), 1)

    def test_actual_unittest_trace_drives_read_repair_and_acceptance(self):
        (self.root / "test_math.py").write_bytes(
            b"import unittest\nfrom source import broken\nclass Math(unittest.TestCase):\n"
            b"    def test_total(self):\n        self.assertEqual(broken(), 4)\n")
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                captured, approvals = [], []
                self.source.write_bytes(b"def broken():\n    # local marker\n    total = 0\n"
                                        + b"    total += 1\n" * 4 + b"    raise ValueError('bad')\n")

                def read(payload):
                    check = next(v for v in values(payload) if "suggested_read_file" in v)
                    self.assertIn("Current workspace", check["source_scope"])
                    self.assertEqual(check["failure_sources"], [{"positions_1based": [1], "suggestion_1based": 1}])
                    self.assertNotIn("local marker", json.dumps(payload))
                    self.assertFalse(tools.read_versions.snapshot())
                    target = next(args for args in check["suggested_read_file"] if args["path"] == "source.py")
                    self.assertEqual(target, {"path": "source.py", "symbol_line": 8})
                    self.assertTrue(any(args.get("symbol") == "Math.test_total" for args in check["suggested_read_file"]))
                    return answer(protocol, stream, calls=[("read", "read_file", target)])

                def edit(payload):
                    row = next(v for v in values(payload) if "read_id" in v and v.get("path") == "source.py")
                    self.assertIn("local marker", row["content"])
                    self.assertTrue(row["symbol_complete"])
                    self.assertEqual(row["symbol"], "broken")
                    self.assertNotIn("suggested_read_file", json.dumps(payload))
                    line = row["symbol_line"]
                    return answer(protocol, stream, calls=[("change", "edit_lines", {"path": row["path"],
                        "read_id": row["read_id"], "edits": [{"start_line": line, "end_line": line,
                        "new": "    return total\n"}]})])

                with backend(protocol, [read, edit, answer(protocol, stream, text="Done")], captured, stream=stream) as url:
                    cfg = replace(self.config, wire_api=protocol, base_url=url, proxy="direct", stream=stream,
                                  checks=((sys.executable, "-I", "-B", "-m", "unittest", "discover", "-q"),),
                                  check_before_task=True, max_steps=3, max_context_bytes=16384)
                    with closing(Tools(cfg, lambda prompt: approvals.append(prompt) or True)) as tools:
                        history, complete = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Repair the implementation")
                self.assertTrue(complete)
                self.assertNotIn("suggested_read_file", json.dumps(history))
                self.assertNotIn("failure_sources", json.dumps(history))
                self.assertEqual(len(approvals), 3)
                self.assertEqual(len(captured), 3)
                self.assertTrue(all(item["bytes"] <= cfg.max_context_bytes for item in captured))
                self.assertIn(b"return total", self.source.read_bytes())


class CheckSourceTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    click = ui.TuiTests.click

    async def test_enter_explains_a_report_without_any_local_test_definition(self):
        data = report("test_local.py::test_external[one]", "test_local.py::test_external[two]")
        (self.root / "check.py").write_text(f"print({data['output']!r})\nraise SystemExit(1)\n", encoding="utf-8")
        (self.root / "test_local.py").write_bytes(b"def test_other(): pass\n")
        self.config = replace(self.config, checks=(CHECK,))
        provider = ui.ScriptedProvider([])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            await ui.TuiTests.send_text(self, pilot, "/verify")
            await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen))
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: not app.busy)
            position = check_repro.catalog(self.config, app.messages, 0)["failures"][0]["message"]
            original = json.dumps(app.messages)
            await ui.TuiTests.send_text(self, pilot, f"/repro source {position}")
            await self.until(pilot, lambda: not app.busy and "当前文件未声明对应的测试函数" in app.transcript)
            self.assertIn("报告第 1、2 项", app.transcript)
            self.assertNotIn("test_other", app.transcript)
            self.assertEqual(json.dumps(app.messages), original)
            self.assertFalse(app.tools.read_versions.snapshot())
            self.assertEqual(provider.calls, [])

    async def test_enter_previews_source_without_running_or_sending_another_task(self):
        (self.root / "check.py").write_text(SCRIPT, encoding="utf-8")
        (self.root / "source.py").write_bytes(b"def value():\n    return 2468\n")
        self.config = replace(self.config, checks=(CHECK,))
        provider = ui.ScriptedProvider([])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            app.slash_command("/verify")
            await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen))
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: not app.busy)
            position = check_repro.catalog(self.config, app.messages, 0)["failures"][0]["message"]
            original = json.dumps(app.messages)
            editor = app.query_one("#task", TaskInput)
            editor.load_text(f"/repro source {position}")
            editor.focus()
            await pilot.press("enter")
            await self.until(pilot, lambda: not app.busy and "> 2:     return 2468" in app.transcript)
            self.assertEqual(json.dumps(app.messages), original)
            self.assertEqual(app.task_status, 2)
            self.assertEqual(provider.calls, [])
