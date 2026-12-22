"""Bounded plain reads through the same wire requests used by the agent."""

from contextlib import closing
from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context
from sprig_agent.provider import Provider
from sprig_agent.tools import FILE_PAGE_BUDGET_ERROR, MAX_FILE, MAX_READ, Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


class DefaultReadPages(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cfg = Config(self.root, "fixture", max_context_bytes=16384, proxy="direct",
                          secret_values=("private_fixture_value_123",))
        self.approve = Mock(return_value=False)
        self.tools = Tools(self.cfg, self.approve)
        self.addCleanup(self.tools.close)
        self.path = self.root / "main.py"

    def read(self, budget):
        with self.tools.limit_page("read_file", budget):
            return self.tools.execute("read_file", {"path": self.path.name})

    def test_fits_without_changing_the_original_plain_read_or_truncated_prefix(self):
        for data in (b"", b"first\nlast", b"value = 1\r\n" * 4000):
            with self.subTest(size=len(data)):
                self.path.write_bytes(data)
                plain = self.tools.read_file(self.path.name)
                self.assertEqual(self.read(self.tools._result_wire_size(plain)), plain)
                self.assertNotIn("offset", plain)
                self.assertEqual("read_id" in plain, len(data) <= self.cfg.max_output)
        self.approve.assert_not_called()

    def model_read(self, tools, budget=100000):
        with tools.instructions.model_action(), tools.limit_page("read_file", budget):
            return tools.execute("read_file", {"path": self.path.name})

    def test_editable_plain_read_uses_whole_lines_at_the_display_limit(self):
        head = "\ufeff# 中文\u2028test\r\nvalue = 1\rnext = 2\n".encode()
        raw = head + b"#" * (self.cfg.max_output - len(head) - 1) + "中\n".encode()
        self.path.write_bytes(raw)
        with patch.object(self.tools, "_open_read", wraps=self.tools._open_read) as opened:
            page = self.model_read(self.tools)
        opened.assert_called_once()
        self.assertEqual(page["content"].encode(), head)
        self.assertEqual((page["offset"], page["end_line"], page["next_offset"], page["total_lines"]), (1, 3, 4, 4))
        self.assertFalse(page["line_truncated"] or page["range_complete"])
        self.assertTrue(page["truncated"])
        self.assertEqual(page["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertNotIn("read_guidance", page)
        proposal = [{"start_line": 2, "end_line": 2, "new": "value = 2\r"}]
        rejected = self.tools.edit_lines(self.path.name, page["read_id"], proposal)
        self.assertFalse(rejected["approved"])
        self.assertEqual(self.path.read_bytes(), raw)
        self.path.write_bytes(raw + b"# external edit\n")
        stale = self.tools.edit_lines(self.path.name, page["read_id"], proposal)
        self.assertEqual(stale["edit_failure"]["reason"], "stale_revision")
        self.approve.assert_called_once()

    def test_display_and_edit_limits_are_inclusive_and_budget_is_measured_once(self):
        line = b"value = 1\n"
        for size in (self.cfg.max_output, self.cfg.max_output + 1, MAX_FILE, MAX_FILE + 1):
            with self.subTest(size=size):
                self.path.write_bytes((line * (size // len(line) + 1))[:size])
                budget = Mock(return_value=100000)
                row = self.model_read(self.tools, budget)
                budget.assert_called_once_with()
                self.assertEqual("read_id" in row, size <= MAX_FILE)
                self.assertEqual(row["truncated"], size > self.cfg.max_output)
                self.assertEqual("next_offset" in row, self.cfg.max_output < size <= MAX_FILE)
                self.assertEqual("read_guidance" in row, size > MAX_FILE)
        self.approve.assert_not_called()

    def test_no_extra_scan_when_the_prefix_fits_and_line_edits_are_unavailable(self):
        self.path.write_bytes(b"# more\n" * 3000)
        for settings in ({"read_only": True}, {"disabled_tools": ("edit_lines",)}, {"disabled_tools": ("edit_file",)}):
            with self.subTest(settings=settings), closing(Tools(replace(self.cfg, **settings), self.approve)) as tools:
                with patch.object(tools, "_validated_contents", side_effect=AssertionError("unexpected scan")):
                    self.assertEqual(self.model_read(tools), tools.read_file(self.path.name))
        with self.tools.instructions.model_action():
            self.assertIn("read_guidance", self.tools.read_file(self.path.name))
        self.path.write_bytes(b"x" * (MAX_FILE + 1))
        self.assertEqual(self.model_read(self.tools), self.tools.read_file(self.path.name))
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        self.approve.assert_not_called()

    def test_new_display_limit_path_rejects_unsafe_tails_and_concurrent_changes(self):
        prefix = b"x\n" * (self.cfg.max_output // 2)
        for suffix in (b"\0", b"\xff", b"sk-" + b"a" * 33, self.cfg.secret_values[0].encode()):
            self.path.write_bytes(prefix + suffix)
            self.assertEqual(list(self.model_read(self.tools)), ["error"])
        self.path.write_bytes(prefix + b"end")
        with patch.object(self.tools, "_revision", side_effect=[("before",), ("after",)]):
            self.assertIn("changed while reading", self.model_read(self.tools)["error"])
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        self.approve.assert_not_called()

    def test_long_first_line_gets_a_read_only_cursor_even_with_ample_request_budget(self):
        raw = ("a" + "中文" * 3000 + "\r\n").encode()
        self.path.write_bytes(raw)
        page = self.model_read(self.tools)
        self.assertLessEqual(page["end_byte_offset"], self.cfg.max_output)
        self.assertGreater(page["end_byte_offset"], self.cfg.max_output - 4)
        rest = self.tools.read_file(self.path.name, cursor=page["next_cursor"])
        self.assertEqual((page["content"] + rest["content"]).encode(), raw)
        self.assertNotIn("read_id", page)
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        self.approve.assert_not_called()

    def test_room_for_a_followup_must_not_displace_a_complete_file_that_already_fits(self):
        raw = b"value = 1\n" * 740
        self.path.write_bytes(raw)
        replies = [answer("chat_completions", False, calls=[("first", "read_file", {"path": self.path.name})]),
                   answer("chat_completions", False, text="Done")]
        captured = []
        with backend("chat_completions", replies * 2, captured) as url:
            for attempt in range(2):
                budget = 32768 if not attempt else captured[-1]["bytes"]
                config = replace(self.cfg, base_url=url, max_steps=2, max_context_bytes=budget)
                with closing(Tools(config, self.approve)) as tools:
                    _, done = Agent(config, Provider(config), tools, lambda _: None).run("Inspect")
                self.assertTrue(done)
                result = json.loads(captured[-1]["body"]["messages"][-1]["content"])
                self.assertFalse(result["truncated"])
                self.assertEqual(result["content"].encode(), raw)
                self.assertLessEqual(captured[-1]["bytes"], budget)
        self.approve.assert_not_called()

    def test_complete_physical_lines_pin_exactly_one_validated_snapshot(self):
        for count in (60, 1500):
            with self.subTest(count=count):
                raw = ("\ufefffirst\u2028line\r\n" + '中"文\\\rnext\n' * count + "last").encode()
                self.path.write_bytes(raw)
                with patch.object(self.tools, "_open_read", wraps=self.tools._open_read) as opened:
                    first = self.read(631)
                opened.assert_called_once()
                self.assertLessEqual(self.tools._result_wire_size(first), 631)
                self.assertEqual(first["offset"], 1)
                self.assertGreater(first["end_line"], 1)
                self.assertFalse(first["line_truncated"] or first["range_complete"])
                self.assertTrue(first["truncated"])
                self.assertEqual(first["next_offset"], first["end_line"] + 1)
                lines = list(io.StringIO(raw.decode(), newline=""))
                self.assertEqual(first["total_lines"], len(lines))
                self.assertEqual(first["content"], "".join(lines[:first["end_line"]]))
                self.assertEqual(first["sha256"], hashlib.sha256(raw).hexdigest())
                self.assertEqual(self.tools.read_versions.resolve(first["read_id"], (self.path.name,)), first["sha256"])
                next_row = self.tools.read_file(self.path.name, offset=first["next_offset"], limit=1, line_numbers=False)
                self.assertEqual(next_row["content"], lines[first["end_line"]])
                self.assertEqual(next_row["read_id"], first["read_id"])
                self.path.write_bytes(raw + b"outside returned lines")
                result = self.tools.edit_lines(self.path.name, first["read_id"],
                                               [{"start_line": 1, "end_line": 1, "new": "wrong\n"}])
                self.assertEqual(result["edit_failure"]["reason"], "stale_revision")
                self.assertEqual(self.path.read_bytes(), raw + b"outside returned lines")
        self.approve.assert_not_called()

    def test_fallback_checks_the_unseen_suffix_and_honors_scan_and_edit_limits(self):
        key = self.cfg.secret_values[0]
        for suffix in (b"\0", b"\xff", b"sk-" + b"a" * 33, key.encode()):
            self.path.write_bytes(b"x\n" * 10000 + suffix)
            row = self.read(1024)
            self.assertEqual(list(row), ["error"])
            self.assertNotIn(key, row["error"])
        self.path.write_bytes(b"y\n" * (MAX_FILE // 2 + 1))
        row = self.read(1024)
        self.assertEqual(row["edit_limit_bytes"], MAX_FILE)
        self.assertIn("next_offset", row)
        self.assertNotIn("read_id", row)
        self.path.write_bytes(b"x" * (MAX_READ + 1))
        self.assertIn("8 MiB", self.read(1024)["error"])
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        self.approve.assert_not_called()

    def test_cancel_change_or_new_exclusion_during_fallback_cannot_issue_an_edit_handle(self):
        self.path.write_bytes(b"x\n" * 50000)
        cancel = Event()
        with closing(Tools(self.cfg, self.approve, cancel_event=cancel)) as tools:
            def cancel_after_prefix():
                cancel.set()
                return 1024

            with tools.limit_page("read_file", cancel_after_prefix), self.assertRaises(KeyboardInterrupt):
                tools.execute("read_file", {"path": self.path.name})
            self.assertEqual(tools.read_versions.snapshot(), ())
        # Simulate a changed final fstat without depending on platform sharing modes.
        with patch.object(self.tools, "_revision", side_effect=[("before",), ("after",)]):
            self.assertIn("changed while reading", self.read(1024)["error"])
        validate = self.tools._validated_contents

        def exclude(*args):
            contents = validate(*args)
            (self.root / ".sprigignore").write_bytes(b"main.py\n")
            return contents

        with patch.object(self.tools, "_validated_contents", side_effect=exclude):
            self.assertIn("excluded", self.read(1024)["error"])
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        self.approve.assert_not_called()
        self.path.rename(self.root / "closed.py")

    def test_no_room_for_a_page_does_not_install_a_phantom_handle(self):
        self.path.write_bytes(b"short\n" * 100)
        self.assertEqual(self.read(40), {"error": FILE_PAGE_BUDGET_ERROR})
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        first = self.read(512)
        self.assertTrue(first["read_id"].endswith("-1"))
        self.assertFalse(self.tools.edit_lines(self.path.name, first["read_id"],
                         [{"start_line": 1, "end_line": 1, "new": "wrong\n"}])["approved"])
        self.approve.assert_called_once()
        self.assertEqual(self.path.read_bytes(), b"short\n" * 100)

    def test_first_read_in_a_new_directory_budgets_the_new_instruction_file(self):
        source = self.root / "src"
        source.mkdir()
        (source / "AGENTS.md").write_bytes(b"LOCAL_RULE " + b"a" * 3200)
        (source / "mod.py").write_bytes(("value = 1\r\n" + '# 中文 "x\\y"\r\n' * 1200).encode())
        captured = []
        responses = [answer("responses", True, calls=[("plain", "read_file", {"path": "src/mod.py"})]),
                     answer("responses", True, text="Done")]
        with backend("responses", responses, captured, stream=True) as url:
            config = replace(self.cfg, base_url=url, wire_api="responses", stream=True, max_steps=2)
            with closing(Tools(config, self.approve)) as tools:
                _, done = Agent(config, Provider(config), tools, lambda _: None).run("Inspect")
        self.assertTrue(done)
        self.assertEqual(len(captured), 2)
        self.assertNotIn("LOCAL_RULE", json.dumps(captured[0]))
        self.assertLessEqual(captured[1]["bytes"], 16384)
        self.assertIn("LOCAL_RULE", json.dumps(captured[1]))
        self.assertTrue(any(row.get("content", "").startswith("value = 1\r\n") and "read_id" in row
                            for row in values(captured[1]["body"]) if isinstance(row.get("content"), str)))
        self.approve.assert_not_called()

    def test_implicit_first_byte_page_supports_explicit_continuation_and_compaction(self):
        raw = ("\ufeff" + '中文🙂 "路径\\文件"' * 680 + "\r\n").encode()
        self.path.write_bytes(raw)
        for api in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(api=api, stream=stream):
                    captured, observed = [], bytearray()

                    def advance(data):
                        pages = [row for row in values(data) if "byte_offset" in row and "content" in row]
                        page = pages[-1]
                        self.assertEqual(page["byte_offset"], len(observed))
                        observed.extend(page["content"].encode())
                        self.assertEqual(page["end_byte_offset"], len(observed))
                        self.assertNotIn("read_id", page)
                        if page["next_cursor"] is None:
                            return answer(api, stream, text="Complete")
                        return answer(api, stream, calls=[("more" + str(len(captured)), "read_file", {
                            "path": self.path.name, "cursor": page["next_cursor"]})])

                    first = answer(api, stream, calls=[("plain", "read_file", {"path": self.path.name})])
                    with backend(api, [first] + [advance] * 11, captured, stream=stream) as url:
                        config = replace(self.cfg, base_url=url, wire_api=api, stream=stream, max_steps=12,
                                         read_only=True, compact_context=True, context_keep_recent_messages=16)
                        with closing(Tools(config, self.approve)) as tools:
                            history, done = Agent(config, Provider(config), tools, lambda _: None).run("Inspect file")
                            self.assertEqual(tools.read_versions.snapshot(), ())
                    self.assertTrue(done)
                    self.assertTrue(all(row["bytes"] <= 16384 for row in captured))
                    self.assertEqual(observed, raw)
                    self.assertGreater(len(captured), 3)
                    self.assertTrue(any((row.get("context_elided") and row.get("byte_offset") == 0)
                                        or row.get("byte_pages", 0) > 0 for row in values(captured[2]["body"])))
                    pages = [json.loads(row["content"]) for row in history if row["role"] == "tool"]
                    self.assertEqual(b"".join(row["content"].encode() for row in pages), raw)
        self.approve.assert_not_called()

    def test_implicit_first_page_stays_visible_on_stale_cursor_or_intervening_input(self):
        self.path.write_bytes(b"x" * 16000)
        first = self.read(1024)
        args = {"path": self.path.name, "cursor": first["next_cursor"]}
        second = self.tools.execute("read_file", args)
        self.path.write_bytes(b"changed")
        failed = self.tools.execute("read_file", args)
        self.assertIn("file changed", failed["error"])

        def turn(identity, arguments, value):
            return [{"role": "assistant", "content": None, "tool_calls": [{"id": identity, "type": "function",
                    "function": {"name": "read_file", "arguments": json.dumps(arguments)}}]},
                    {"role": "tool", "tool_call_id": identity, "content": json.dumps(value)}]

        start = [{"role": "system", "content": "system"}, {"role": "user", "content": "inspect"},
                 *turn("plain", {"path": self.path.name}, first)]
        for follow in (turn("next", args, failed), [{"role": "user", "content": "new task"}, *turn("next", args, second)]):
            messages, _ = prepare_context(self.cfg, [*start, *follow], [], compact=True, force=True)
            self.assertIn(start[-1], messages)

    def test_continuation_does_not_decode_other_recent_read_bodies(self):
        self.path.write_bytes(b"x" * 20000)
        first = self.read(1024)
        args = {"path": self.path.name, "cursor": first["next_cursor"]}
        with self.tools.limit_page("read_file", 1024):
            second = self.tools.execute("read_file", args)
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "inspect"}]
        protected = set()

        def add(identity, arguments, result):
            history.append({"role": "assistant", "content": None, "tool_calls": [{"id": identity, "type": "function",
                "function": {"name": "read_file", "arguments": json.dumps(arguments)}}]})
            content = json.dumps(result)
            history.append({"role": "tool", "tool_call_id": identity, "content": content})
            return content

        protected.add(add("other", {"path": "other.txt"}, {**first, "path": "other.txt"}))
        protected.add(add("old", {"path": self.path.name}, {"path": self.path.name, "content":
                          '{"next_cursor":"example","byte_offset":0}\n' * 100}))
        add("first", {"path": self.path.name}, first)
        add("more", args, second)
        decode = json.loads

        def guarded(text, *args, **kwargs):
            self.assertNotIn(text, protected)
            return decode(text, *args, **kwargs)

        config = replace(self.cfg, context_keep_recent_messages=16, preserve_reasoning=True)
        with patch("sprig_agent.context.json.loads", side_effect=guarded):
            projected, _ = prepare_context(config, history, [], compact=True, force=True)
        self.assertTrue(json.loads(projected[-3]["content"])["context_elided"])
        self.assertEqual(projected[-1], history[-1])

    def test_parallel_plain_reads_support_two_approved_edits_within_two_requests(self):
        self.check_parallel_edits(self.cfg)

    def test_ordinary_output_cap_also_allows_two_approved_edits_in_two_requests(self):
        self.check_parallel_edits(Config(self.root, "fixture", proxy="direct"))

    def check_parallel_edits(self, cfg):
        paths = ("a.py", "b.py")
        line = '# 中文 "x\\y"\r\n'
        pad = line * 1200
        check = (sys.executable, "-I", "-B", "-c",
                 "import sys; sys.path.insert(0, '.'); import a, b; assert a.value == b.value == 2")
        for api in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(api=api, stream=stream):
                    for path in paths:
                        (self.root / path).write_bytes(("value = 1\r\n" + pad).encode())
                    captured, approvals = [], []

                    def edit(data):
                        pages = {row["path"]: row for row in values(data) if "read_id" in row and "content" in row}
                        self.assertEqual(set(pages), set(paths))
                        for row in pages.values():
                            self.assertTrue(row["truncated"])
                            self.assertFalse(row["line_truncated"] or row["range_complete"])
                            self.assertEqual(row["next_offset"], row["end_line"] + 1)
                            self.assertEqual(row["content"], "value = 1\r\n" + line * (row["end_line"] - 1))
                            self.assertLessEqual(len(row["content"].encode()), cfg.max_output)
                        self.assertIn("patch_files", [row.get("name") or row["function"]["name"] for row in data["tools"]])
                        files = [{"path": path, "read_id": pages[path]["read_id"],
                                  "patch": "@@\n-value = 1\n+value = 2"} for path in paths]
                        return answer(api, stream, calls=[("patch", "patch_files", {"files": files})])

                    reads = answer(api, stream, calls=[("read" + str(i), "read_file", {"path": path})
                                                      for i, path in enumerate(paths)])
                    with backend(api, [reads, edit], captured, stream=stream) as url:
                        config = replace(cfg, base_url=url, wire_api=api, stream=stream, max_steps=2, checks=(check,))
                        with closing(Tools(config, lambda text: approvals.append(text) or True)) as tools:
                            _, done = Agent(config, Provider(config), tools, lambda _: None).run("Inspect values and fix both")
                    self.assertTrue(done)
                    self.assertEqual(len(captured), 2)
                    self.assertTrue(all(row["bytes"] <= cfg.max_context_bytes for row in captured))
                    self.assertEqual(len(approvals), 3)
                    for path in paths:
                        self.assertEqual((self.root / path).read_bytes(), ("value = 2\r\n" + pad).encode())
