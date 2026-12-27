"""Lossless UTF-8 transfer and version-bound paging of very long lines."""

from contextlib import closing
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context, request_body, request_payload
from sprig_agent.provider import Provider, ProviderError
from sprig_agent.tools import FILE_PAGE_BUDGET_ERROR, MAX_READ, Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend
from tests.test_planning import replies


class TextTransferTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = Config(self.root, "fixture", max_output=257, proxy="direct")
        self.approve = Mock(side_effect=AssertionError("reads must not request approval"))
        self.tools = Tools(self.config, self.approve)
        self.addCleanup(self.tools.close)

    def read(self, **arguments):
        return self.tools.execute("read_file", {"path": "长行.txt", **arguments})

    def test_source_pages_fit_next_request_and_allow_a_version_checked_edit(self):
        first = "value = 1\r\n"
        lines = [first, *['# 中文 "路径\\文件"\r\n'] * 1500]
        raw = ("\ufeff" + '中文🙂 "路径\\文件"' * 1500).encode("utf-8")
        for protocol in ("chat_completions", "messages", "responses"):
            for streamed in (False, True):
                with self.subTest(protocol=protocol, stream=streamed):
                    captured, approvals = [], []
                    root = self.root / (protocol + str(streamed))
                    root.mkdir()
                    (root / "code.py").write_bytes("".join(lines).encode("utf-8"))
                    (root / "data.txt").write_bytes(raw)

                    def edit(data):
                        source = next(row for row in values(data) if row.get("path") == "code.py" and "content" in row)
                        self.assertFalse(source["range_complete"])
                        self.assertFalse(source["line_truncated"])
                        end = source["end_line"]
                        self.assertGreater(end, 1)
                        self.assertEqual(source["next_offset"], end + 1)
                        self.assertEqual(source["content"], "".join(f"{i}: {line}" for i, line in enumerate(lines[:end], 1)))
                        part = next(row for row in values(data) if row.get("path") == "data.txt" and "content" in row)
                        self.assertEqual(part["byte_offset"], 0)
                        self.assertEqual(part["content"].encode("utf-8"), raw[:part["end_byte_offset"]])
                        self.assertNotIn("read_id", part)
                        self.assertTrue(part["next_cursor"])
                        return answer(protocol, streamed, calls=[("edit", "edit_lines", {
                            "path": "code.py", "read_id": source["read_id"],
                            "edits": [{"start_line": 1, "end_line": 1, "new": "value = 2\r\n"}],
                        })])

                    read = answer(protocol, streamed, calls=[
                        ("lines", "read_file", {"path": "code.py", "offset": 1, "limit": 1000}),
                        ("bytes", "read_file", {"path": "data.txt", "cursor": "start"}),
                    ])
                    with backend(protocol, [read, edit], captured, stream=streamed) as url:
                        config = Config(root, "fixture", base_url=url, wire_api=protocol, stream=streamed,
                                        proxy="direct", max_steps=2, max_output=8192, max_context_bytes=20000,
                                        checks=((sys.executable, "-c", "from pathlib import Path; "
                                                 "assert Path('code.py').read_bytes().startswith(b'value = 2\\r\\n')"),))
                        with closing(Tools(config, lambda message: approvals.append(message) or True)) as tools:
                            _, done = Agent(config, Provider(config), tools, lambda _: None).run("Edit value. " + "A" * 8200)
                    self.assertTrue(done)
                    self.assertEqual(len(captured), 2)
                    self.assertLessEqual(captured[-1]["bytes"], config.max_context_bytes)
                    self.assertEqual(len(approvals), 2)
                    self.assertEqual((root / "code.py").read_bytes(), ("value = 2\r\n" + "".join(lines[1:])).encode("utf-8"))

    def test_named_read_can_shorten_but_exact_ranges_reject_without_issuing_an_id(self):
        source = "def inspect():\r\n" + '    # 中文 "路径\\文件"\r\n' * 100 + "    return 1\r\n"
        (self.root / "code.py").write_bytes(source.encode("utf-8"))
        with closing(Tools(replace(self.config, max_output=8192), self.approve)) as tools:
            with tools.limit_page("read_file", 700):
                exact = tools.execute("read_file", {"path": "code.py", "ranges": [[1, 20], [50, 80]]})
                self.assertEqual(exact, {"error": FILE_PAGE_BUDGET_ERROR})
                self.assertEqual(tools.read_versions.snapshot(), ())
                named = tools.execute("read_file", {"path": "code.py", "symbol": "inspect"})
            self.assertFalse(named["symbol_complete"])
            self.assertEqual(named["symbol_end_line"], 102)
            end = named["end_line"]
            self.assertGreater(end, 1)
            self.assertEqual(named["next_offset"], end + 1)
            expected = "".join(f"{number}: {line}" for number, line in enumerate(source.splitlines(keepends=True)[:end], 1))
            self.assertEqual(named["content"], expected)
            self.assertEqual(tools.read_versions.resolve(named["read_id"], ("code.py",)), named["sha256"])
            whole = tools.execute("read_file", {"path": "code.py", "symbol": "inspect"})
            self.assertTrue(whole["symbol_complete"])

    def test_explicit_byte_continuations_can_read_a_file_larger_than_free_request_space(self):
        self.byte_continuations(backward=False)

    def test_reverse_byte_continuations_keep_the_latest_page_and_fold_prior_spans(self):
        self.byte_continuations(backward=True)

    def byte_continuations(self, *, backward):
        raw = ("\ufeff" + '中文🙂 "路径\\文件"' * 620 + "\r\n").encode("utf-8")
        (self.root / "large.txt").write_bytes(raw)
        for protocol in ("chat_completions", "messages", "responses"):
            for streamed in (False, True):
                with self.subTest(protocol=protocol, stream=streamed):
                    captured, observed = [], bytearray()

                    def read(cursor, number):
                        return answer(protocol, streamed, calls=[(f"page-{number}", "read_file", {
                            "path": "large.txt", "cursor": cursor,
                        })])

                    def next_page(body):
                        pages = [row for row in values(body) if "byte_offset" in row and "content" in row]
                        page = pages[-1]
                        if backward:
                            self.assertEqual(page["direction"], "backward")
                            self.assertEqual(page["end_byte_offset"], len(raw) - len(observed))
                            observed[:0] = page["content"].encode("utf-8")
                            self.assertEqual(page["byte_offset"], len(raw) - len(observed))
                        else:
                            self.assertEqual(page["byte_offset"], len(observed))
                            observed.extend(page["content"].encode("utf-8"))
                            self.assertEqual(page["end_byte_offset"], len(observed))
                        self.assertNotIn("read_id", page)
                        if page["next_cursor"] is None:
                            return answer(protocol, streamed, text="Done")
                        return read(page["next_cursor"], len(captured))

                    max_steps = 12
                    with backend(protocol, [read("end" if backward else "start", 0)] + [next_page] * (max_steps - 1),
                                 captured, stream=streamed) as url:
                        config = replace(self.config, base_url=url, wire_api=protocol, stream=streamed,
                                         read_only=True, compact_context=True, max_steps=max_steps,
                                         max_output=8192, max_context_bytes=20000)
                        with closing(Tools(config, self.approve)) as tools:
                            history, done = Agent(config, Provider(config), tools, lambda _: None).run("Inspect. " + "A" * 9900)
                    self.assertTrue(done)
                    self.assertGreater(len(captured), 3)
                    self.assertEqual(observed, raw)
                    self.assertTrue(all(item["bytes"] <= config.max_context_bytes for item in captured))
                    self.assertTrue(any(row.get("byte_pages", 0) > 1 for row in values(captured[-1]["body"])))
                    pages = [json.loads(row["content"]) for row in history if row["role"] == "tool"]
                    self.assertEqual(b"".join(page["content"].encode("utf-8")
                                              for page in (reversed(pages) if backward else pages)), raw)
                    if backward:
                        folded = next(row for row in values(captured[-1]["body"]) if row.get("byte_pages", 0) > 1)
                        self.assertEqual(folded["byte_offset"], pages[folded["byte_pages"] - 1]["byte_offset"])
                        self.assertEqual(folded["end_byte_offset"], len(raw))
        self.approve.assert_not_called()

    def test_failed_or_unseen_byte_continuations_keep_the_source_page(self):
        self.incomplete_pages("start")

    def test_failed_reverse_continuations_do_not_fold_visible_evidence(self):
        self.incomplete_pages("end")

    def incomplete_pages(self, cursor):
        (self.root / "长行.txt").write_bytes(('中文🙂 "路径\\文件"' * 100).encode("utf-8"))
        first = self.read(cursor=cursor)
        second = self.read(cursor=first["next_cursor"])
        def assistant(*calls):
            return {"role": "assistant", "content": None, "tool_calls": [{"id": identity, "type": "function",
                "function": {"name": "read_file", "arguments": json.dumps({"path": "长行.txt", "cursor": cursor})}}
                for identity, cursor in calls]}
        def result(identity, body):
            return {"role": "tool", "tool_call_id": identity, "content": json.dumps(body, ensure_ascii=False)}

        initial = [{"role": "system", "content": "system"}, {"role": "user", "content": "inspect"}]
        first_call, second_call = ("first", cursor), ("next", first["next_cursor"])
        first_result, second_result = result("first", first), result("next", second)
        history = [*initial, assistant(first_call), first_result, assistant(second_call), second_result]
        cases = {
            "stale": ([*history[:-1], result("next", {"error": "file changed"})], True, None),
            "different digest": ([*history[:-1], result("next", {**second, "sha256": "d" * 64})], True, None),
            "invalid direction": ([*history[:-1], result("next", {**second, "direction": "unknown"})], True, None),
            "wrong span": ([*history[:-1], result("next", {**second, "byte_offset": first["byte_offset"],
                                                           "end_byte_offset": first["end_byte_offset"]})], True, None),
            "new input": ([*history[:4], {"role": "user", "content": "compare"}, *history[4:]], True, None),
            "same batch": ([*initial, assistant(first_call, second_call), first_result, second_result], True, "next"),
            "compaction disabled": (history, False, None),
        }
        config = replace(self.config, context_trigger_ratio=0)
        for reason, (messages, compact, pending) in cases.items():
            with self.subTest(reason=reason):
                projected, _ = prepare_context(config, messages, [], compact, pending_byte_call=pending)
                self.assertIn(first_result, projected)

    def test_stale_byte_cursor_reports_error_with_the_previous_page_near_budget(self):
        source = self.root / "large.txt"
        source.write_bytes(("中文🙂" * 1500).encode("utf-8"))
        protocol, captured, observed = "chat_completions", [], []
        def call(identity, cursor):
            return answer(protocol, False, calls=[(identity, "read_file", {"path": "large.txt", "cursor": cursor})])
        def change_and_continue(body):
            observed.append(json.loads(body["messages"][-1]["content"]))
            source.write_bytes(source.read_bytes() + b"changed")
            return call("continue", observed[0]["next_cursor"])
        def finish(body):
            self.assertEqual(json.loads(body["messages"][-3]["content"]), observed[0])
            self.assertIn("file changed", json.loads(body["messages"][-1]["content"])["error"])
            return answer(protocol, False, text="File changed")

        with backend(protocol, [call("start", "start"), change_and_continue, finish], captured) as url:
            config = replace(self.config, base_url=url, read_only=True, compact_context=True,
                             max_steps=3, max_output=8192, max_context_bytes=20000)
            with closing(Tools(config, self.approve)) as tools:
                _, done = Agent(config, Provider(config), tools, lambda _: None).run("Inspect. " + "A" * 9900)
        self.assertTrue(done)
        self.assertEqual(len(captured), 3)
        self.assertLessEqual(captured[-1]["bytes"], config.max_context_bytes)
        self.approve.assert_not_called()

    def test_long_single_line_pages_reconstruct_exact_bytes_and_preserve_newlines(self):
        source = "\ufeff" + "中文🙂e\u0301" * 140 + "\r\nend\rnext\n"
        raw = source.encode("utf-8")
        (self.root / "长行.txt").write_bytes(raw)
        line = self.read(limit=1)
        self.assertTrue(line["line_truncated"])
        self.assertIsNone(line["next_offset"])
        cursor, collected, offset = "start", [], 0
        while cursor is not None:
            page = self.read(cursor=cursor)
            self.assertNotIn("error", page)
            self.assertEqual(page["byte_offset"], offset)
            part = page["content"].encode("utf-8")
            self.assertLessEqual(len(part), self.config.max_output)
            self.assertEqual(page["total_bytes"], len(raw))
            self.assertEqual(page["sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(page["end_byte_offset"], offset + len(part))
            self.assertGreater(page["end_byte_offset"], offset)
            self.assertEqual(page["truncated"], page["next_cursor"] is not None)
            self.assertNotIn("read_id", page, "byte fragments must not issue line-edit references")
            collected.append(part)
            offset, cursor = page["end_byte_offset"], page["next_cursor"]
        self.assertEqual(b"".join(collected), raw)
        self.approve.assert_not_called()

    def test_cursor_rejects_changed_file_and_other_path_but_can_resume_valid_bytes(self):
        path = self.root / "长行.txt"
        original = ("中文🙂" * 100).encode()
        path.write_bytes(original)
        (self.root / "other.txt").write_bytes(original)
        first = self.read(cursor="start")
        self.assertIn("error", self.tools.execute("read_file", {"path": "other.txt", "cursor": first["next_cursor"]}))
        path.write_bytes(original + b"changed")
        stale = self.read(cursor=first["next_cursor"])
        self.assertIn("changed", stale["error"])
        self.assertNotIn("content", stale)
        self.tools.read_versions.clear()
        path.write_bytes(original)
        self.assertNotIn("error", self.read(cursor=first["next_cursor"]))
        with closing(Tools(self.config, self.approve)) as tools:
            self.assertNotIn("error", tools.execute("read_file", {"path": "长行.txt", "cursor": first["next_cursor"]}))

    def test_byte_pages_validate_entire_file_before_exposing_any_prefix_or_hash(self):
        for suffix in (b"\0", b"\xff", ("sk-" + "a" * 32).encode()):
            with self.subTest(suffix=suffix[:1]):
                (self.root / "长行.txt").write_bytes(b"safe\n" * 500 + suffix)
                result = self.read(cursor="start")
                self.assertIn("error", result)
                self.assertNotIn("content", result)
                self.assertNotIn("sha256", result)
                self.assertNotIn("next_cursor", result)
        secret = "arbitrary-configured-credential"
        for config in (replace(self.config, api_key=secret), replace(self.config, command_env=(("BUILD_SECRET", secret),))):
            with closing(Tools(config, self.approve)) as tools:
                # A page boundary would split one protected value into ordinary fragments.
                (self.root / "长行.txt").write_text("x" * 250 + secret, encoding="utf-8")
                result = tools.execute("read_file", {"path": "长行.txt", "cursor": "start"})
                self.assertIn("credentials", result["error"])
                self.assertNotIn("content", result)
                self.assertNotIn("sha256", result)
                self.assertNotIn("next_cursor", result)
                self.assertNotIn(secret, str(result))

    def test_invalid_cursor_combinations_unicode_boundaries_empty_and_scan_limit(self):
        (self.root / "长行.txt").write_text("中文🙂" * 100, encoding="utf-8")
        for arguments in ({"cursor": None}, {"cursor": True}, {"cursor": "unknown"},
                          {"cursor": "start", "offset": 2}, {"cursor": "start", "limit": 1},
                          {"cursor": "start", "line_numbers": False}, {"cursor": "x" * 81}):
            self.assertIn("error", self.read(**arguments))
        first = self.read(cursor="start")
        version = first["next_cursor"].partition(":")[0]
        for offset in (1, 999999, -1):
            self.assertIn("error", self.read(cursor=f"{version}:{offset}"))
        (self.root / "长行.txt").write_bytes(b"")
        empty = self.read(cursor="start")
        self.assertEqual(empty["content"], "")
        self.assertEqual(empty["end_byte_offset"], 0)
        self.assertFalse(empty["truncated"])
        self.assertIsNone(empty["next_cursor"])
        with (self.root / "长行.txt").open("wb") as handle:
            handle.truncate(MAX_READ + 1)
        self.assertIn("8 MiB scan limit", self.read(cursor="start")["error"])

    def test_actual_model_loop_can_continue_byte_pages_without_writes(self):
        source = "中文🙂" * 40
        (self.root / "长行.txt").write_text(source, encoding="utf-8")
        observed, captured = [], []
        def read_call(identity, cursor):
            return {"role": "assistant", "content": None, "tool_calls": [{"id": identity, "type": "function",
                "function": {"name": "read_file", "arguments": json.dumps({"path": "长行.txt", "cursor": cursor})}}]}
        def second(payload):
            page = json.loads(payload["messages"][-1]["content"])
            observed.append(page["content"])
            return read_call("second", page["next_cursor"])
        def finished(payload):
            page = json.loads(payload["messages"][-1]["content"])
            observed.append(page["content"])
            self.assertIsNone(page["next_cursor"])
            return {"role": "assistant", "content": "Done"}
        with replies([read_call("first", "start"), second, finished], captured) as url:
            cfg = replace(self.config, base_url=url, read_only=True, max_steps=3)
            with closing(Tools(cfg, self.approve)) as tools:
                _, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Inspect the long line")
        self.assertTrue(done)
        self.assertEqual("".join(observed), source)
        self.assertEqual(len(captured), 3)
        self.approve.assert_not_called()

    def test_request_uses_compact_utf8_and_counts_the_exact_network_bytes(self):
        task = "中文🙂" * 1000
        history = [{"role": "user", "content": task}]
        expected = request_body(self.config, history, [])
        self.assertIn(task.encode(), expected)
        self.assertEqual(json.loads(expected), request_payload(self.config, history, []))
        escaped = json.dumps(request_payload(self.config, history, []), separators=(",", ":")).encode()
        self.assertLess(len(expected), len(escaped) / 2)
        config = replace(self.config, max_context_bytes=len(expected))
        self.assertTrue(prepare_context(config, history, [])[1]["within_budget"])
        captured = []
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                captured.append(self.rfile.read(int(self.headers["Content-Length"])))
                body = b'{"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"Done"}}]}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        thread.start()
        try:
            provider = Provider(replace(config, base_url=f"http://127.0.0.1:{server.server_port}/v1"))
            provider.complete(history, [])
            self.assertEqual(captured, [expected])
            self.assertEqual(provider.measurements.report()["request_bytes"], len(expected))
            too_small = Provider(replace(provider.config, max_context_bytes=len(expected) - 1))
            too_small.opener = Mock()
            with self.assertRaisesRegex(ProviderError, "budget"):
                too_small.complete(history, [])
            too_small.opener.open.assert_not_called()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)

    def test_unpaired_surrogates_fail_before_network_without_echoing_text(self):
        provider = Provider(self.config)
        provider.opener = Mock()
        with self.assertRaises(ProviderError) as caught:
            provider.complete([{"role": "user", "content": "private text\ud800"}], [])
        self.assertNotIn("private text", str(caught.exception))
        provider.opener.open.assert_not_called()
        self.assertEqual(provider.measurements.report()["attempts"], 0)
        self.assertEqual(caught.exception.code, "invalid_request")


if __name__ == "__main__":
    unittest.main()
