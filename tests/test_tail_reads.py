"""Tail windows keep true physical coordinates, edit guards and hard request limits."""

from contextlib import closing
from dataclasses import replace
import hashlib
import io
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import _complete_read
from sprig_agent.provider import Provider
from sprig_agent.tools import MAX_FILE, MAX_READ, Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


class TailTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "output.txt"
        self.config = Config(self.root, "fixture", max_output=267, proxy="direct")
        self.tools = Tools(self.config, self.fail)
        self.addCleanup(self.tools.close)

    def read(self, **args):
        return self.tools.execute("read_file", {"path": self.path.name, **args})

    def test_negative_positions_resolve_to_absolute_lines_for_all_endings(self):
        for text in ("", "\r", "\n", "\r\n", "\r\n\n", "\r\r\n", "\n\n\r\n\r", "\ufeff头\r末行",
                     "\ufeff开头\r\nabc\ndef\r尾🙂\r\n", "a\u2028b\r\nc\u0085d\vlast"):
            lines = list(io.StringIO(text, newline=""))
            self.path.write_bytes(text.encode())
            for count, limit in product((1, 2, 3, 2000), (None, 1, 4)):
                with self.subTest(text=text, count=count, limit=limit):
                    args = {"path": self.path.name, "offset": -count, "line_numbers": False}
                    if limit is not None:
                        args["limit"] = limit
                    row = self.tools.execute("read_file", args)
                    self.assertNotIn("error", row)
                    expected = lines[-count:][:limit]
                    start = max(1, len(lines) + 1 - count)
                    self.assertEqual(row["content"], "".join(expected))
                    self.assertEqual((row["offset"], row["end_line"], row["total_lines"]),
                                     (start, start - 1 + len(expected), len(lines)))
                    self.assertTrue(row["range_complete"])
                    self.assertEqual(row["truncated"], row["end_line"] != len(lines))
                    self.assertEqual(row["next_offset"], row["end_line"] + 1 if row["truncated"] else None)
                    self.assertEqual(row["sha256"], hashlib.sha256(text.encode()).hexdigest())
                    self.assertTrue(row["read_id"])
                    if lines:
                        self.assertTrue(_complete_read(row, args))
                        self.assertFalse(_complete_read({**row, "offset": start + 1}, args))

    def test_tail_prefers_complete_last_lines_even_when_the_first_line_is_huge(self):
        self.path.write_bytes(b"x" * (MAX_FILE + 100) + b"\r\n" + b"a\n" * 200 + "last🙂".encode())
        page = self.read(offset=-202)
        self.assertNotIn("error", page)
        self.assertTrue(page["content"].endswith("202: last🙂"))
        self.assertTrue(page["content"].startswith(str(page["offset"]) + ": "))
        self.assertLessEqual(len(page["content"].encode()), self.config.max_output)
        self.assertTrue(page["truncated"])
        self.assertFalse(page["line_truncated"] or page["range_complete"])
        self.assertIsNone(page["next_offset"])
        self.assertNotIn("read_id", page)
        self.assertEqual(page["edit_limit_bytes"], MAX_FILE)
        self.path.write_bytes(b"ok\n" + b"x" * 900)
        self.assertIn("cursor='end'", self.read(offset=-2)["error"])

    def test_tail_edits_are_version_pinned_and_need_an_independent_diff(self):
        self.path.write_bytes("head\r\nold尾\r\n".encode())
        approvals = []
        with closing(Tools(self.config, lambda text: approvals.append(text) or False)) as tools:
            read = tools.read_file(self.path.name, offset=-1)
            self.assertEqual(read["content"], "2: old尾\r\n")
            proposal = {"path": self.path.name, "read_id": read["read_id"],
                        "edits": [{"start_line": 2, "end_line": 2, "lines": ["new"]}]}
            self.assertFalse(tools.execute("edit_lines", proposal)["approved"])
            self.path.write_bytes("external\r\nold尾\r\n".encode())
            self.assertIn("error", tools.execute("edit_lines", proposal))
            self.assertEqual(len(approvals), 1)
            self.assertEqual(self.path.read_bytes(), "external\r\nold尾\r\n".encode())

    def test_reverse_paging_stops_on_version_path_and_codepoint_boundaries(self):
        raw = ("a中🙂" * 251).encode()
        self.path.write_bytes(raw)
        row = self.read(cursor="end")
        cursor = row["next_cursor"]
        self.assertEqual(row["direction"], "backward")
        self.assertNotIn("read_id", row)
        self.assertEqual(row["end_byte_offset"], len(raw))
        self.assertEqual(row["content"].encode(), raw[row["byte_offset"]:])
        self.assertTrue(0 < len(row["content"].encode()) <= self.config.max_output)
        (self.root / "another").write_bytes(raw)
        self.assertIn("error", self.tools.execute("read_file", {"path": "another", "cursor": cursor}))
        for index in (2, len(raw) + 1):
            self.assertIn("error", self.read(cursor=cursor.rsplit(":", 1)[0] + ":" + str(index)))
        self.path.write_bytes(raw + b"!")
        self.assertIn("changed", self.read(cursor=cursor)["error"])
        self.path.write_bytes(b"")
        empty = self.read(cursor="end")
        self.assertEqual((empty["content"], empty["byte_offset"], empty["end_byte_offset"]), ("", 0, 0))
        self.assertIsNone(empty["next_cursor"])

    def test_unshown_content_is_still_checked_and_no_hash_or_page_is_published(self):
        marker = "fixture-private-value"
        with closing(Tools(replace(self.config, secret_values=(marker,)), self.fail)) as tools:
            for hidden in (marker.encode(), b"sk-" + b"x" * 30, b"\x00", b"\xff", b"x" * MAX_READ):
                self.path.write_bytes(hidden + b"\nvisible")
                for mode in ({"offset": -1}, {"cursor": "end"}):
                    result = tools.execute("read_file", {"path": self.path.name, **mode})
                    self.assertIn("error", result)
                    self.assertNotIn("visible", json.dumps(result))
                    self.assertFalse({"read_id", "content", "next_cursor", "sha256"} & result.keys())
            self.assertFalse(tools.read_versions.snapshot())

    def test_invalid_modes_and_zero_do_not_silently_read_a_different_range(self):
        self.path.write_bytes(b"head\ntail")
        for args in ({"offset": 0}, {"offset": -2001}, {"offset": -1.0}, {"offset": -1, "cursor": "end"},
                     {"offset": -1, "ranges": [[1, 1]]}, {"offset": -1, "symbol": "target"},
                     {"offset": -1, "image": True}, {"cursor": "end", "line_numbers": False}):
            self.assertIn("error", self.read(**args))

    def test_more_than_a_million_blank_lines_give_a_usable_continuation(self):
        self.path.write_bytes(b"\n" * 1_100_000 + b"last")
        first = self.read(offset=-2, limit=1)
        self.assertEqual((first["offset"], first["end_line"], first["next_offset"]), (1100000, 1100000, -1))
        last = self.read(offset=first["next_offset"])
        self.assertEqual(last["content"], "1100001: last")
        self.assertIsNone(last["next_offset"])

    def test_wire_pressure_fits_a_suffix_without_moving_or_renumbering_the_last_line(self):
        text = ('line "开头" ' + "\\" * 10 + "\n") * 250 + "final🙂"
        self.path.write_bytes(text.encode())
        for protocol, stream in product(("chat_completions", "responses", "messages"), (True, False)):
            with self.subTest(protocol=protocol, stream=stream):
                captured = []
                replies = [answer(protocol, stream, calls=[("read", "read_file", {"path": self.path.name, "offset": -251})]),
                           answer(protocol, stream, text="Done")]
                with backend(protocol, replies, captured, stream=stream) as url:
                    config = replace(self.config, wire_api=protocol, stream=stream, max_context_bytes=16384,
                                     base_url=url, max_output=16384, max_steps=2)
                    with closing(Tools(config, self.fail)) as tools:
                        _, done = Agent(config, Provider(config), tools, lambda _: None).run("Inspect " + "a" * 6500)
                        self.assertTrue(done)
                        row = next(item for item in values(captured[-1]["body"]) if item.get("end_line") == 251)
                        self.assertTrue(row["content"].endswith("251: final🙂"))
                        self.assertFalse(row["range_complete"])
                        self.assertTrue(row["truncated"])
                        self.assertIsNone(row["next_offset"])
                        self.assertGreater(row["offset"], 1)
                        self.assertEqual(tools.read_versions.resolve(row["read_id"], (self.path.name,)),
                                         hashlib.sha256(text.encode()).hexdigest())
                        self.assertLessEqual(captured[-1]["bytes"], config.max_context_bytes)
