"""Dense literal and regex matches share context without losing a single source line."""

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sprig_agent.config import Config
from sprig_agent.tools import Tools


class SharedSearchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = Config(self.root, "offline", deduplicate_reads=True)

    def tools(self, **changes):
        tools = Tools(replace(self.config, **changes), lambda _: self.fail("unexpected approval"))
        self.addCleanup(tools.close)
        return tools

    def assert_coverage(self, result, sources, context):
        expected, actual = {}, {}
        for hit in result["matches"]:
            path, line = hit["path"], hit["line"]
            lines = sources[path]
            self.assertEqual(hit["text"], lines[line - 1])
            for index in range(max(1, line - context), min(len(lines), line + context) + 1):
                expected[path, index] = lines[index - 1]
            visible = [*hit["before"], hit["text"], *hit["after"]]
            for index, text in enumerate(visible, line - len(hit["before"])):
                self.assertNotIn((path, index), actual)
                actual[path, index] = text
        self.assertEqual(actual, expected)

    def test_complete_matches_and_verified_version_fit_one_page(self):
        lines = [f"def test_sample_{number}(): return {number}" for number in range(100)]
        data = ("\n".join(lines) + "\n").encode()
        (self.root / "dense.py").write_bytes(data)
        args = {"pattern": "sample_", "context": 2, "path": "dense.py"}
        plain = self.tools(deduplicate_reads=False).execute("grep", args)
        self.assertTrue(plain["truncated"])
        self.assertNotIn("shared_context", plain)
        self.assertEqual(plain["matches"][0]["after"], lines[1:3])
        tools = self.tools()
        result = tools.execute("grep", args)
        self.assertFalse(result["truncated"])
        self.assertEqual(result["shared_context"], 2)
        self.assertEqual([m["line"] for m in result["matches"]], list(range(1, 101)))
        self.assert_coverage(result, {"dense.py": lines}, 2)
        self.assertEqual(result["bytes_read"], len(data))
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), self.config.max_output)
        read, = result["match_reads"]
        self.assertEqual(read["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(tools.read_file("dense.py", limit=1)["read_id"], read["read_id"])

    def test_exact_line_union_across_gaps_eof_multiple_files_and_caps(self):
        lines = ["", "needle", "needle", "", "a\u2028b", "needle", "中文", "needle",
                 "", "dupe", "dupe", "dupe", "more", "needle"]
        sources = {"a.txt": lines, "b.txt": list(reversed(lines))}
        for path, content in sources.items():
            (self.root / path).write_bytes(("\r\n".join(content) + "\r\n").encode())
        tools = self.tools(read_only=True)
        for context in (1, 2, 3, 4, 50):
            for cap in (2, 5):
                with self.subTest(context=context, cap=cap):
                    result = tools.search("needle", context=context, matches_per_file=cap)
                    self.assert_coverage(result, sources, context)
                    self.assertEqual(len(result["matches"]), cap * 2)
                    self.assertEqual(result["limited_files"], 2 if cap == 2 else 0)
                    self.assertNotIn("match_reads", result)

    def test_remeasuring_a_page_restores_the_last_retained_trailing_lines(self):
        lines = [f'*"hit {n}" 😺' for n in range(60)]
        (self.root / "file.txt").write_text("\n".join(lines), encoding="utf-8")
        tools = self.tools()
        for budget in (490, 917, 2300):
            with self.subTest(budget=budget), patch.object(
                    tools, "_wire_budget_for", side_effect=[16000, budget]):
                result = tools.search("hit", context=3)
                self.assertTrue(result["truncated"])
                self.assertGreaterEqual(len(result["matches"]), 1)
                self.assertEqual(result["matches"][-1]["after"],
                                 lines[len(result["matches"]):len(result["matches"]) + 3])
                self.assert_coverage(result, {"file.txt": lines}, 3)
                self.assertLessEqual(tools._result_wire_size(result), budget)
                self.assertLessEqual(tools._search_result_size(result), self.config.max_output)

    def test_private_files_redaction_and_nested_output_caps_still_apply(self):
        lines = [f'α{number} "\\" needle\t🔎' for number in range(100)]
        raw = "\n".join(lines).encode()
        (self.root / "visible.txt").write_bytes(raw)
        (self.root / "blocked.txt").write_bytes(raw + b"\nsk-" + b"k" * 32)
        (self.root / ".env").write_bytes(raw)
        for output, wire in ((256, 300), (1024, 690), (1200, 9000), (16000, 4000)):
            tools = self.tools(api_key="needle", max_output=output)
            with self.subTest(output=output, wire=wire), tools.limit_page("search", wire):
                result = tools.execute("search", {"query": "needle", "context": 2})
                self.assertTrue(result["truncated"])
                self.assertNotIn("needle", json.dumps(result))
                self.assertNotIn("blocked", json.dumps(result))
                self.assertNotIn(".env", json.dumps(result))
                self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), output)
                self.assertLessEqual(tools._result_wire_size(result), wire)
                if output >= 1024:
                    self.assertGreater(len(result["matches"]), 1)
                    self.assertTrue(all(row["path"] == "visible.txt" for row in result["matches"]))

    def test_isolated_raw_modes_and_zero_context_are_not_changed(self):
        (self.root / "file.txt").write_bytes(b"hit a\nhit b\nhit c\n")
        shared = self.tools(read_only=True)
        for args in ({}, {"output_mode": "count"}, {"output_mode": "files"},
                     {"output_mode": "read", "context": 1}, {"output_mode": "windows", "context": 1}):
            result = shared.search("hit", path="file.txt", **args)
            with patch.object(shared, "config", replace(shared.config, deduplicate_reads=False)):
                self.assertEqual(result, shared.search("hit", path="file.txt", **args))
