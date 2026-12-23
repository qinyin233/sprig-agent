"""Locate an indexed declaration from visible search hits without another file read."""

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import warnings

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.search import RegexBudgetExceeded, RegexMatcher
from sprig_agent.session import validate_history
from sprig_agent.syntax import IndexUnavailable
from sprig_agent.tools import MAX_FILE, Tools
from tests.test_glob_protocols import answer, values
from tests.test_named_reads import SOURCES
from tests.test_native_protocols import backend


class MatchSymbolTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cancel = threading.Event()
        self.cfg = Config(self.root, "fixture", proxy="direct")
        self.approve = Mock(return_value=False)
        self.tools = Tools(self.cfg, self.approve, self.cancel)
        self.addCleanup(self.tools.close)
        self.path = self.root / "app.py"
        self.path.write_bytes(("\ufeffclass 服务:\r\n    @staticmethod\r    def 处理():\n"
                               "        hidden = 1\r\n        return 'target'\n").encode())

    def test_same_snapshot_exact_names_and_ranges_for_all_indexed_languages(self):
        for path, name, source, start, end in SOURCES:
            with self.subTest(path=path):
                (self.root / path).write_bytes(source.encode())
                with patch.object(self.tools, "_read", wraps=self.tools._read) as read:
                    result = self.tools.grep("selected", path)
                self.assertEqual(read.call_count, 1)
                row, = result["match_symbols"]
                self.assertEqual(row, {"path": path, "symbol": name, "start_line": start, "end_line": end})
                selected = self.tools.read_file(row["path"], symbol=row["symbol"])
                self.assertTrue(selected["symbol_complete"])
                self.assertEqual(selected["read_id"], result["match_reads"][0]["read_id"])
                self.assertIn("selected", selected["content"])
        self.approve.assert_not_called()

    def test_read_only_decorators_multiple_hits_and_no_extra_source(self):
        with closing(Tools(replace(self.cfg, read_only=True), self.approve)) as tools:
            result = tools.grep("staticmethod|target")
            self.assertEqual([hit["line"] for hit in result["matches"]], [2, 5])
            self.assertEqual(result["match_symbols"], [{"path": "app.py", "symbol": "服务.处理",
                                                        "start_line": 2, "end_line": 5}])
            self.assertEqual(result["match_symbols"], tools.search("target")["match_symbols"])
            self.assertNotIn("hidden", json.dumps(result))
            self.assertNotIn("match_reads", result)
            self.assertFalse(tools.read_versions.snapshot())
            self.approve.assert_not_called()

    def test_shared_lines_missing_and_unparseable_declarations_preserve_ordinary_hits(self):
        cases = {"flat.js": b"function a() {} function b() { return 'target'; }",
                 "module.py": b"target = 2\ndef other(): pass\n", "broken.py": b"def target(\n"}
        for path, source in cases.items():
            with self.subTest(path=path):
                (self.root / path).write_bytes(source)
                result = self.tools.grep("target", path)
                self.assertEqual(len(result["matches"]), 1)
                self.assertNotIn("match_symbols", result)
                self.assertFalse(result["truncated"])
        with patch.object(self.tools.index, "symbols", side_effect=IndexUnavailable("bound")):
            result = self.tools.grep("target", "app.py")
        self.assertNotIn("match_symbols", result)
        self.assertIn("match_reads", result)

    def test_repeated_names_require_the_exact_declaration_line_even_after_a_hit(self):
        self.path.write_bytes(b"class A:\n def same(self): return 'target'\n def same(self): pass\n")
        hit, = self.tools.grep("target")["match_symbols"]
        self.assertEqual(hit, {"path": "app.py", "symbol": "A.same", "symbol_line": 2,
                               "start_line": 2, "end_line": 2})
        ambiguous = self.tools.read_file("app.py", symbol=hit["symbol"])
        self.assertEqual(ambiguous["symbol_match_count"], 2)
        self.assertNotIn("read_id", ambiguous)
        correct = self.tools.read_file("app.py", symbol=hit["symbol"], symbol_line=hit["symbol_line"])
        self.assertEqual(correct["content"], "2:  def same(self): return 'target'\n")

    def test_priority_goes_to_visible_hits_and_edit_versions_under_both_limits(self):
        self.path.write_bytes(b"def first(): return 'target'\ndef second(): return 'target'\n")
        result = self.tools.grep("target", limit=1)
        self.assertEqual([item["symbol"] for item in result["match_symbols"]], ["first"])
        self.assertTrue(result["truncated"])
        full = self.tools.grep("target")
        self.assertEqual(len(full.pop("match_symbols")), 2)
        with self.tools.limit_page("grep", self.tools._result_wire_size(full)):
            self.assertEqual(self.tools.grep("target"), full)
        self.tools.config = replace(self.cfg, max_output=self.tools._search_result_size(full))
        self.assertEqual(self.tools.grep("target"), full)

    def test_late_exclusion_and_cancellation_during_parsing(self):
        parse = self.tools.index.symbols
        ignore = self.root / ".sprigignore"

        def exclude(*args, **kwargs):
            ignore.write_bytes(b"app.py\n")
            return parse(*args, **kwargs)

        with patch.object(self.tools.index, "symbols", side_effect=exclude):
            result = self.tools.grep("target", "app.py")
        self.assertEqual(result["matches"], [])
        self.assertNotIn("match_reads", result)
        self.assertNotIn("match_symbols", result)
        ignore.unlink()
        with patch.object(self.tools.index, "symbols", side_effect=lambda *a, **kw: self.cancel.set()):
            with self.assertRaises(KeyboardInterrupt):
                self.tools.grep("target")
        self.assertFalse(self.tools.read_versions.snapshot())

    def test_exclusion_during_read_prevents_indexing_in_read_only_mode(self):
        with closing(Tools(replace(self.cfg, read_only=True), self.approve)) as tools:
            read = tools._read

            def exclude(*args):
                body = read(*args)
                (self.root / ".sprigignore").write_bytes(b"app.py\n")
                return body

            with patch.object(tools, "_read", side_effect=exclude):
                result = tools.grep("target", "app.py")
            self.assertEqual(result["matches"], [])
            self.assertFalse(tools.index.entries)

    def test_python_normalization_cannot_publish_a_protected_name(self):
        self.tools.config = replace(self.cfg, api_key="private_marker")
        self.path.write_bytes("def ｐrivate_marker(): return 'target'\n".encode())
        result = self.tools.grep("target")
        self.assertEqual(len(result["matches"]), 1)
        self.assertNotIn("match_symbols", result)

    def test_only_eligible_content_is_indexed(self):
        for name in ("read_file", "project_map"):
            with closing(Tools(replace(self.cfg, disabled_tools=(name,)), self.approve)) as tools:
                self.assertNotIn("match_symbols", tools.grep("target"))
                self.assertFalse(tools.index.entries)
        with patch.object(self.tools.index, "symbols") as parse:
            for mode in ("files", "count", "read", "windows"):
                self.assertNotIn("match_symbols", self.tools.grep("target", "app.py", output_mode=mode))
            self.assertNotIn("match_symbols", self.tools.grep("absent"))
            self.path.write_bytes(b"def target(): pass\n#" + b"x" * MAX_FILE)
            self.assertNotIn("match_symbols", self.tools.grep("target", "app.py"))
            self.tools.config = replace(self.cfg, api_key="private_marker")
            self.path.write_bytes(b"def private_marker(): return 'target'\n")
            self.assertNotIn("match_symbols", self.tools.grep("target"))
            parse.assert_not_called()

    def test_indexing_and_hint_caps_are_independent_of_the_number_of_matches(self):
        source = b"".join(f"def row{i}(): return 'target'\n".encode() for i in range(12))
        for i in range(6):
            (self.root / f"item{i}.py").write_bytes(source)
        with patch.object(self.tools.index, "symbols", wraps=self.tools.index.symbols) as parse:
            result = self.tools.grep("target", glob="item*.py")
        self.assertEqual(parse.call_count, 4)
        self.assertEqual(len(result["match_symbols"]), 8)
        self.assertLessEqual(self.tools._search_result_size(result["match_symbols"]), 1024)
        self.assertEqual(len(result["matches"]), 72)
        self.assertFalse(result["truncated"])
        for i in range(2):
            (self.root / f"large{i}.py").write_bytes(source + b"#" + b"a" * (MAX_FILE // 2))
        result = self.tools.grep("target", glob="large*.py", matches_per_file=1)
        self.assertEqual(len(result["match_symbols"]), 1)
        self.assertEqual(len(result["match_reads"]), 2)

    def test_timeout_skips_parsing_and_indexing_does_not_print_unmatched_source(self):
        self.path.write_bytes(b"def load():\n    return 'target'\n\nvalue = '\\q'\n")
        with (patch.object(RegexMatcher, "__call__", side_effect=[False, True, RegexBudgetExceeded]),
              patch.object(self.tools.index, "symbols") as parse):
            result = self.tools.grep("target")
            self.assertTrue(result["timed_out"])
            self.assertNotIn("match_symbols", result)
            parse.assert_not_called()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.assertEqual(self.tools.search("target")["match_symbols"][0]["symbol"], "load")
        self.assertEqual(caught, [])

    def test_native_protocols_can_follow_the_name_but_still_require_fresh_edit_approval(self):
        original = self.path.read_bytes()
        for api in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                captured = []
                self.approve.reset_mock()

                def read(body):
                    hit = next(row for row in values(body) if row.get("match_symbols"))
                    row, = hit["match_symbols"]
                    return answer(api, stream, calls=[("read", "read_file", {
                        "path": row["path"], "symbol": row["symbol"]})])

                def edit(body):
                    row = next(row for row in values(body) if row.get("symbol_complete"))
                    return answer(api, stream, calls=[("edit", "edit_lines", {
                        "path": row["path"], "read_id": row["read_id"],
                        "edits": [{"start_line": 5, "end_line": 5, "new": "        return 'fixed'\n"}]})])

                replies = [answer(api, stream, calls=[("find", "grep", {"pattern": "target"})]), read, edit,
                           answer(api, stream, text="Edit declined")]
                with self.subTest(api=api, stream=stream), backend(api, replies, captured, stream=stream) as url:
                    cfg = replace(self.cfg, base_url=url, wire_api=api, stream=stream, max_steps=4, max_context_bytes=16384)
                    with closing(Tools(cfg, self.approve)) as tools:
                        history, _ = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Replace the target")
                    validate_history(history)
                    search, source, change = [json.loads(item["content"]) for item in history if item["role"] == "tool"]
                    self.assertNotIn("hidden", json.dumps(search))
                    self.assertIn("hidden = 1", source["content"])
                    self.assertEqual(search["match_reads"][0]["read_id"], source["read_id"])
                    self.assertIs(change.get("approved"), False, change)
                    self.assertEqual(self.path.read_bytes(), original)
                    self.approve.assert_called_once()
                    self.assertTrue(all(item["bytes"] <= cfg.max_context_bytes for item in captured))
