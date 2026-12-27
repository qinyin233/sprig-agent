"""Disjoint line pages retain only observed complete lines and respect read budgets."""
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import io
from itertools import product
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import _complete_read
from sprig_agent.provider import Provider
from sprig_agent.tools import MAX_FILE, Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


def selected(ranges):
    return [i for a, b in ranges for i in range(a, b + 1)]


class RangePageTests(unittest.TestCase):
    def test_line_boundaries_agree_with_untranslated_text_mode(self):
        from sprig_agent.range_pages import physical_spans
        for pieces in product(("甲", "\r", "\n", "a\u2028b", ""), repeat=4):
            text = "".join(pieces)
            self.assertEqual([text[i:j] for i, j in physical_spans(text)], list(io.StringIO(text, newline="")))

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "模块.py"
        self.config = Config(self.root, "fixture", max_output=760, max_steps=2, proxy="direct")
        self.lines = [f'# {i} 中文 "路径\\文件" 世界' + ("\r\n", "\r", "\n")[i % 3] for i in range(1, 201)]
        self.path.write_bytes("".join(self.lines).encode())
        self.cancel = threading.Event()
        self.tools = Tools(self.config, self.fail, self.cancel)
        self.addCleanup(self.tools.close)
        self.args = {"path": self.path.name, "ranges": [[1, 24], [22, 32], [61, 74], [190, 200]]}

    def read(self, args=None, *, tools=None, budget=None):
        tools = tools or self.tools
        with tools.instructions.model_action(), tools.limit_page("read_file", budget):
            return tools.execute("read_file", args or self.args)

    def test_all_pages_partition_the_original_selection_without_reopening_or_guessing(self):
        self.assertIn("error", self.tools.execute("read_file", self.args))
        self.assertFalse(self.tools.read_versions.snapshot())
        args, seen, ids = self.args, set(), set()
        left = set(selected(args["ranges"]))
        for page in range(58):
            with patch.object(self.tools, "_read_validated", wraps=self.tools._read_validated) as read:
                result = self.read(args, budget=625)
                self.assertEqual(read.call_count, 1)
            self.assertNotIn("error", result)
            self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), self.config.max_output)
            self.assertLessEqual(self.tools._result_wire_size(result), 625)
            self.assertEqual(result["sha256"], sha256(self.path.read_bytes()).hexdigest())
            ids.add(result["read_id"])
            indices = selected(result["ranges"])
            if not page:
                self.assertTrue({1, 61, 190}.issubset(indices))
            self.assertTrue(indices)
            self.assertEqual(indices, sorted(set(indices)))
            self.assertTrue(left.issuperset(indices))
            self.assertTrue(seen.isdisjoint(indices))
            seen.update(indices)
            left.difference_update(indices)
            self.assertEqual(result["content"], "".join(f"{i}: {self.lines[i - 1]}" for i in indices))
            self.assertEqual(result["range_complete"], not left)
            self.assertEqual(_complete_read(result, args), not left)
            if not left:
                self.assertNotIn("next_ranges", result)
                break
            self.assertTrue(result["truncated"])
            self.assertEqual(selected(result["next_ranges"]), sorted(left))
            args = {"path": self.path.name, "ranges": result["next_ranges"]}
        self.assertFalse(left)
        self.assertEqual(len(ids), 1)

    def test_explicit_eof_policy_revision_and_disabled_tools_remain_in_force(self):
        args = {**self.args, "ranges": [[1, 145], [170, 400]]}
        self.assertIn("error", self.read(args))
        self.assertFalse(self.tools.read_versions.snapshot())
        result = self.read({**args, "clip_eof": True})
        self.assertTrue(result["eof_clipped"])
        self.assertEqual(result["total_lines"], 200)
        self.assertEqual(result["next_ranges"][-1][1], 200)
        self.path.write_bytes(self.path.read_bytes() + b"changed outside the page\n")
        stale = self.tools.execute("edit_lines", {"path": self.path.name, "read_id": result["read_id"],
                                                  "edits": [{"start_line": 1, "end_line": 1, "lines": ["new"]}]})
        self.assertEqual(stale["edit_failure"]["reason"], "stale_revision")
        self.assertNotEqual(self.read()["read_id"], result["read_id"])
        (self.root / ".sprigignore").write_text(self.path.name, encoding="utf-8")
        self.assertIn("error", self.read())

    def test_no_leak_from_other_ranges_or_unselected_tail_no_handle_on_failure(self):
        initial = self.path.read_bytes()
        for tail in (b"\0", b"\xff", b"sk-" + b"x" * 36):
            with self.subTest(tail=tail[:1]):
                self.path.write_bytes(initial + tail)
                self.assertEqual(set(self.read()), {"error"})
        secret = "private-marker"
        self.path.write_bytes(initial + secret.encode())
        with closing(Tools(replace(self.config, api_key=secret), self.fail)) as protected:
            result = self.read(tools=protected)
            self.assertEqual(set(result), {"error"})
            self.assertFalse(protected.read_versions.snapshot())
        self.path.write_bytes(initial)
        self.assertEqual(set(self.read(budget=120)), {"error"})
        self.assertFalse(self.tools.read_versions.snapshot())
        self.cancel.set()
        with self.assertRaises(KeyboardInterrupt):
            self.read()

    def test_huge_first_line_can_leave_room_for_a_distant_range_without_edit_authority(self):
        self.path.write_bytes(b"a" * (MAX_FILE + 1) + b"\nother\nlast")
        result = self.read({"path": self.path.name, "ranges": [[1, 1], [3, 3]]})
        self.assertEqual(result["content"], "3: last")
        self.assertEqual(result["next_ranges"], [[1, 1]])
        self.assertEqual(result["edit_limit_bytes"], MAX_FILE)
        self.assertNotIn("read_id", result)
        self.assertNotIn("sha256", result)
        self.assertIn("error", self.read({"path": self.path.name, "ranges": [[1, 1]]}))

    def test_http_protocols_show_explicit_continuation_but_never_approve_automatically(self):
        for protocol in ("chat_completions", "responses", "messages"):
            with self.subTest(protocol=protocol):
                captured, rows = [], []

                def final(body):
                    rows.extend(v for v in values(body) if "next_ranges" in v)
                    return answer(protocol, True, text="Page received.")

                replies = [answer(protocol, True, calls=[("r", "read_file", self.args)]), final]
                with backend(protocol, replies, captured, stream=True) as url:
                    cfg = replace(self.config, wire_api=protocol, base_url=url, stream=True, max_context_bytes=16384)
                    with closing(Tools(cfg, self.fail)) as tools:
                        _, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Inspect requested lines.")
                self.assertTrue(done)
                self.assertEqual(len(rows), 1)
                self.assertFalse(rows[0]["range_complete"])
                self.assertTrue(all(r["bytes"] <= cfg.max_context_bytes for r in captured))
