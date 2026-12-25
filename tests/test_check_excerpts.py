"""User-selected failure context, scoped guidance and versioned one-response repairs."""

from contextlib import closing
from dataclasses import replace
import hashlib
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context, request_size
from sprig_agent.json_budget import encoded_size
from sprig_agent.provider import Provider
from sprig_agent.revisions import MAX_READ_VERSIONS, valid_read_id
from sprig_agent.session import validate_history
from sprig_agent.tools import MAX_FILE, Tools
from tests.test_check_failures import report, result
from tests.test_glob_protocols import answer, values
from tests.test_named_reads import call
from tests.test_native_protocols import backend


class CheckExcerptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.lib = self.root / "lib"
        self.lib.mkdir()
        self.source = self.lib / "calc.py"
        self.original = 'def answer():\r\n    count = 42  # 计算结果\r\n    return wrong_value\r\n'.encode()
        self.source.write_bytes(self.original)
        self.rules = self.lib / "AGENTS.md"
        self.rules.write_bytes(b"SCOPED_CALC_RULE\n")
        self.check = (sys.executable, "-I", "-B", "-m", "unittest", "discover", "-q")
        self.config = Config(self.root, "fixture", proxy="direct", max_context_bytes=16384, max_steps=1,
                             checks=(self.check,), check_source_paths=("lib/",))
        self.stop = threading.Event()
        self.observation = result('  File "lib/calc.py", line 3, in answer\nNameError: failure\n')

    def project(self, tools, observation=None, *, ceiling=None, sending=True, hook=None, later=None):
        cfg = tools.config
        data = {"check": 1, "overall_acceptance": False, "cwd": cfg.fixed_checks()[0][1],
                **(observation or self.observation)}
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "Repair"},
                   call("test", "run_check", {"index": 1}),
                   {"role": "tool", "tool_call_id": "test", "content": json.dumps(data)}]
        if later:
            history.append({"role": "user", "content": later})
        agent = Agent(cfg, None, tools, self.fail, cancel_event=self.stop)
        msgs, stats = prepare_context(cfg, history, agent.schemas)
        if ceiling is not None:
            stats["budget_bytes"] = ceiling
        records = tools.instructions.context() if sending else None
        fit = agent._fit_tool_observations

        def inspect(*args):
            fitted = fit(*args)
            if hook and any("source_excerpts" in row for row in args[-1].values()):
                hook()
            return fitted

        with patch.object(agent, "_fit_tool_observations", side_effect=inspect):
            agent._show_check_locations(msgs, stats, agent.schemas, records=records)
        self.assertEqual(stats["after_bytes"], request_size(cfg, msgs, agent.schemas))
        self.assertLessEqual(stats["after_bytes"], stats["budget_bytes"])
        self.assertNotIn("source_excerpts", json.dumps(history))
        self.assertNotIn("SCOPED_CALC_RULE", json.dumps(history))
        return json.loads(msgs[3]["content"]), msgs[0]["content"], records, stats["after_bytes"]

    def batch(self, tools, observations, *, exact_hints=None):
        cfg = tools.config
        intent = {"role": "assistant", "content": None, "tool_calls": []}
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "Repair"}, intent]
        for i, (number, observation) in enumerate(observations):
            identity = f"check{i}"
            intent["tool_calls"].extend(call(identity, "run_check", {"index": number})["tool_calls"])
            data = {"check": number, "overall_acceptance": False, **observation}
            history.append({"role": "tool", "tool_call_id": identity, "content": json.dumps(data, ensure_ascii=False)})
        agent = Agent(cfg, None, tools, self.fail)
        msgs, stats = prepare_context(cfg, history, agent.schemas)
        if exact_hints is not None:
            expected = msgs[:3]
            for row, hint in zip(msgs[3:], exact_hints, strict=True):
                value = {**json.loads(row["content"]), "suggested_read_file": [hint],
                         "source_scope": "Current workspace only. External tests or earlier versions may differ."}
                expected.append({**row, "content": json.dumps(value, ensure_ascii=False)})
            stats["budget_bytes"] = request_size(cfg, expected, agent.schemas)
        agent._show_check_locations(msgs, stats, agent.schemas, records=tools.instructions.context())
        self.assertEqual(request_size(cfg, msgs, agent.schemas), stats["after_bytes"])
        self.assertLessEqual(stats["after_bytes"], stats["budget_bytes"])
        self.assertNotIn("suggested_read_file", json.dumps(history))
        if exact_hints is not None:
            self.assertEqual(stats["after_bytes"], stats["budget_bytes"])
            for observed, wanted in zip(msgs[3:], expected[3:], strict=True):
                self.assertEqual(json.loads(observed["content"]), json.loads(wanted["content"]))
        return [json.loads(row["content"]) for row in msgs[3:]]

    def test_noisy_suites_share_the_file_and_excerpt_caps_and_keep_local_ordinals(self):
        cfg = replace(self.config, checks=(self.check, self.check + ("-f",)), max_context_bytes=65536)
        observations = []
        for n in (1, 2):
            cases = []
            for i in range(5):
                path = f"lib/test_{n}_{i}.py"
                (self.root / path).write_bytes(b"def test_a():\n    # " + b"x" * 2600 + b"\n    pass\n")
                cases.append(path + "::test_a")
            observations.append((n, report(*cases)))
        with closing(Tools(cfg, self.fail)) as tools:
            with patch.object(tools, "_read_validated", wraps=tools._read_validated) as read:
                rows = self.batch(tools, observations)
            self.assertEqual(read.call_count, 4)
            self.assertEqual(len(tools.read_versions.snapshot()), 4)
            self.assertLessEqual(sum(encoded_size(r["source_excerpts"]) for r in rows), 8192)
            for n, row in enumerate(rows, 1):
                paths = [f"lib/test_{n}_{i}.py" for i in (0, 1)]
                self.assertEqual([r["path"] for r in row["suggested_read_file"]], paths)
                self.assertEqual(row["failure_sources"], [
                    {"positions_1based": [i], "suggestion_1based": i} for i in (1, 2)])
                self.assertEqual([r["path"] for r in row["source_excerpts"]], paths)
                self.assertEqual([r["suggestion_1based"] for r in row["source_excerpts"]], [1, 2])

    def test_batch_reserves_one_location_each_before_enriching_links_or_source(self):
        (self.lib / "other.py").write_bytes(b"def b():\n    return missing_b\n")
        (self.lib / "extra.py").write_bytes(b"def extra():\n    return missing_extra\n")
        left = report("lib/calc.py::answer")
        noisy = report("lib/other.py::b", "lib/extra.py::extra")
        for api in ("chat_completions", "messages", "responses"):
            cfg = replace(self.config, checks=(self.check, self.check + ("-f",)), wire_api=api)
            with self.subTest(api=api), closing(Tools(cfg, self.fail)) as tools:
                self.batch(tools, [(1, left), (2, noisy)], exact_hints=[
                    {"path": "lib/calc.py", "symbol": "answer"}, {"path": "lib/other.py", "symbol": "b"}])
                self.assertFalse(tools.read_versions.snapshot())

    def test_newest_attempt_supersedes_earlier_failure_even_when_incomplete(self):
        cfg = replace(self.config, checks=(self.check, self.check + ("-f",)))
        (self.lib / "other.py").write_bytes(b"def b():\n    return missing_b\n")
        for latest in (result("OK", 0), result("lib/calc.py:1: error", timed_out=True), {"approved": False}):
            with self.subTest(latest=latest), closing(Tools(cfg, self.fail)) as tools:
                rows = self.batch(tools, [(1, self.observation), (2, result("lib/other.py:2: failed")), (1, latest)])
                self.assertNotIn("suggested_read_file", rows[0])
                self.assertNotIn("suggested_read_file", rows[2])
                self.assertEqual(rows[1]["source_excerpts"][0]["path"], "lib/other.py")
                self.assertEqual(len(tools.read_versions.snapshot()), 1)

    def test_same_location_can_have_two_hints_but_one_copy_of_approved_source(self):
        cfg = replace(self.config, checks=(self.check, self.check + ("-f",)))
        with closing(Tools(cfg, self.fail)) as tools:
            with patch.object(tools, "_read_validated", wraps=tools._read_validated) as read:
                rows = self.batch(tools, [(1, self.observation), (2, self.observation)])
            self.assertEqual(read.call_count, 1)
            self.assertEqual(rows[0]["suggested_read_file"], rows[1]["suggested_read_file"])
            self.assertNotIn("source_excerpts", rows[0])
            self.assertEqual(rows[1]["source_excerpts"][0]["path"], "lib/calc.py")
            self.assertEqual(len(tools.read_versions.snapshot()), 1)

    def test_each_check_respects_other_check_paths_and_source_opt_in(self):
        helper = self.lib / "runner.py"
        helper.write_bytes(b"hidden_runner_body\n")
        checks = (self.check, (sys.executable, str(helper)))
        for paths, code in product(((), ("lib/",)), (0, 1)):
            observations = [(1, result("lib/runner.py:1: error\nlib/calc.py:3: error")),
                            (2, result("no source information", code))]
            cfg = replace(self.config, checks=checks, check_source_paths=paths)
            with self.subTest(paths=paths, code=code), closing(Tools(cfg, self.fail)) as tools:
                first, second = self.batch(tools, observations)
                self.assertEqual([r["path"] for r in first["suggested_read_file"]], ["lib/calc.py"])
                self.assertNotIn("hidden_runner_body", str(first))
                self.assertEqual("source_excerpts" in first, bool(paths))
                self.assertEqual(bool(tools.read_versions.snapshot()), bool(paths))
                self.assertNotIn("suggested_read_file", second)

    def test_partial_fit_retries_a_duplicate_location_under_the_other_results_cap(self):
        cfg = replace(self.config, checks=(self.check, self.check + ("-f",)), max_output=1024)
        long = result("x" * 590 + "\nlib/calc.py:3: failed")
        with closing(Tools(cfg, self.fail)) as tools:
            first, second = self.batch(tools, [(1, self.observation), (2, long)])
            self.assertIn("suggested_read_file", second)
            self.assertNotIn("source_excerpts", second)
            self.assertIn("source_excerpts", first)
            self.assertEqual(len(tools.read_versions.snapshot()), 1)

    def test_only_trusted_paths_and_live_requests_have_source_or_versions(self):
        for paths, allowed in (((), False), (("lib",), False), (("li/",), False),
                               (("lib/calc.py/",), False), (("lib/calc.py",), True), (("lib/",), True)):
            with self.subTest(paths=paths), closing(Tools(replace(self.config, check_source_paths=paths), self.fail)) as tools:
                preview, _, _, _ = self.project(tools, sending=False)
                self.assertNotIn("source_excerpts", preview)
                self.assertFalse(tools.read_versions.snapshot())
                with patch.object(tools, "_read_validated", wraps=tools._read_validated) as read:
                    row, system, rules, _ = self.project(tools)
                read.assert_called_once_with("lib/calc.py", scan_limit=MAX_FILE)
                self.assertIn("suggested_read_file", row)
                self.assertEqual("source_excerpts" in row, allowed)
                self.assertEqual("SCOPED_CALC_RULE" in system, allowed)
                self.assertEqual(len(rules), int(allowed))
                self.assertEqual(tools.instructions.scopes, {()})
                self.assertIsNone(tools.instructions.served)
                self.assertEqual(len(tools.read_versions.snapshot()), int(allowed))
                if allowed:
                    snippet, = row["source_excerpts"]
                    self.assertEqual(snippet["suggestion_1based"], 1)
                    self.assertEqual(snippet["focus_line"], 3)
                    self.assertIn("2:     count = 42  # 计算结果\r\n", snippet["content"])
                    self.assertEqual(tools.read_versions.resolve(snippet["read_id"], ("lib", "calc.py")),
                                     hashlib.sha256(self.original).hexdigest())

    def test_nested_check_cwd_grouped_test_names_and_unselected_sibling(self):
        (self.lib / "test_unit.py").write_bytes(b"def test_a():\n    assert 4\n\ndef test_b():\n    assert 5\n")
        (self.lib / "test_other.py").write_bytes(b"def test_c():\n    assert 'OTHER_BODY'\n")
        cfg = replace(self.config, check_source_paths=("lib/test_unit.py",), check_cwds=("lib",))
        obs = report("test_other.py::test_c", "test_unit.py::test_a[p]", "test_unit.py::test_a[q]",
                     "test_unit.py::test_b")
        with closing(Tools(cfg, self.fail)) as tools:
            row, system, records, _ = self.project(tools, obs)
            a, b = row["source_excerpts"]
            self.assertEqual([a["suggestion_1based"], b["suggestion_1based"]], [2, 3])
            self.assertEqual(a["read_id"], b["read_id"])
            self.assertEqual(a["content"], "1: def test_a():\n2:     assert 4\n")
            self.assertIn("5:     assert 5", b["content"])
            self.assertNotIn("OTHER_BODY", str(row))
            self.assertEqual(row["failure_sources"][1]["positions_1based"], [2, 3])
            self.assertEqual(system.count("SCOPED_CALC_RULE"), 1)
            self.assertEqual(len(records), 1)

    def test_incomplete_unapproved_superseded_and_disabled_checks_have_no_automatic_source(self):
        with closing(Tools(self.config, self.fail)) as tools:
            for change in ({"output_limited": True}, {"output_truncated": True}, {"output_context_truncated": True},
                           {"approved": False}, {"error": "interrupted"}, {"cancelled": True},
                           {"returncode": 0}, {"returncode": -1}, {"returncode": True}, {"check": 2}):
                self.assertNotIn("source_excerpts", self.project(tools, {**self.observation, **change})[0])
            self.assertNotIn("source_excerpts", self.project(tools, later="New guidance")[0])
            with patch.object(tools.jobs, "unsettled", return_value=True):
                self.assertNotIn("source_excerpts", self.project(tools)[0])
            self.assertFalse(tools.read_versions.snapshot())
        for disabled in ("read_file", "edit_lines"):
            with closing(Tools(replace(self.config, disabled_tools=(disabled,)), self.fail)) as tools:
                row, *_ = self.project(tools)
                self.assertEqual("source_excerpts" in row, disabled == "edit_lines")
                self.assertNotIn("read_id", str(row))
                self.assertFalse(tools.read_versions.snapshot())

    def test_no_private_content_from_failed_check_even_outside_excerpt(self):
        private = str(self.root.parent / "private-runner.py")
        cfg = replace(self.config, checks=((sys.executable, private),), api_key="test-private-credential")
        with closing(Tools(cfg, self.fail)) as tools:
            for suffix in (b"\x00", b"\xff", b"x" * MAX_FILE, b"test-private-credential", b"sk-" + b"x" * 42):
                self.source.write_bytes(self.original + b"\n" * 50 + suffix)
                self.assertNotIn("source_excerpts", self.project(tools)[0])
            self.source.write_bytes(self.original + ("# " + private + "\n").encode())
            row, *_ = self.project(tools)
            self.assertIn("source_excerpts", row)
            self.assertNotIn("private-runner", str(row))
            self.assertEqual(row["source_excerpts"][0]["end_line"], 3)
            self.source.write_bytes(self.original)
            (self.root / ".sprigignore").write_bytes(b"lib/calc.py\n")
            self.assertNotIn("source_excerpts", self.project(tools)[0])
            for path in (".env", "../private.py", "lib/../other.py", "file://remote/lib/calc.py"):
                self.assertNotIn("source_excerpts", self.project(tools, result(path + ":3: error"))[0])

    def test_exact_wire_and_display_limits_never_split_a_line_or_issue_an_unshown_id(self):
        long = ('    # "汉\\字" ' * 4 + '\r\n') * 100
        self.source.write_bytes(("def example():\r\n" + long + "    raise ValueError('bad')\r\n").encode())
        obs = result("lib/calc.py:102: error")
        for api in ("chat_completions", "messages", "responses"):
            cfg = replace(self.config, wire_api=api)
            with self.subTest(api=api), closing(Tools(cfg, self.fail)) as tools:
                row, _, _, full = self.project(tools, obs)
                first, = row["source_excerpts"]
                self.assertEqual([first["start_line"], first["end_line"]], [79, 102])
                row, _, _, smaller = self.project(tools, obs, ceiling=full - 1)
                item, = row["source_excerpts"]
                self.assertEqual(item["focus_line"], 102)
                self.assertTrue(item["content"].endswith("102:     raise ValueError('bad')\r\n"))
                self.assertLess(smaller, full)
                row, _, _, one = self.project(tools, obs, ceiling=smaller - 1)
                self.assertEqual(row["source_excerpts"][0]["start_line"], 102)
                for n in range(MAX_READ_VERSIONS):
                    tools.read_versions.remember((str(n),), "b" * 64)
                previous = tools.read_versions.snapshot()
                row, prompt, rules, _ = self.project(tools, obs, ceiling=one - 1)
                self.assertNotIn("source_excerpts", row)
                self.assertIn("suggested_read_file", row)
                self.assertNotIn("SCOPED_CALC_RULE", prompt)
                self.assertFalse(rules)
                self.assertEqual(previous, tools.read_versions.snapshot())
        with closing(Tools(replace(self.config, max_output=760), self.fail)) as tools:
            row, *_ = self.project(tools, obs)
            self.assertLessEqual(len(json.dumps(row, ensure_ascii=False).encode()), 760)
            self.assertIn("source_excerpts", row)

    def test_invalid_rules_late_exclusions_and_cancellation_do_not_publish_trials(self):
        with closing(Tools(self.config, self.fail, cancel_event=self.stop)) as tools:
            for rules in (b"x" * 16385, b"\xff", b"x" * 13500):
                self.rules.write_bytes(rules)
                self.assertNotIn("source_excerpts", self.project(tools)[0])
                self.assertFalse(tools.read_versions.snapshot())
            self.rules.write_bytes(b"SCOPED_CALC_RULE")
            for hook in (lambda: self.rules.write_bytes(b"CHANGED"),
                         lambda: (self.root / ".sprigignore").write_bytes(b"lib/calc.py\n")):
                row, prompt, records, _ = self.project(tools, hook=hook)
                self.assertNotIn("source_excerpts", row)
                self.assertNotIn("SCOPED_CALC_RULE", prompt)
                self.assertFalse(records)
                self.assertFalse(tools.read_versions.snapshot())
            (self.root / ".sprigignore").unlink()
            with self.assertRaises(KeyboardInterrupt):
                self.project(tools, hook=self.stop.set)
            self.assertFalse(tools.read_versions.snapshot())

    def test_two_failures_get_their_lines_before_expanding_the_first(self):
        (self.lib / "other.py").write_bytes(b"def b():\n    return missing_b\n")
        self.source.write_bytes(b"def a():\n" + (b"    # " + b"x" * 100 + b"\n") * 18 + b"    return missing_a\n")
        observation = result("lib/calc.py:20: error\nlib/other.py:2: error")
        with closing(Tools(replace(self.config, max_output=1024), self.fail)) as tools:
            row, system, _, _ = self.project(tools, observation)
            a, b = row["source_excerpts"]
            self.assertIn("20:     return missing_a", a["content"])
            self.assertIn("2:     return missing_b", b["content"])
            self.assertEqual(system.count("SCOPED_CALC_RULE"), 1)
            self.assertEqual({a["read_id"], b["read_id"]}, set(dict(tools.read_versions.snapshot())))
            self.assertLessEqual(len(json.dumps(row, ensure_ascii=False).encode()), 1024)

    def test_overlong_target_and_out_of_scope_diagnostics_only_keep_locations(self):
        self.source.write_bytes(b"code\n" + b"b" * 9000 + b"\n" + b"x" * 4100)
        with closing(Tools(self.config, self.fail)) as tools:
            row, _, _, _ = self.project(tools)
            self.assertIn("suggested_read_file", row)
            self.assertNotIn("source_excerpts", row)
            self.assertFalse(tools.read_versions.snapshot())
        (self.root / "libExtra").mkdir()
        (self.root / "libExtra/calc.py").write_bytes(self.original)
        with closing(Tools(self.config, self.fail)) as tools:
            row, *_ = self.project(tools, result("libExtra/calc.py:2: error"))
            self.assertNotIn("source_excerpts", row)
            self.assertFalse(tools.read_versions.snapshot())

    def write_test(self):
        (self.lib / "__init__.py").touch()
        (self.root / "test_calc.py").write_bytes(
            b"from lib.calc import answer\nfrom unittest import TestCase\nclass Numbers(TestCase):\n"
            b"    def test_value(self):\n        # EXPECTED_MARKER\n        self.assertEqual(answer(), 42)\n")

    def edit(self, payload, api, stream, tools):
        check = next(row for row in values(payload) if "source_excerpts" in row)
        excerpt, = [row for row in check["source_excerpts"] if row["path"] == "lib/calc.py"]
        self.assertIn("SCOPED_CALC_RULE", json.dumps(payload))
        self.assertIn("2:     count = 42  # 计算结果\r\n", excerpt["content"])
        self.assertEqual(excerpt["focus_line"], 3)
        self.assertTrue(valid_read_id(excerpt["read_id"]))
        self.assertEqual(tools.read_versions.resolve(excerpt["read_id"], ("lib", "calc.py")),
                         hashlib.sha256(self.original).hexdigest())
        return answer(api, stream, calls=[("change", "edit_lines", {
            "path": excerpt["path"], "read_id": excerpt["read_id"],
            "edits": [{"start_line": 3, "end_line": 3, "lines": ["    return count"]}]})])

    def test_real_failure_to_approved_repair_and_acceptance_in_one_response(self):
        self.write_test()
        for api, stream, mode in product(("chat_completions", "messages", "responses"),
                                         (False, True), ("tool_calls", "observations")):
            with self.subTest(api=api, stream=stream, mode=mode):
                self.source.write_bytes(self.original)
                approvals, captured, log = [], [], []

                def edit(payload):
                    check = next(row for row in values(payload) if "source_excerpts" in row)
                    self.assertEqual(len(check["source_excerpts"]), 2)
                    self.assertIn("EXPECTED_MARKER", str(check["source_excerpts"]))
                    return self.edit(payload, api, stream, tools)

                with backend(api, [edit], captured, stream=stream) as url:
                    config = replace(self.config, base_url=url, wire_api=api, stream=stream, check_before_task=True,
                                     check_history_format=mode, check_source_paths=("lib/", "test_calc.py"))
                    with closing(Tools(config, lambda msg: approvals.append(msg.split()[0]) or True)) as tools:
                        history, done = Agent(config, Provider(config), tools, log.append).run("Repair answer")
                self.assertTrue(done)
                self.assertEqual(validate_history(history), history)
                self.assertEqual(len(captured), 1)
                self.assertLessEqual(captured[0]["bytes"], config.max_context_bytes)
                self.assertEqual(approvals, ["RUN", "WRITE", "RUN"])
                self.assertEqual(self.source.read_bytes(), self.original.replace(b"wrong_value", b"count"))
                self.assertTrue(any("[check context]" in msg and "2 " in msg for msg in log))
                self.assertNotIn("source_excerpts", json.dumps(history))
                self.assertNotIn("EXPECTED_MARKER", json.dumps(history))

    def test_failed_edit_check_supplies_the_next_repair_without_replacing_acceptance(self):
        self.write_test()
        (self.root / "marker.txt").write_bytes(b"pending")
        api, stream = "responses", False
        approvals, captured = [], []
        first = answer(api, stream, calls=[("seed", "edit_file", {
            "path": "marker.txt", "old": "pending", "new": "ready"})])
        with backend(api, [first, lambda payload: self.edit(payload, api, stream, tools)], captured) as url:
            cfg = replace(self.config, base_url=url, wire_api=api, stream=stream, max_steps=2, check_after_edit=True)
            with closing(Tools(cfg, lambda msg: approvals.append(msg.split()[0]) or True)) as tools:
                history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Prepare and repair")
        self.assertTrue(done)
        self.assertEqual(len(captured), 2)
        self.assertNotIn("source_excerpts", json.dumps(captured[0]["body"]))
        self.assertEqual({row["name"] for row in captured[1]["body"]["tools"]}, {"edit_lines", "edit_file"})
        self.assertNotIn("source_excerpts", json.dumps(history))
        self.assertEqual(approvals, ["WRITE", "RUN", "WRITE", "RUN"])
        self.assertTrue(history[-1]["tool_call_id"].startswith("sprig-check-"))
        self.assertEqual(self.source.read_bytes(), self.original.replace(b"wrong_value", b"count"))

    def test_two_failing_check_directories_can_be_repaired_in_one_response(self):
        directories = ("left", "right")
        for folder in directories:
            root = self.lib / folder
            root.mkdir()
            (root / "AGENTS.md").write_bytes(f"RULE_{folder}\n".encode())
            (root / "check.py").write_bytes(
                b"from pathlib import Path\n"
                b"if Path('calc.py').read_bytes() != b'value = 42\\n':\n"
                b"    print('calc.py:1: wrong value')\n"
                b"    raise SystemExit(1)\n")
        command = (sys.executable, "-I", "-B", "check.py")
        for api, stream, mode in product(("chat_completions", "messages", "responses"),
                                         (False, True), ("observations", "tool_calls")):
            with self.subTest(api=api, stream=stream, mode=mode):
                for folder in directories:
                    (self.lib / folder / "calc.py").write_bytes(f"value = {folder!r}\n".encode())
                approvals, captured, log = [], [], []

                def repair(payload):
                    calls = []
                    for row in values(payload):
                        for item in row.get("source_excerpts", []):
                            calls.append((f"edit{len(calls)}", "edit_lines", {
                                "path": item["path"], "read_id": item["read_id"],
                                "edits": [{"start_line": 1, "end_line": 1, "lines": ["value = 42"]}]}))
                    return answer(api, stream, calls=calls)

                with backend(api, [repair], captured, stream=stream) as url:
                    cfg = replace(self.config, base_url=url, wire_api=api, stream=stream, check_before_task=True,
                                  checks=(command, command), check_cwds=("lib/left", "lib/right"),
                                  max_context_bytes=32768, check_history_format=mode)
                    with closing(Tools(cfg, lambda msg: approvals.append(msg.split()[0]) or True)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, log.append).run("Repair both packages")
                self.assertTrue(done)
                self.assertEqual(approvals, ["RUN", "RUN", "WRITE", "WRITE", "RUN", "RUN"])
                self.assertEqual(len(captured), 1)
                self.assertLessEqual(captured[0]["bytes"], cfg.max_context_bytes)
                payload = captured[0]["body"]
                observations = [row for row in values(payload) if "source_excerpts" in row]
                self.assertEqual(len(observations), 2)
                self.assertEqual(json.dumps(payload).count("SCOPED_CALC_RULE"), 1)
                for folder, obs in zip(directories, observations):
                    item, = obs["source_excerpts"]
                    self.assertEqual(item["path"], f"lib/{folder}/calc.py")
                    self.assertEqual(item["suggestion_1based"], 1)
                    self.assertEqual(obs["suggested_read_file"][0]["path"], item["path"])
                    self.assertEqual(item["content"], f"1: value = {folder!r}\n")
                    self.assertEqual(json.dumps(payload).count(f"RULE_{folder}"), 1)
                    self.assertEqual((self.lib / folder / "calc.py").read_bytes(), b"value = 42\n")
                self.assertTrue(any("[check context]" in msg and "2 failed checks" in msg for msg in log))
                self.assertNotIn("source_excerpts", json.dumps(history))
                self.assertEqual(history, validate_history(history))

    def test_resumed_read_notice_stays_last_when_a_baseline_excerpt_adds_scoped_guidance(self):
        for focus in (False, True):
            with self.subTest(focus=focus):
                self.check_resumed_notice(focus)

    def check_resumed_notice(self, focus):
        self.write_test()
        cfg = replace(self.config, check_before_task=True, check_after_edit=focus)
        args = {"path": "test_calc.py"}
        with closing(Tools(cfg, self.fail)) as previous:
            old = previous.execute("read_file", args)
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "Repair answer"},
                   call("past", "read_file", args),
                   {"role": "tool", "tool_call_id": "past", "content": json.dumps(old)}]
        provider = Mock()
        provider.complete.return_value = call("inspect", "list_files", {})
        with closing(Tools(cfg, lambda msg: msg.startswith("RUN"))) as tools:
            Agent(cfg, provider, tools, lambda _: None).run(messages=history)
            messages, schemas = provider.complete.call_args.args
            names = {row["function"]["name"] for row in schemas}
            self.assertEqual("read_file" in names, not focus)
            self.assertIn("patch_files", names)
            self.assertLessEqual(request_size(cfg, messages, schemas), cfg.max_context_bytes)
            system = messages[0]["content"]
            self.assertIn("SCOPED_CALC_RULE", system)
            restored, = json.loads(system.rsplit("\n", 1)[-1])
            self.assertEqual(restored["path"], args["path"])
            self.assertEqual(restored["previous_read_id"], old["read_id"])
            excerpt, = next(row["source_excerpts"] for row in values(messages) if "source_excerpts" in row)
            self.assertEqual(excerpt["path"], "lib/calc.py")
            self.assertTrue(valid_read_id(excerpt["read_id"]))
            self.assertNotEqual(excerpt["read_id"], restored["read_id"])

    def test_next_unrelated_tool_turn_does_not_replay_the_excerpt_or_its_scope(self):
        self.write_test()
        api, stream = "chat_completions", False
        captured = []
        replies = [answer(api, stream, calls=[("inspect", "list_files", {})]),
                   answer(api, stream, text="Still investigating")]
        with backend(api, replies, captured) as url:
            cfg = replace(self.config, base_url=url, wire_api=api, stream=stream, max_steps=2, check_before_task=True)
            with closing(Tools(cfg, lambda msg: msg.startswith("RUN"))) as tools:
                history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Investigate")
        self.assertFalse(done)
        first, second = (json.dumps(entry["body"]) for entry in captured)
        for value in ("source_excerpts", "SCOPED_CALC_RULE"):
            self.assertIn(value, first)
            self.assertNotIn(value, second)
            self.assertNotIn(value, json.dumps(history))

    def test_numbered_check_never_bypasses_rejection_or_stale_file_and_rule_guards(self):
        self.write_test()
        api, stream = "messages", True
        for action in ("reject", "changed", "instructions", "approve"):
            with self.subTest(action=action):
                self.rules.write_bytes(b"SCOPED_CALC_RULE")
                self.source.write_bytes(self.original)
                approvals, captured = [], []

                def approve(text):
                    approvals.append(text.split()[0])
                    return action != "reject" or not text.startswith("WRITE")

                def edit(payload):
                    self.assertNotIn("EXPECTED_MARKER", json.dumps(payload))
                    proposal = self.edit(payload, api, stream, tools)
                    if action == "changed":
                        self.source.write_bytes(b"# user change\n")
                    if action == "instructions":
                        self.rules.write_bytes(b"OTHER_RULE\n")
                    return proposal

                first = answer(api, stream, calls=[("test", "run_check", {"index": 1})])
                with backend(api, [first, edit], captured, stream=stream) as url:
                    cfg = replace(self.config, base_url=url, wire_api=api, stream=stream, max_steps=2)
                    with closing(Tools(cfg, approve)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Repair answer")
                self.assertEqual(len(captured), 2)
                self.assertEqual(done, action == "approve")
                self.assertEqual(approvals, {"approve": ["RUN", "WRITE", "RUN"],
                                             "reject": ["RUN", "WRITE"]}.get(action, ["RUN"]))
                self.assertNotIn("source_excerpts", json.dumps(history))
                self.assertEqual(self.source.read_bytes(), {"approve": self.original.replace(b"wrong_value", b"count"),
                                                           "changed": b"# user change\n"}.get(action, self.original))
