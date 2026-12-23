"""A source search must be useful on its own, with no implied write approval."""

from contextlib import closing
from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.search import window_reader
from sprig_agent.session import validate_history
from sprig_agent.syntax import IndexUnavailable
from sprig_agent.tools import MAX_FILE, Tools
from tests.test_glob_protocols import answer, values
from tests.test_named_reads import SOURCES
from tests.test_native_protocols import backend


class GrepSymbolTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cancel = threading.Event()
        self.cfg = Config(self.root, "fixture", api_key="fixture-private-marker", proxy="direct")
        self.reject = Mock(side_effect=AssertionError("unexpected approval"))
        self.tools = Tools(self.cfg, self.reject, self.cancel)
        self.addCleanup(self.tools.close)
        self.path = self.root / "code.py"

    def search(self, **args):
        return self.tools.execute("grep", {"pattern": "target", "output_mode": "symbols", **args})

    def test_explicit_symbol_search_uses_one_snapshot_in_all_indexed_languages(self):
        for path, name, text, first, last in SOURCES:
            with self.subTest(path=path):
                raw = text.encode()
                (self.root / path).write_bytes(raw)
                with patch.object(self.tools, "_read", wraps=self.tools._read) as read:
                    row, = self.search(pattern="selected", path=path)["files"]
                self.assertEqual(read.call_count, 1)
                lines = list(io.StringIO(text, newline=""))
                numbers = [i for i, line in enumerate(lines, 1) if "selected" in line]
                self.assertEqual(row["hits"], [{"lines": numbers, "symbol": name, "start_line": first,
                                                "end_line": last, "symbol_complete": True}])
                self.assertEqual(row["ranges"], [[first, last]])
                self.assertEqual(row["content"], "".join(f"{i}: {lines[i-1]}" for i in range(first, last + 1)))
                self.assertEqual(row["sha256"], hashlib.sha256(raw).hexdigest())
                self.assertEqual(self.tools.read_versions.resolve(row["read_id"], (path,)), row["sha256"])

    def test_grouped_hits_nested_and_repeated_names_keep_every_physical_line_once(self):
        self.path.write_bytes(("\ufeffclass 服务:\r\n    @target\r    def run(self):\n"
                               "        def nested():\r\n            return 'target'\r"
                               "        return target(nested())\n\n    def run(self): return target()").encode())
        row, = self.tools.search("target", output_mode="symbols", matches_per_file=8)["files"]
        self.assertEqual(row["matched_lines"], 4)
        self.assertEqual(row["ranges"], [[2, 6], [8, 8]])
        self.assertEqual([(hit["lines"], hit["symbol"], hit.get("symbol_line")) for hit in row["hits"]],
                         [([2, 6], "服务.run", 3), ([5], "服务.run.nested", None), ([8], "服务.run", 8)])
        self.assertTrue(all(hit["symbol_complete"] for hit in row["hits"]))
        self.assertEqual(row["content"].count("return 'target'"), 1)
        self.assertIn("2:     @target\r3:     def run(self):\n", row["content"])
        self.assertTrue(row["content"].endswith("8:     def run(self): return target()"))

    def test_retry_reuses_sparse_line_offsets_after_an_interrupted_window(self):
        check = Mock()
        source = "# 字🙂\r\n" * 4000 + "def f():\r    a = 'x\u2028y'\n    return a"
        read = window_reader(source, check)
        partial = read([[4001, 4003]])
        self.assertEqual(next(partial), (4001, "def f():\r"))
        self.assertGreater(check.call_count, 0)
        check.reset_mock()
        self.assertEqual(list(read([[4003, 4003]])), [(4003, "    return a")])
        self.assertEqual(list(read([[4001, 4002]])), [(4001, "def f():\r"), (4002, "    a = 'x\u2028y'\n")])
        check.assert_not_called()  # Retrying did not cross the 4,000-line prefix again.
        check.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            list(read([[3000, 3000]]))

    def test_fallback_uses_requested_context_without_guessing_a_binding(self):
        for name, source in (("a.js", "function a() {} function b() { return 'target'; }"),
                             ("b.py", "target = 2"), ("c.py", "def target("), ("d.txt", "target")):
            with self.subTest(name=name):
                (self.root / name).write_bytes(("\n" + source + "\n\n\n").encode())
                row, = self.search(path=name, context=1)["files"]
                self.assertEqual(row["ranges"], [[1, 3]])
                self.assertEqual(row["hits"], [{"lines": [2]}])
        self.path.write_bytes(b"def f():\n    return target\n")
        with patch.object(self.tools.index, "symbols", side_effect=IndexUnavailable("bound")):
            row, = self.search(path=self.path.name)["files"]
        self.assertEqual(row["hits"], [{"lines": [2]}])
        self.assertEqual(row["content"], "2:     return target\n")

    def test_long_method_retains_the_hit_and_does_not_starve_a_short_method(self):
        self.path.write_bytes(b"def big():\n" + b"    value = 1\n" * 11000 + b"    return target\n\n"
                              b"def tiny():\n    return target\n\n\ndef last(): return target\n")
        self.tools.config = replace(self.cfg, max_output=1100)
        with self.tools.limit_page("grep", 999):
            result = self.search(matches_per_file=2)
        row, = result["files"]
        self.assertLessEqual(self.tools._result_wire_size(result), 999)
        self.assertEqual([(hit["symbol"], hit["symbol_complete"]) for hit in row["hits"]],
                         [("big", False), ("tiny", True)])
        self.assertEqual(row["ranges"], [[11002, 11002], [11004, 11005]])
        self.assertTrue(row["range_complete"] and row["truncated"])
        self.assertNotIn("value = 1", row["content"])
        rest = self.search(path="code.py", output_mode="read", cursor=row["next_cursor"])
        self.assertEqual(rest["content"], "11008: def last(): return target\n")
        self.assertEqual(rest["read_id"], row["read_id"])
        self.path.write_bytes(self.path.read_bytes() + b"# changed\n")
        self.assertIn("changed", self.search(path="code.py", output_mode="read", cursor=row["next_cursor"])["error"])
        self.assertFalse(self.tools.execute("edit_lines", {"path": "code.py", "read_id": row["read_id"],
                         "edits": [{"start_line": 11005, "end_line": 11005, "lines": ["    return 3"]}]})["changed"])
        self.reject.assert_not_called()

    def test_share_unused_output_and_wire_space_without_extra_reads_parses_or_handles(self):
        for name in ("a.py", "b.py"):
            (self.root / name).write_bytes(b"def f(): return target\n")
        first = self.search()["files"][0]["path"]
        (self.root / first).write_bytes(b"def f():\n" + b"    # " + b"x" * 1450 + b"\n    return target\n")
        for output, wire in ((2900, None), (16000, 2950)):
            self.tools.config = replace(self.cfg, max_output=output)
            self.tools.read_versions.clear()
            with (self.tools.limit_page("grep", wire), patch.object(self.tools, "_read", wraps=self.tools._read) as read,
                  patch.object(self.tools.index, "symbols", wraps=self.tools.index.symbols) as parse):
                result = self.search()
            self.assertEqual((read.call_count, parse.call_count), (2, 2))
            self.assertEqual(result["files"][0]["path"], first)
            self.assertTrue(all(row["hits"][0]["symbol_complete"] for row in result["files"]))
            self.assertLessEqual(self.tools._search_result_size(result), output)
            if wire:
                self.assertLessEqual(self.tools._result_wire_size(result), wire)
            self.assertEqual(set(dict(self.tools.read_versions.snapshot())), {row["read_id"] for row in result["files"]})

    def test_a_shorter_complete_prefix_beats_more_lines_without_their_methods(self):
        self.path.write_bytes(b"def f():\n    return 'target'\n\ndef g():\n    # " + b"z" * 2500 + b"\n    return 'target'\n")
        self.tools.config = replace(self.cfg, max_output=1100)
        row, = self.search(matches_per_file=2)["files"]
        self.assertEqual(row["matched_lines"], 1)
        self.assertTrue(row["hits"][0]["symbol_complete"])
        self.assertEqual(row["ranges"], [[1, 2]])
        page = self.search(path="code.py", output_mode="read", cursor=row["next_cursor"])
        self.assertEqual(page["ranges"], [[6, 6]])
        source = self.search(path="code.py", cursor=row["next_cursor"])["files"][0]
        self.assertEqual(source["hits"][0]["symbol"], "g")
        self.assertFalse(source["hits"][0]["symbol_complete"])
        self.assertEqual(source["ranges"], [[6, 6]])
        self.assertEqual(source["read_id"], row["read_id"])
        self.assertEqual(len(self.tools.read_versions.snapshot()), 1)

    def test_cross_file_search_continues_inside_one_exact_file_without_widening(self):
        self.path.write_bytes(b"def first(): return target\n\ndef second():\n    return target\n")
        (self.root / "copy.py").write_bytes(self.path.read_bytes())
        first = next(row for row in self.search(glob="*.py")["files"] if row["path"] == "code.py")
        more = {"path": "code.py", "cursor": first["next_cursor"]}
        second, = self.search(**more)["files"]
        self.assertEqual(second["content"], "3: def second():\n4:     return target\n")
        self.assertEqual(second["hits"][0]["symbol"], "second")
        self.assertEqual(second["read_id"], first["read_id"])
        self.assertFalse(second["truncated"])
        for change in ({"path": "."}, {"path": "copy.py"}, {"glob": "*.py"}, {"pattern": "first"},
                       {"ignore_case": True}, {"literal": True}, {"context": 1}, {"cursor": None},
                       {"cursor": more["cursor"].rpartition(":")[0] + ":1"}):
            with self.subTest(change=change):
                self.assertIn("error", self.search(**{**more, **change}))
        self.path.write_bytes(b"no matches remain\n")
        self.assertIn("changed", self.search(**more)["error"])

    def test_index_and_source_limits_leave_locations_instead_of_unseen_versions(self):
        for i in range(6):
            (self.root / f"{i}.py").write_bytes(b"def f():\n    return 'target'\n")
        with patch.object(self.tools.index, "symbols", wraps=self.tools.index.symbols) as parse:
            result = self.search()
        self.assertEqual(parse.call_count, 4)
        self.assertEqual(len(result["files"]), 6)
        self.assertEqual(sum(row["hits"][0].get("symbol_complete", False) for row in result["files"]), 4)
        self.tools.read_versions.clear()
        self.path.write_bytes(b"def f():\n    return 'target'\n#" + b"x" * MAX_FILE)
        with patch.object(self.tools.index, "symbols") as parse:
            row, = self.search(path=self.path.name)["files"]
            parse.assert_not_called()
        self.assertEqual(row["content"], "2:     return 'target'\n")
        self.assertEqual(row["edit_limit_bytes"], MAX_FILE)
        self.assertNotIn("read_id", row)
        self.tools.config = replace(self.cfg, max_output=500)
        self.path.write_bytes(b"def f(): return 'target" + b"x" * 1200 + b"'\n")
        self.assertEqual(self.search(path=self.path.name)["files"],
                         [{"line": 1, "path": self.path.name, "window_omitted": True}])
        self.assertFalse(self.tools.read_versions.snapshot())

    def test_file_policy_and_cancellation_apply_before_and_after_indexing(self):
        self.path.write_bytes(b"def f():\n    return target\n")
        (self.root / "private.py").write_bytes(b"def f(): return target\n# fixture-private-marker\n")
        (self.root / ".env").write_bytes(b"target\n")
        (self.root / "invalid.py").write_bytes(b"def f(): return target\n#\xff\n")
        ignore = self.root / ".sprigignore"
        original = self.tools.index.symbols

        def exclude(*args, **kwargs):
            ignore.write_bytes(b"code.py\n")
            return original(*args, **kwargs)

        with patch.object(self.tools.index, "symbols", side_effect=exclude) as parse:
            result = self.search()
        self.assertEqual(parse.call_count, 1)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["files"], [])
        self.assertFalse(self.tools.read_versions.snapshot())
        ignore.unlink()
        with patch.object(self.tools.index, "symbols", side_effect=lambda *a, **kw: self.cancel.set()):
            with self.assertRaises(KeyboardInterrupt):
                self.search(path=self.path.name)
        self.assertFalse(self.tools.read_versions.snapshot())

    def test_disabled_tools_limit_advertised_modes_and_block_direct_requests_before_scanning(self):
        self.path.write_bytes(b"def f(): return target\n")
        for disabled in ("project_map", "read_file"):
            cfg = replace(self.cfg, disabled_tools=(disabled,))
            with closing(Tools(cfg, self.reject)) as tools, patch.object(tools, "_read") as read:
                schemas = Agent(cfg, Mock(), tools, lambda _: None).schemas
                grep = next(row["function"] for row in schemas if row["function"]["name"] == "grep")
                self.assertNotIn("symbols", grep["parameters"]["properties"]["output_mode"]["enum"])
                for name, key in (("grep", "pattern"), ("search", "query")):
                    result = tools.execute(name, {key: "target", "output_mode": "symbols"})
                    self.assertIn("disabled", result["error"])
                read.assert_not_called()
        with closing(Tools(replace(self.cfg, read_only=True), self.reject)) as tools:
            row, = tools.grep("target", output_mode="symbols")["files"]
            self.assertTrue(row["hits"][0]["symbol_complete"])
            result = tools.execute("edit_lines", {"path": row["path"], "read_id": row["read_id"],
                "edits": [{"start_line": 1, "end_line": 1, "lines": ["def f(): return 3"]}]})
            self.assertIs(result["approved"], False)
            self.assertEqual(self.path.read_bytes(), b"def f(): return target\n")

    def test_two_requests_cover_search_edit_and_independent_check_without_a_second_read(self):
        folder = self.root / "lib"
        folder.mkdir()
        (folder / "AGENTS.md").write_bytes(b"LIB_RULE\n" + b"r" * 1500)
        module = folder / "total.py"
        original = b"def total(value):\r\n    answer = value - 1\r\n    return answer  # target\r\n"
        check = (sys.executable, "-I", "-B", "-c", "import runpy; assert runpy.run_path('lib/total.py')['total'](2) == 3")
        for api in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                module.write_bytes(original)
                approvals, captured = [], []

                def edit(body):
                    result = next(item for item in values(body) if item.get("output_mode") == "symbols" and "files" in item)
                    row, = result["files"]
                    self.assertTrue(row["hits"][0]["symbol_complete"])
                    self.assertEqual(row["hits"][0]["lines"], [3])
                    self.assertIn("2:     answer = value - 1\r\n", row["content"])
                    self.assertIn("LIB_RULE", json.dumps(body))
                    self.assertFalse(approvals)
                    return answer(api, stream, calls=[("edit", "edit_lines", {
                        "path": row["path"], "read_id": row["read_id"],
                        "edits": [{"start_line": 2, "end_line": 2, "lines": ["    answer = value + 1"]}]})])

                find = answer(api, stream, calls=[("find", "grep", {"pattern": "target", "output_mode": "symbols"})])
                with self.subTest(api=api, stream=stream), backend(api, [find, edit], captured, stream=stream) as url:
                    cfg = replace(self.cfg, base_url=url, wire_api=api, stream=stream, max_steps=2,
                                  max_context_bytes=16384, checks=(check,))
                    with closing(Tools(cfg, lambda text: approvals.append(text.split()[0]) or True)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Fix the calculation")
                    self.assertTrue(done)
                    validate_history(history)
                    self.assertEqual(len(captured), 2)
                    self.assertTrue(all(item["bytes"] <= cfg.max_context_bytes for item in captured))
                    self.assertEqual(approvals, ["WRITE", "RUN"])
                    self.assertTrue(any(row.get("sprig_check") == "acceptance" for row in history))
                    self.assertEqual(module.read_bytes(), original.replace(b"- 1", b"+ 1"))
