"""Bounded search, long-line navigation and read-only limits."""
from contextlib import closing
from dataclasses import replace
from itertools import product
import json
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

    def test_directory_keeps_short_matches_and_a_jump_past_an_oversized_line(self):
        prefix = ("first target\r\n" + "🙂ß" * 2000).encode()
        self.source.write_bytes(prefix + b"target=123\rtarget last")
        for tool, args in (("grep", {"pattern": "target"}), ("search", {"query": "target"})):
            with self.subTest(tool=tool):
                result = self.tools.execute(tool, args)
                self.assertEqual([row["line"] for row in result["matches"]], [1, 3])
                self.assertTrue(result["truncated"])
                hit, = result["match_locations"]
                self.assertEqual((hit["path"], hit["line"], hit["match_byte_offset"]),
                                 (self.source.name, 2, len(prefix)))
                self.assertNotIn("text", hit)
                self.assertNotIn("read_id", hit)
                self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 512)
                page = self.tools.read_file(hit["path"], cursor=hit["read_file_cursor"])
                self.assertIn("target=123", page["content"])
        self.assertNotIn("match_locations", self.tools.grep("target", limit=1))
        self.assertNotIn("match_locations", self.tools.grep("target", matches_per_file=1))
        self.assertEqual([row["line"] for row in self.tools.grep("target", limit=2)["matches"]], [1])
        self.source.write_bytes(b"target changed")
        with self.assertRaisesRegex(ToolError, "changed"):
            self.tools.read_file(hit["path"], cursor=hit["read_file_cursor"])

    def test_directory_locations_distinguish_missing_context_from_missing_text(self):
        self.source.write_bytes(("前文" * 500 + "\nneedle\nend\n").encode())
        for args in ({"context": 1}, {"context": 50, "literal": True}):
            with self.subTest(args=args):
                result = self.tools.grep("needle", **args)
                self.assertTrue(result["truncated"])
                self.assertEqual(result["matches"], [])
                self.assertEqual(result["match_locations"], [
                    {"path": self.source.name, "line": 2, "text": "needle", "context_omitted": True}])
        self.assertNotIn("match_locations", self.tools.grep("needle", context=0))
        self.assertFalse(self.tools.read_versions.snapshot())

    def test_directory_locations_never_crowd_out_versions_for_visible_lines(self):
        self.source.write_bytes(b"first target\n" + b"x" * 5000 + b"target=123\ntarget last")
        with closing(Tools(replace(self.config, read_only=False), self.fail)) as tools:
            result = tools.grep("target")
            self.assertEqual([row["line"] for row in result["matches"]], [1, 3])
            read, = result["match_reads"]
            self.assertEqual(read["path"], self.source.name)
            self.assertEqual(tools.read_versions.resolve(read["read_id"], (self.source.name,)), read["sha256"])
            self.assertNotIn("match_locations", result)

    def test_locations_are_bounded_filtered_and_cancelled_like_normal_hits(self):
        for i in range(10):
            (self.root / f"sample{i}.txt").write_bytes(b"_" * 18000 + b"target\n")
        (self.root / "extra.py").write_bytes(b"_" * 18000 + b"target")
        (self.root / ".sprigignore").write_bytes(b"sample5.txt\n")
        with closing(Tools(replace(self.config, max_output=16000), self.fail)) as tools:
            result = tools.grep("target", glob="*.txt")
            self.assertEqual(result["files_read"], 9)
            paths = [hit["path"] for hit in result["match_locations"]]
            self.assertEqual(len(paths), 8)
            self.assertTrue(set(paths) <= {f"sample{i}.txt" for i in range(10) if i != 5})
            self.assertEqual(len(set(paths)), len(paths))
            with patch.object(tools, "_match_location", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    tools.grep("target", glob="*.txt")

    def test_dense_omissions_attempt_only_one_jump_per_file_and_keep_later_reads(self):
        self.source.write_bytes((b"target" + b"_" * 2000 + b"\n") * 90 + b"target end")
        with closing(Tools(replace(self.config, read_only=False, max_output=1024), self.fail)) as tools:
            with patch.object(tools, "_match_location", return_value={}) as lookup:
                result = tools.grep("target")
            self.assertEqual(lookup.call_count, 1)
            self.assertEqual(result["matches"], [{"path": self.source.name, "line": 91, "text": "target end"}])
            self.assertEqual(result["match_reads"][0]["path"], self.source.name)
            self.assertNotIn("match_locations", result)

    def test_late_instruction_scope_leaves_a_jump_when_it_displaces_every_match(self):
        folder = self.root / "lib"
        folder.mkdir()
        (folder / "AGENTS.md").write_bytes(b"Nested guidance")
        source = folder / "sample.txt"
        source.write_bytes(b"x" * 4000 + b"target=123")
        with closing(Tools(replace(self.config, read_only=False, max_output=8000), self.fail)) as tools:
            def budget():
                return 500 if ("lib",) in tools.instructions.scopes else 7000

            with tools.limit_page("grep", budget), patch.object(tools, "_read", wraps=tools._read) as read:
                result = tools.grep("target", glob="*.txt")
            self.assertEqual(read.call_count, 1)
            self.assertEqual(budget(), 500)
            self.assertLessEqual(tools._result_wire_size(result), 500)
            self.assertTrue(result["truncated"])
            self.assertFalse(result["matches"] or tools.read_versions.snapshot())
            hit, = result["match_locations"]
            self.assertEqual((hit["path"], hit["match_byte_offset"]), ("lib/sample.txt", 4000))
            page = tools.read_file(hit["path"], cursor=hit["read_file_cursor"])
            self.assertIn("target=123", page["content"])

    def test_late_location_is_rechecked_after_new_exclusion(self):
        self.source.write_bytes(b"_" * 4000 + b"target")
        with closing(Tools(replace(self.config, read_only=False, max_output=8000), self.fail)) as tools:
            locate = tools._match_location

            def hide(*args):
                located = locate(*args)
                (self.root / ".sprigignore").write_text("data.txt\n", encoding="utf-8")
                return located

            with (patch.object(tools, "_wire_budget_for", side_effect=[7000, 500]),
                  patch.object(tools, "_match_location", side_effect=hide) as jump):
                result = tools.grep("target")
            jump.assert_called_once()
            self.assertNotIn("data.txt", json.dumps(result))
            self.assertFalse(tools.read_versions.snapshot())

    def test_directory_locators_do_not_replace_source_validation_or_acquire_edit_handles(self):
        self.source.write_bytes(b"x" * 4096 + b"needle\n")
        with closing(Tools(replace(self.config, read_only=False), self.fail)) as tools:
            hit, = tools.grep("needle")["match_locations"]
            self.assertFalse(tools.read_versions.snapshot())
            with tools.limit_page("grep", 180):
                tight = tools.grep("needle")
            self.assertLessEqual(tools._result_wire_size(tight), 180)
            self.assertNotIn("match_locations", tight)
            with patch.object(RegexMatcher, "_search", side_effect=[4096, RegexBudgetExceeded]):
                expired = tools.grep("needle")
            self.assertTrue(expired["timed_out"])
            self.assertNotIn("match_locations", expired)
            hidden = self.root / ".sprigignore"
            def hide(*args):
                hidden.write_text("data.txt\n", encoding="utf-8")
                return hit
            with patch.object(tools, "_match_location", side_effect=hide):
                changed = tools.grep("needle")
            self.assertNotIn("data.txt", json.dumps(changed))
            self.assertFalse(tools.read_versions.snapshot())

    def test_no_directory_jump_for_denied_protected_or_unvalidated_sources(self):
        secret = "private-fixture-value"
        raw = b"needle" + b"x" * 8192 + b"\n"
        self.source.write_bytes(raw)
        with closing(Tools(replace(self.config, disabled_tools=("read_file",)), self.fail)) as tools:
            self.assertNotIn("match_locations", tools.grep("needle"))
        with closing(Tools(replace(self.config, api_key=secret), self.fail)) as tools:
            for tail in (b"\x00", b"\xff", secret.encode(), b"sk-" + b"z" * 30):
                self.source.write_bytes(raw + tail)
                self.assertNotIn("match_locations", tools.grep("needle"))
            self.source.rename(self.root / (secret + ".txt"))
            (self.root / (secret + ".txt")).write_bytes(raw)
            self.assertNotIn("match_locations", tools.grep("needle"))

    def test_directory_jump_drives_a_real_followup_read_on_all_protocols(self):
        source = self.root / "docs" / "data.txt"
        source.parent.mkdir()
        source.write_bytes(("一" * 7000 + "target=112358").encode())
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            captured = []

            def read(data):
                result = next(v for v in values(data) if "matches" in v)
                hit, = result["match_locations"]
                self.assertEqual((hit["path"], hit["line"], hit["match_byte_offset"]), ("docs/data.txt", 1, 21000))
                self.assertNotIn("match_reads", result)
                return answer(protocol, stream, calls=[("page", "read_file", {
                    "path": hit["path"], "cursor": hit["read_file_cursor"]})])

            def finish(data):
                page = next(v for v in values(data) if "byte_offset" in v)
                self.assertIn("target=112358", page["content"])
                return answer(protocol, stream, text="Found it")

            replies = [answer(protocol, stream, calls=[("find", "grep", {
                "pattern": "target=", "path": "docs", "glob": "*.txt"})]), read, finish]
            with self.subTest(protocol=protocol, stream=stream), backend(protocol, replies, captured, stream=stream) as url:
                config = replace(self.config, wire_api=protocol, base_url=url, proxy="direct",
                                 max_steps=3, stream=stream, max_context_bytes=16384)
                with closing(Tools(config, self.fail)) as tools:
                    _, done = Agent(config, Provider(config), tools, lambda _: None).run("Find target")
                self.assertTrue(done)
                self.assertEqual(len(captured), 3)
                self.assertTrue(all(item["bytes"] <= config.max_context_bytes for item in captured))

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
