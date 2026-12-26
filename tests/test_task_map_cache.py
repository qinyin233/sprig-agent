"""Repeated maps keep declaration and call summaries in one bounded entry."""
import ast
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from sprig_agent.config import Config
from sprig_agent.index import SymbolIndex
from sprig_agent.syntax import IndexUnavailable
from sprig_agent.task_map import TaskMap
from sprig_agent.tools import Tools
from tests.test_call_sites import SOURCES


def check():
    pass


class RankingCacheTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cancelled = threading.Event()
        config = Config(self.root, "fixture", read_only=True, max_output=512)
        self.tools = Tools(config, lambda _: self.fail("unexpected approval"), self.cancelled)
        self.addCleanup(self.tools.close)
        self.index = self.tools.index

    def modules(self, count):
        for n in range(count):
            (self.root / f"mod{n}.py").write_text(
                f"def parse_{n}(): return dependency_{n}('private literal')\n", encoding="utf-8")

    def overview(self, task="compare parse_0 and parse_1", *, related=False):
        with self.tools.map_task(task, related_only=related):
            result = self.tools.project_map()
        self.assertIn("ranked_by", result)
        self.assertNotIn("private literal", repr(result) + repr(self.index.entries))
        return result

    def test_all_nine_languages_keep_distinct_call_names_without_sharing_mutations(self):
        for language, (_, source, _, _) in SOURCES.items():
            with self.subTest(language=language):
                index = SymbolIndex()
                symbols = index.symbols(source, language)
                names = index.call_names(source, language, check)
                self.assertIn("target", names)
                self.assertEqual(len(index.entries), 1)
                names.clear()
                with patch.object(index.syntax, "parse", side_effect=AssertionError("native reparse")), \
                        patch("sprig_agent.index.ast.parse", side_effect=AssertionError("Python reparse")):
                    self.assertIn("target", index.call_names(source, language, check))
                    self.assertEqual(index.symbols(source, language), symbols)
                # A compact summary cannot stand in for source locations or exact declaration spans.
                self.assertIn("target", {item["name"] for item in index.call_sites(source, language)["calls"]})
                self.assertIn("start_line", index.symbols(source, language, spans=True)[0])
                self.assertEqual(len(index.entries), 3)
                self.assertEqual(index.bytes, sum(item[1] for item in index.entries.values()))

    def test_repeated_full_capacity_map_reads_every_file_but_parses_none(self):
        self.modules(8)
        with patch("sprig_agent.index.MAX_CACHE_ENTRIES", 8):
            first = self.overview()
            with patch.object(self.tools, "_read", wraps=self.tools._read) as reads, \
                    patch("sprig_agent.index.ast.parse", wraps=ast.parse) as parse:
                self.assertEqual(self.overview(), first)
                self.assertEqual(reads.call_count, 8)
                self.assertEqual(parse.call_count, 0)
                self.assertEqual(len(self.index.entries), 8)
                self.assertIn("parse_7", json.dumps(self.overview("inspect parse_7", related=True)))
                self.assertEqual(parse.call_count, 0)
                self.assertEqual(reads.call_count, 16)

    def test_cold_python_modules_share_the_parse_after_ranking_is_needed(self):
        self.modules(12)
        task = " ".join(f"parse_{n}" for n in range(12))
        with patch("sprig_agent.index.ast.parse", wraps=ast.parse) as parse:
            result = self.overview(task, related=True)
            self.assertLessEqual(parse.call_count, 13)
            self.assertGreaterEqual(parse.call_count, 12)
        self.index.clear()
        with patch.object(TaskMap, "defer_python", return_value=False):
            self.assertEqual(self.overview(task, related=True), result)

    def test_invalid_and_oversized_sources_keep_sorted_call_cutoffs(self):
        mapping = TaskMap("lookup target", check, related_only=True)
        mapping.add({"path": "z.py", "symbols": [{"name": "target", "line": 1}]},
                    "python", b"def target(): return other()\n")
        for path, raw in (("e.py", b"second()\n"), ("d.py", b"first()\n"),
                          ("c.py", b"# large\n" * 30), ("b.py", b"def bad(")):
            self.assertTrue(mapping.defer_python(path, raw))
        with patch("sprig_agent.task_map.MAX_CALL_BYTES", 30), \
                patch("sprig_agent.task_map.MAX_CALL_FILES", 2), \
                patch.object(self.index, "call_names", wraps=self.index.call_names) as calls:
            self.assertTrue(mapping.prepare(self.index))
            mapping.result(self.index, 2048, lambda row: len(json.dumps(row)), None, None)
            self.assertEqual([c.args[0] for c in calls.call_args_list], ["first()\n"])
            self.assertFalse(mapping.pending)
            self.assertFalse(mapping.sources)

    def test_delayed_symbol_failure_preserves_complete_declarations_and_retry(self):
        self.modules(9)
        with patch.object(self.index, "ranked_python", side_effect=IndexUnavailable("limit")):
            partial = self.overview()
            self.assertTrue(partial["truncated"])
            self.assertIsNone(self.index._scan)
        self.index.clear()
        self.assertIn("parse_8", json.dumps(self.overview("inspect parse_8", related=True)))
        # The declaration walker sees two statements, the call walker also visits expressions.
        with patch("sprig_agent.index.MAX_NODES", 2):
            self.index.clear()
            symbols, calls = self.index.ranked_python("def target(): return real_call()\n", check)
            self.assertEqual(symbols[0]["name"], "target")
            self.assertFalse(calls)
        self.assertIn("real_call", self.index.call_names("def target(): return real_call()\n", "python", check))

    def test_cancellation_during_deferred_parsing_unwinds_without_returning_partial_map(self):
        self.modules(9)
        with patch.object(self.index, "ranked_python", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.overview()
        self.assertIsNone(self.index._scan)
        self.assertIsNone(self.tools._map_task)
        self.assertIn("parse_1", json.dumps(self.overview("inspect parse_1", related=True)))

    def test_larger_sweep_keeps_residents_and_does_not_retain_source(self):
        self.modules(10)
        with patch("sprig_agent.index.MAX_CACHE_ENTRIES", 8):
            first = self.overview()
            keys = set(self.index.entries)
            with patch("sprig_agent.index.ast.parse", wraps=ast.parse) as parse:
                for _ in range(2):
                    parse.reset_mock()
                    self.assertEqual(self.overview(), first)
                    self.assertEqual(set(self.index.entries), keys)
                    self.assertLessEqual(parse.call_count, 4)
                    self.assertEqual(self.index.bytes, sum(item[1] for item in self.index.entries.values()))

    def test_same_metadata_new_content_and_new_privacy_rules_apply_on_cache_hit(self):
        self.modules(9)
        old = self.overview("inspect parse_0", related=True)
        self.assertIn("parse_0", json.dumps(old))
        path = self.root / "mod0.py"
        prev = path.stat()
        path.write_bytes(path.read_bytes().replace(b"parse_0", b"parse_x"))
        os.utime(path, ns=(prev.st_atime_ns, prev.st_mtime_ns))
        updated = self.overview("inspect parse_0 and parse_x", related=True)
        self.assertIn("parse_x", json.dumps(updated))
        self.assertNotIn("parse_0", json.dumps(updated))
        renamed = self.root / "renamed.py"
        path.rename(renamed)
        with patch("sprig_agent.index.ast.parse", side_effect=AssertionError("cached data should be reusable")):
            moved = self.overview("inspect parse_x", related=True)
            self.assertEqual([row["path"] for row in moved["files"]], ["renamed.py"])
        renamed.write_bytes(renamed.read_bytes().replace(b"parse_x", b"parse_y"))
        self.assertIn("parse_y", json.dumps(self.overview("inspect parse_y", related=True)))
        (self.root / ".sprigignore").write_text("renamed.py\n", encoding="utf-8")
        self.assertNotIn("parse_y", json.dumps(self.overview("inspect parse_y", related=True)))
        self.assertNotIn("dependency_0", repr(self.index.entries))

    def test_name_budget_refuses_to_displace_symbols_and_pruning_releases_both(self):
        text = "def other(): return unique_long_identifier('private literal')\n"
        baseline = self.index.symbols(text, "python")
        initial = self.index.bytes
        with patch("sprig_agent.index.MAX_CACHE_BYTES", initial + 1):
            self.assertIn("unique_long_identifier", self.index.call_names(text, "python", check))
            self.assertEqual(self.index.bytes, initial)
            self.assertEqual(self.index.symbols(text, "python"), baseline)
            self.assertNotIn("unique_long_identifier", repr(self.index.entries))
        self.index.call_names(text, "python", check)
        self.assertGreater(self.index.bytes, initial)
        self.assertNotIn("private literal", repr(self.index.entries))
        with self.index.scan():
            pass
        self.assertEqual(self.index.bytes, 0)
        self.assertFalse(self.index.entries)

    def test_interrupted_or_unavailable_names_leave_declarations_usable(self):
        source = "def work(): return later()\n"
        expected = self.index.symbols(source, "python")
        entries, size = list(self.index.entries.items()), self.index.bytes
        with patch("sprig_agent.index.MAX_NODES", 0), self.assertRaises(IndexUnavailable):
            self.index.call_names(source, "python", check)
        def cancel():
            raise KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.index.call_names(source, "python", cancel)
        self.assertEqual((list(self.index.entries.items()), self.index.bytes), (entries, size))
        self.assertEqual(self.index.symbols(source, "python"), expected)
        self.assertEqual(set(self.index.call_names(source, "python", check)), {"later"})
        with self.assertRaises(KeyboardInterrupt):
            self.index.call_names(source, "python", cancel)
