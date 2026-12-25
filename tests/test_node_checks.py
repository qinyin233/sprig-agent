"""Node check comparisons and version-bound repairs, with no model service."""

from contextlib import closing
from itertools import product
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from sprig_agent.agent import Agent
from sprig_agent.check_failures import failure_delta, failure_list
from sprig_agent.check_sources import suggestions
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_check_failures import result
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


def sample(reporter, *titles, path="unit test.mjs", line=2):
    prefix = "# " if reporter == "tap" else "ℹ "
    counts = (max(1, len(titles)), 0, int(not titles), len(titles), 0, 0, 0, 2.4)
    keys = "tests suites pass fail cancelled skipped todo duration_ms".split()
    footer = [f"{prefix}{key} {count}" for key, count in zip(keys, counts)]
    if reporter == "tap":
        rows = ["TAP version 13"]
        for n, title in enumerate(titles, 1):
            rows.extend([f"# Subtest: {title}", f"not ok {n} - {title}", "  ---", "  duration_ms: 1.2",
                         "  type: 'test'", f"  location: '{path}:{line + n}:1'",
                         "  failureType: 'testCodeFailure'", "  error: |-", "    bogus (unrelated.js:1:1)",
                         "  stack: |-", f"    calculate (src/{n}.js:1:8)", "  ..."])
        if not titles:
            rows.extend(["# Subtest: ok", "ok 1 - ok", "  ---", "  duration_ms: 1.2", "  type: 'test'", "  ..."])
        return "\n".join([*rows, f"1..{counts[0]}", *footer])
    marks = [f"✖ {title} (1.2ms)" for title in titles]
    rows = [*(marks or ["✔ ok (1.2ms)"]), *footer]
    if marks:
        rows.extend(["", "✖ failing tests:"])
        for n, mark in enumerate(marks, 1):
            rows.extend(["", f"test at {path}:{line + n}:1", mark, "  Error: invalid value",
                         f"      at calculate (src/{n}.js:1:8)"])
    return "\n".join(rows)


class NodeCheckTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / "src").mkdir()

    def test_same_total_distinguishes_changed_failures_across_edits(self):
        for reporter in ("tap", "spec"):
            with self.subTest(reporter=reporter):
                before = failure_list(result(sample(reporter, "old", "repeated δ")))
                output = sample(reporter, "repeated δ", "new", line=13).replace("1.2", "0.05")
                after = failure_list(result(output))
                self.assertEqual(failure_delta(before, after), {
                    "format": "node_" + reporter, "new": 1, "repeated": 1,
                    "no_longer_listed": 1, "first_new_positions_1based": [2]})
                other = failure_list(result(sample(reporter, "new", path="other.mjs")))
                self.assertEqual(failure_delta(after, other)["repeated"], 0)
                passed = failure_list(result(sample(reporter), 0))
                self.assertEqual(failure_delta(after, passed)["no_longer_listed"], 2)
        self.assertIsNone(failure_delta(before, failure_list(result(sample("tap", "new")))))

    def test_reject_ambiguous_truncated_and_inconsistent_reports(self):
        for reporter in ("tap", "spec"):
            value = sample(reporter, "name")
            for text in (value.replace("tests 1", "tests 2"), value.replace("fail 1", "fail 2"),
                         value.replace("cancelled 0", "cancelled 1"), value.replace("duration_ms 2.4", ""),
                         value.replace(":3:1", ":0:1"), value + "\n" + value, sample(reporter, "dup", "dup"),
                         sample(reporter, "[REDACTED]"), sample(reporter, "x", path="[check path]")):
                with self.subTest(reporter=reporter, text=text[:50]):
                    self.assertIsNone(failure_list(result(text)))
            for flags in ({"approved": False}, {"timed_out": True}, {"output_truncated": True}, {"code": 0}):
                self.assertIsNone(failure_list(result(value, **flags)))
        self.assertIsNone(failure_list(result(sample("tap", "x").replace("  ...", ""))))
        self.assertIsNone(failure_list(result(sample("tap", "x").replace("1..1", "1..2"))))
        self.assertIsNone(failure_list(result(sample("spec", "x").split("test at ")[0])))

    def test_duplicate_title_on_a_passing_test_cannot_hide_a_swapped_failure(self):
        for reporter in ("tap", "spec"):
            text = sample(reporter, "same").replace("tests 1", "tests 2").replace("pass 0", "pass 1")
            if reporter == "tap":
                text = text.replace("1..1", "# Subtest: same\nok 2 - same\n  ---\n  type: 'test'\n  ...\n1..2")
            else:
                text = "✔ same (0.23ms)\n" + text
            self.assertIsNone(failure_list(result(text)))
            self.assertIsNotNone(failure_list(result(text.replace("ok 2 - same", "ok 2 - other")
                                                      .replace("✔ same", "✔ other"))))

    def test_shared_implementation_groups_positions_and_never_reads_the_error_message(self):
        (self.root / "src" / "1.js").write_bytes(b"throw Error()\n")
        (self.root / "unrelated.js").write_bytes(b"unrelated()\n")
        with closing(Tools(Config(self.root, "fixture"), self.fail)) as tools:
            for reporter in ("tap", "spec"):
                text = sample(reporter, "one", "two").replace("src/2.js", "src/1.js")
                text = text.replace("  Error: invalid value", "  Error: invalid value\n  at unrelated.js:1:1")
                excerpts = {}
                view = next(suggestions(tools, (("node", "--test"), "."), result(text), excerpts=excerpts))
                self.assertEqual([row["path"] for row in view["suggested_read_file"]], ["src/1.js"])
                self.assertEqual(view["failure_sources"], [{"positions_1based": [1, 2], "suggestion_1based": 1}])
                self.assertFalse(excerpts)

    def test_prioritize_new_failure_apply_check_cwd_and_enforce_path_policy(self):
        pkg = self.root / "pkg"
        (pkg / "src").mkdir(parents=True)
        for name in ("src/1.js", "src/2.js", "unrelated.js", "outside.js", ".private.js"):
            (pkg / name).write_bytes(b"throw Error()\n")
        (pkg / "unit test.mjs").write_bytes(b"\n\n\n\n")
        (self.root / ".sprigignore").write_bytes(b"pkg/src/1.js\n")
        cfg = Config(self.root, "fixture", check_source_paths=("pkg/src/",))
        command = (("node", "--test"), "pkg")
        with closing(Tools(cfg, self.fail)) as tools:
            for reporter in ("tap", "spec"):
                text = sample(reporter, "old", "new")
                obs = result(text, failure_delta={"first_new_positions_1based": [2]})
                excerpts = {}
                view = next(suggestions(tools, command, obs, excerpts=excerpts))
                self.assertEqual([r["path"] for r in view["suggested_read_file"]],
                                 ["pkg/src/2.js", "pkg/unit test.mjs"])
                self.assertEqual(view["failure_sources"][0], {"positions_1based": [2], "suggestion_1based": 1})
                self.assertEqual(list(excerpts), [1])
                for path in ("../pkg/outside.js", ".private.js", "file://host/outside.js", "src/1.js"):
                    unsafe = text.replace("src/2.js", path).replace("unit test.mjs", path)
                    self.assertEqual(list(suggestions(tools, command, result(unsafe))), [])

    def test_real_node_failure_repair_and_separate_acceptance(self):
        node = shutil.which("node")
        self.assertIsNotNone(node)
        source = self.root / "src" / "math lib.mjs"
        test = self.root / "unit test.mjs"
        test.write_text("""import {describe, it} from 'node:test';
import assert from 'node:assert/strict';
import {calc} from './src/math lib.mjs';
describe('example', () => {
  it('returns δ', () => assert.equal(calc(41), 42));
  it('loads the function', () => assert.equal(typeof calc, 'function'));
});
""", encoding="utf-8")
        for api, stream, reporter in product(("chat_completions", "messages", "responses"),
                                             (False, True), ("tap", "spec")):
            with self.subTest(api=api, stream=stream, reporter=reporter):
                source.write_bytes(b"export function calc(x) {\n  return missing + 1;\n}\n")
                approvals, captured = [], []

                def edit(payload):
                    obs, = [row for row in values(payload) if "source_excerpts" in row]
                    item, = obs["source_excerpts"]
                    self.assertEqual(item["path"], "src/math lib.mjs")
                    self.assertEqual(item["focus_line"], 2)
                    self.assertIn("2:   return missing + 1;", item["content"])
                    self.assertIn({"positions_1based": [1], "suggestion_1based": item["suggestion_1based"]},
                                  obs["failure_sources"])
                    return answer(api, stream, calls=[("repair", "edit_lines", {
                        "path": item["path"], "read_id": item["read_id"],
                        "edits": [{"start_line": 2, "end_line": 2, "lines": ["  return x + 1;"]}]})])

                check = (node, "--test", "--test-reporter=" + reporter, test.name)
                with backend(api, [edit], captured, stream=stream) as url:
                    cfg = Config(self.root, "fixture", proxy="direct", max_context_bytes=16384, max_steps=1,
                                 checks=(check,), check_before_task=True, check_source_paths=("src/",),
                                 base_url=url, wire_api=api, stream=stream)
                    with closing(Tools(cfg, lambda text: approvals.append(text.split()[0]) or True)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Repair calc")
                self.assertTrue(done)
                self.assertEqual(approvals, ["RUN", "WRITE", "RUN"])
                self.assertEqual(len(captured), 1)
                self.assertLessEqual(captured[0]["bytes"], cfg.max_context_bytes)
                self.assertEqual(history, validate_history(history))
                self.assertNotIn("source_excerpts", json.dumps(history))
                final, = [row for row in values(history) if "failure_delta" in row]
                self.assertEqual(final["returncode"], 0)
                self.assertIn("pass 2", final["output"])
                self.assertIn("skipped 0", final["output"])
                self.assertEqual(final["failure_delta"], {"format": "node_" + reporter, "compared_with": "baseline",
                                                          "new": 0, "repeated": 0, "no_longer_listed": 1})
