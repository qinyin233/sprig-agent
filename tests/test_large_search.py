"""Bounded single-file search, long-line navigation and read-only limits."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.search import RegexBudgetExceeded, RegexMatcher
from sprig_agent.tools import MAX_FILE, MAX_READ, Tools, ToolError
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


class LargeSearchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "data.txt"
        self.config = Config(self.root, "fixture", read_only=True, max_output=512)
        self.tools = Tools(self.config, self.fail)
        self.addCleanup(self.tools.close)

    def test_directory_reports_omissions_and_explicit_file_supports_all_modes(self):
        raw = b"x" * MAX_FILE + b"\r\nneedle A\rskip\nneedle B"
        self.source.write_bytes(raw)
        directory = self.tools.grep("needle")
        self.assertEqual(directory["matches"], [])
        self.assertEqual(directory["over_file_limit"], directory["skipped_files"])
        self.assertEqual(directory["over_file_limit"], 1)
        self.assertEqual(directory["file_limit_bytes"], MAX_FILE)
        self.assertEqual(directory["explicit_file_limit_bytes"], MAX_READ)
        self.assertEqual(directory["bytes_read"], MAX_FILE + 1)
        args = dict(path=self.source.name, pattern="needle")
        result = self.tools.grep(**args)
        self.assertEqual([row["line"] for row in result["matches"]], [2, 4])
        self.assertEqual(result["bytes_read"], len(raw))
        self.assertFalse(result["truncated"])
        self.assertEqual(self.tools.search("needle", self.source.name, output_mode="files")["files"],
                         [{"path": self.source.name}])
        self.assertEqual(self.tools.grep(**args, output_mode="count")["files"][0]["count"], 2)
        first, = self.tools.grep(**args, output_mode="windows")["files"]
        second = self.tools.grep(**args, output_mode="read", cursor=first["next_cursor"])
        self.assertEqual(first["content"], "2: needle A\r")
        self.assertEqual(second["content"], "4: needle B")
        for page in (first, second):
            self.assertNotIn("read_id", page)
            self.assertEqual(page["edit_limit_bytes"], MAX_FILE)
        with self.assertRaisesRegex(ToolError, "changed"):
            self.tools.grep(**args, output_mode="read", cursor=first["next_cursor"], ignore_case=True)
        self.source.write_bytes(raw + b"!")
        with self.assertRaisesRegex(ToolError, "changed"):
            self.tools.grep(**args, output_mode="read", cursor=first["next_cursor"])

    def test_full_line_and_range_reads_stop_issuing_ids_above_edit_limit(self):
        with closing(Tools(replace(self.config, max_output=MAX_FILE + 100), self.fail)) as tools:
            for extra in (1, 0):
                self.source.write_bytes(b"a\n" + b"b" * (MAX_FILE - 2 + extra))
                for options in ({}, {"limit": 1}, {"ranges": [[1, 1]]}):
                    with self.subTest(extra=extra, options=options):
                        result = tools.read_file(self.source.name, **options)
                        self.assertEqual("read_id" in result, not extra)
                        self.assertEqual("edit_limit_bytes" in result, bool(extra))
                if extra:
                    self.assertFalse(tools.read_versions.snapshot())

    def test_read_limit_and_no_unvalidated_tail_even_for_path_only_results(self):
        raw = b"needle\n" + b"x" * (MAX_READ - 7)
        self.source.write_bytes(raw)
        result = self.tools.search("needle", self.source.name)
        self.assertEqual(result["bytes_read"], MAX_READ)
        self.assertEqual(result["matches"][0]["line"], 1)
        with self.source.open("ab") as stream:
            stream.write(b"!")
        for mode in ("files", "read"):
            with self.assertRaisesRegex(ToolError, "8 MiB"):
                self.tools.search("needle", self.source.name, output_mode=mode)
        for tail in (b"\0", b"\xff", b"sk-" + b"z" * 30):
            self.source.write_bytes(raw[:MAX_FILE] + b"\n" + tail)
            result = self.tools.execute("grep", {"path": self.source.name, "pattern": "needle", "output_mode": "files"})
            self.assertIn("error", result)
            self.assertNotIn("files", result)

    def test_seven_digit_resume_line(self):
        self.source.write_bytes(b"hit\n" + b"\n" * 999998 + b"hit")
        args = dict(path=self.source.name, query="hit", output_mode="read", limit=1)
        first = self.tools.search(**args)
        self.assertTrue(first["next_cursor"].endswith(":1000000"))
        self.assertEqual(self.tools.search(**args, cursor=first["next_cursor"])["content"], "1000000: hit")

    def test_byte_jumps_preserve_crlf_unicode_case_expansion_and_next_search_page(self):
        prefix = ("首行\r\n\n正文\u2028" + "ß界🙂" * 5000).encode()
        self.source.write_bytes(prefix + "ßTarget123\rTarget123".encode())
        for pattern, options, extra in (("Target[0-9]+", {}, 2), ("Target", {"literal": True}, 2),
                                        ("starget", {"literal": True, "ignore_case": True}, 0)):
            with self.subTest(pattern=pattern):
                args = dict(pattern=pattern, path=self.source.name, **options)
                result = self.tools.grep(**args, output_mode="read")
                self.assertIn("max-output", result["error"])
                self.assertNotIn("read_id", result)
                self.assertNotIn("content", result)
                self.assertEqual(result["line"], 3)
                self.assertEqual(result["match_byte_offset"], len(prefix) + extra)
                content = self.tools.grep(**args)
                self.assertEqual(content["read_file_cursor"], result["read_file_cursor"])
                page = self.tools.read_file(self.source.name, cursor=result["read_file_cursor"])
                self.assertIn("ßTarget123", page["content"])
                self.assertEqual(page["content"].encode(), self.source.read_bytes()[page["byte_offset"]:])
                if extra:
                    resume = self.tools.grep(**args, output_mode="read", cursor=result["next_cursor"])
                    self.assertEqual(resume["content"], "4: Target123")

    def test_byte_zero_cursor_remains_bound_to_original_path_content_and_policy(self):
        raw = b"first" + b"x" * 4096
        self.source.write_bytes(raw)
        cursor = self.tools.grep("first", self.source.name)["read_file_cursor"]
        self.assertTrue(cursor.endswith(":0"))
        self.assertEqual(self.tools.read_file(self.source.name, cursor=cursor)["byte_offset"], 0)
        other = self.root / "other.txt"
        other.write_bytes(raw)
        with self.assertRaisesRegex(ToolError, "another path"):
            self.tools.read_file(other.name, cursor=cursor)
        self.source.write_bytes(raw + b"!")
        with self.assertRaisesRegex(ToolError, "changed"):
            self.tools.read_file(self.source.name, cursor=cursor)
        (self.root / ".sprigignore").write_text("data.txt\n", encoding="utf-8")
        with self.assertRaisesRegex(ToolError, "excluded"):
            self.tools.read_file(self.source.name, cursor=cursor)

    def test_secret_disabled_tool_and_tight_wire_budget_do_not_expose_jump(self):
        secret = "private-fixture-value"
        self.source.write_bytes(b"first" + b"x" * MAX_FILE + b"\n" + secret.encode())
        with closing(Tools(replace(self.config, disabled_tools=("read_file",)), self.fail)) as tools:
            skipped = tools.grep("first", self.source.name)
            self.assertEqual(skipped["over_file_limit"], 1)
            self.assertNotIn("explicit_file_limit_bytes", skipped)
            self.assertNotIn("read_file_cursor", skipped)
        with closing(Tools(replace(self.config, api_key=secret), self.fail)) as tools:
            for mode in ("read", "content"):
                result = tools.execute("grep", {"path": self.source.name, "pattern": "first", "output_mode": mode})
                self.assertTrue({"read_file_cursor", "next_cursor", "sha256", "read_id"}.isdisjoint(result))
        with self.tools.limit_page("grep", 200):
            page = self.tools.grep("first", self.source.name)
        self.assertTrue(page["truncated"])
        self.assertNotIn("read_file_cursor", page)
        self.assertLessEqual(self.tools._result_wire_size(page), 200)

    def test_recheck_of_long_line_uses_original_regex_budget(self):
        self.source.write_bytes(b"first" + b"x" * 4096)
        with patch.object(RegexMatcher, "_search", side_effect=[0, RegexBudgetExceeded]):
            page = self.tools.grep("first", self.source.name, output_mode="read")
        self.assertTrue(page["timed_out"])
        self.assertNotIn("read_file_cursor", page)
        self.assertNotIn("content", page)

    def test_changed_or_cancelled_read_cannot_return_partial_hit(self):
        self.source.write_bytes(b"first" + b"x" * MAX_FILE)
        with patch.object(self.tools, "_revision", side_effect=["new", "original"]):
            with self.assertRaisesRegex(ToolError, "changed while reading"):
                self.tools.grep("first", self.source.name, output_mode="read")
        with patch.object(self.tools, "_check_cancelled", side_effect=[None] * 5 + [KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                self.tools.grep("first", self.source.name, output_mode="files")
        self.assertFalse(self.tools.read_versions.snapshot())
        self.assertTrue(self.tools.grep("first", self.source.name, output_mode="files")["files"])

    def test_streaming_protocols_reach_late_value_in_one_followup_read(self):
        self.source.write_bytes(b"x" * (MAX_FILE + 10) + b"target=112358")
        for protocol in ("chat_completions", "messages", "responses"):
            with self.subTest(protocol=protocol):
                captured = []

                def read(data):
                    hit = next(v for v in values(data) if "read_file_cursor" in v)
                    self.assertEqual(hit["match_byte_offset"], MAX_FILE + 10)
                    return answer(protocol, True, calls=[("page", "read_file", {
                        "path": self.source.name, "cursor": hit["read_file_cursor"]})])

                def finish(data):
                    page = next(v for v in values(data) if "byte_offset" in v)
                    self.assertIn("target=112358", page["content"])
                    self.assertNotIn("read_id", page)
                    return answer(protocol, True, text="Found it")

                replies = [answer(protocol, True, calls=[("find", "grep", {
                    "pattern": "target=", "path": self.source.name, "output_mode": "read"})]), read, finish]
                with backend(protocol, replies, captured, stream=True) as url:
                    config = replace(self.config, wire_api=protocol, base_url=url, proxy="direct",
                                     max_steps=3, stream=True, max_context_bytes=16384)
                    with closing(Tools(config, self.fail)) as tools:
                        _, done = Agent(config, Provider(config), tools, lambda _: None).run("Find target")
                self.assertTrue(done)
                self.assertEqual(len(captured), 3)
                self.assertTrue(all(item["bytes"] <= config.max_context_bytes for item in captured))
