"""Rejected edits give bounded navigation hints without weakening exact writes."""

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.edit_match import failure_details, line_number
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import MAX_FILE, Tools


class EditMatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = Config(self.root, "fixture", max_output=1024)
        self.prompts = []
        self.tools = Tools(self.config, lambda text: self.prompts.append(text) or True)
        self.addCleanup(self.tools.close)
        self.path = self.root / "source.py"

    def edit(self, **values):
        return self.tools.execute("edit_file", {"path": "source.py", **values})

    def test_missing_late_block_returns_a_read_page_that_recovers_the_exact_edit(self):
        original = "# padding\r\n" * 1800 + "def target():\r\n    return 1\r\n"
        self.path.write_bytes(original.encode())
        first = self.tools.read_file("source.py")
        self.assertTrue(first["truncated"])
        self.assertNotIn("def target", first["content"])
        failed = self.edit(old="def target():\n  return 1\n", new="def target():\n  return 2\n")
        detail = failed["edit_failure"]
        self.assertEqual(detail["reason"], "not_found")
        self.assertEqual(detail["index"], 1)
        page = detail["read_suggestions"][0]
        self.assertEqual(page["offset"], 1799)
        self.assertIs(page["line_numbers"], False)
        actual = self.tools.read_file("source.py", **page)
        self.assertIn("def target():\r\n    return 1\r\n", actual["content"])
        self.assertEqual(self.path.read_bytes(), original.encode())
        self.assertFalse(self.prompts)
        self.assertIn("error", self.tools.change_action("undo"))
        self.assertTrue(self.edit(old="    return 1\r\n", new="    return 2\r\n")["changed"])
        self.assertEqual(self.path.read_bytes(), original.replace("return 1", "return 2").encode())
        self.assertEqual(len(self.prompts), 1)

    def test_ambiguous_and_overlapping_occurrences_stay_rejected(self):
        self.path.write_bytes(b"aaa\r\n\r\naa\r")
        failed = self.edit(old="aa", new="x")
        detail = failed["edit_failure"]
        self.assertEqual(detail["reason"], "ambiguous")
        self.assertEqual(detail["exact_matches_min"], 2)
        self.assertEqual(self.path.read_bytes(), b"aaa\r\n\r\naa\r")
        self.assertFalse(self.prompts)
        self.assertEqual([line_number("a\r\nb\rc\nd", value) for value in (0, 2, 3, 5, 7)], [1, 1, 2, 3, 4])

    def test_newline_only_differences_are_diagnosed_but_never_applied(self):
        self.path.write_bytes(b"header\r\nvalue\rend\r\nheader\nvalue\nend\n")
        failed = self.edit(old="header\nvalue\nend\r", new="changed")
        detail = failed["edit_failure"]
        self.assertEqual(detail["reason"], "line_endings_mismatch")
        self.assertEqual(detail["exact_matches_min"], 0)
        self.assertEqual(detail["normalized_matches_min"], 2)
        self.assertFalse(failed["changed"])
        self.assertFalse(self.prompts)

    def test_later_failed_chunk_invalidates_all_chunks_and_identifies_its_index(self):
        self.path.write_bytes(b"alpha\nomega\n")
        failed = self.edit(edits=[{"old": "alpha", "new": "start"}, {"old": "not present", "new": "end"}])
        self.assertEqual(failed["edit_failure"]["index"], 2)
        self.assertEqual(self.path.read_bytes(), b"alpha\nomega\n")
        self.assertFalse(self.prompts)

    def test_navigation_metadata_is_bounded_and_does_not_export_source_or_old_text(self):
        self.path.write_bytes(("sensitive_source_marker\n" * 10000).encode())
        failed = self.edit(old=" sensitive_source_marker ", new="change")
        detail = failed["edit_failure"]
        self.assertEqual(len(detail["read_suggestions"]), 3)
        self.assertTrue(detail["suggestions_truncated"])
        self.assertLessEqual(len(json.dumps(failed).encode()), self.config.max_output)
        self.assertNotIn("sensitive_source_marker", json.dumps(failed))
        # A full-size physical line does not become a diagnostic source excerpt.
        self.path.write_bytes(b"x" * MAX_FILE)
        failed = self.edit(old="z" * MAX_FILE, new="x")
        self.assertLessEqual(len(json.dumps(failed).encode()), self.config.max_output)

    def test_private_binary_excluded_and_read_only_files_are_rejected_before_hints(self):
        for body in (b"-----BEGIN " + b"PRIVATE KEY-----\nprivate\n", b"\0binary"):
            self.path.write_bytes(body)
            self.assertNotIn("edit_failure", self.edit(old="missing", new="change"))
        self.assertNotIn("edit_failure", self.tools.execute("edit_file", {"path": ".env", "old": "x", "new": "y"}))
        readonly = Tools(Config(self.root, "fixture", read_only=True), lambda _: self.fail("read-only approval"))
        try:
            self.assertNotIn("edit_failure", readonly.execute("edit_file", {"path": "source.py", "old": "missing", "new": "change"}))
        finally:
            readonly.close()
        self.assertFalse(self.prompts)

    def test_cancellation_during_hint_scan_leaves_workspace_and_history_unchanged(self):
        self.path.write_bytes(b"row\n" * 10000)
        calls = 0
        def cancelled():
            nonlocal calls
            calls += 1
            if calls == 12:
                raise KeyboardInterrupt
        with patch.object(self.tools, "_check_cancelled", side_effect=cancelled), self.assertRaises(KeyboardInterrupt):
            self.edit(old="missing", new="change")
        self.assertEqual(self.path.read_bytes(), b"row\n" * 10000)
        self.assertFalse(self.prompts)
        self.assertIn("error", self.tools.change_action("undo"))

    def test_late_aligned_lines_outrank_early_isolated_boilerplate(self):
        body = "if ready:\r\n    discard()\r\n    return\r\n\r\n" * 250
        tail = "if ready:\r\n    commit(data)\r\n    return\r\n"
        self.path.write_bytes((body + tail).encode())
        failed = self.edit(old="if ready:\n  commit(data)\n  return\n", new="stop")
        failure = failed["edit_failure"]
        self.assertEqual(failure["reason"], "not_found")
        self.assertTrue(failure["suggestions_truncated"])
        page = failure["read_suggestions"][0]
        self.assertEqual(page["offset"], 999)
        self.assertIn(tail, self.tools.read_file("source.py", **page)["content"])
        self.assertNotIn("commit", json.dumps(failed))
        self.assertFalse(self.prompts)
        self.assertEqual(self.path.read_bytes(), (body + tail).encode())

    def test_anchors_after_repeated_prefix_disambiguate_short_candidates(self):
        first = "def handle():\n    check()\n    if ok:\n"
        file = (first + "        skip()\n\n") * 20 + first + "        publish(value)\n"
        old = first + "    publish(value)\n"
        failure = failure_details(file, old, 1, (), lambda: None)
        best = failure["read_suggestions"][0]
        self.assertEqual(best, {"offset": 99, "limit": 9, "line_numbers": False})
        self.assertEqual(len(failure["read_suggestions"]), 3)
        self.assertTrue(failure["suggestions_truncated"])

    def test_navigation_uses_complete_physical_lines_and_normalized_page_stays_first(self):
        old = "run\n  one\n  two\n"
        before = "run\r one\r two\r" * 12 + "run\r  one\r  two\r"
        failure = failure_details(before, old, 1, (), lambda: None)
        self.assertEqual(failure["reason"], "line_endings_mismatch")
        self.assertEqual(failure["normalized_matches_min"], 1)
        self.assertEqual(failure["read_suggestions"][0]["offset"], 35)
        self.assertEqual(len({page["offset"] for page in failure["read_suggestions"]}), 3)
        self.assertTrue(failure["suggestions_truncated"])

    def test_late_old_anchor_is_in_the_suggested_page(self):
        old = "\n" * 62 + "    useful_target\n"
        before = "pass\n" * 100 + "\tuseful_target\n"
        page, = failure_details(before, old, 1, (), lambda: None)["read_suggestions"]
        self.assertLessEqual(page["offset"], 101)
        self.assertGreater(page["offset"] + page["limit"], 101)
        self.assertLessEqual(page["limit"], 50)

    def test_page_ties_use_match_lengths_then_source_order(self):
        old = "A\n    publish(message)\n    return\n"
        before = "A\n-\nreturn\n" + "-\n" * 50 + ("A\n publish(message)\n-\n" * 3)
        failure = failure_details(before, old, 1, (), lambda: None)
        self.assertEqual([p["offset"] for p in failure["read_suggestions"]], [52, 55, 58])
        self.assertTrue(failure["suggestions_truncated"])

    def test_cancel_after_enough_early_matches_can_still_stop_ranking(self):
        checks = 0

        def cancel():
            nonlocal checks
            checks += 1
            if checks == 200:
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            failure_details("ready\nwait\n" * 500, "ready\nstop\n", 1, (), cancel)

    def test_empty_old_and_long_old_anchor_scan_have_fixed_limits(self):
        detail = failure_details("current", "", 1, (), lambda: None)
        self.assertEqual(detail["reason"], "empty_old")
        self.assertFalse(detail["read_suggestions"])
        old = ("x" * 257 + "\n") * 64 + "late_anchor"
        detail = failure_details("late_anchor\n", old, 1, (), lambda: None)
        self.assertFalse(detail["read_suggestions"])

    def test_short_misspelling_locates_only_a_page_without_relaxing_an_edit(self):
        for miss in ("respnosive", "reponsive", "responsivee", "responsibe", "responsivE"):
            with self.subTest(miss=miss):
                self.path.write_bytes(b"# line\r" * 900 + b"    return responsive(data)\r\n")
                result = self.edit(old=f"    return {miss}(data)", new="    return final(data)")
                detail = result["edit_failure"]
                self.assertEqual(detail["reason"], "not_found")
                self.assertEqual(detail["read_suggestions"],
                                 [{"offset": 899, "limit": 5, "line_numbers": False}])
                self.assertTrue(detail["approximate_location"])
                self.assertNotIn("data", json.dumps(result))
                self.assertFalse(result["changed"])
                self.assertFalse(self.prompts)
                self.assertTrue(self.path.read_bytes().endswith(b"    return responsive(data)\r\n"))
        self.assertTrue(self.edit(old="    return responsive(data)", new="    return final(data)")["changed"])
        self.assertEqual(len(self.prompts), 1)

    def test_short_block_prefers_one_near_line_over_repeated_isolated_exact_lines(self):
        prefix = "if ok:\n    skip()\n    return\n" * 250
        self.path.write_text(prefix + "if ok:\n    保存结果到数据库(文档)\n    return\n", encoding="utf-8")
        result = self.edit(old="if ok:\n    保存结果到数库(文档)\n    return\n", new="pass")
        failure = result["edit_failure"]
        self.assertEqual(failure["read_suggestions"][0]["offset"], 749)
        self.assertLessEqual(len(failure["read_suggestions"]), 3)
        self.assertTrue(failure["suggestions_truncated"])
        self.assertNotIn("文档", json.dumps(failure, ensure_ascii=False))
        self.assertFalse(self.prompts)

    def test_no_typo_hints_for_unrelated_lines_or_exact_normalized_matches(self):
        for current, old in (("if x:", "if y:"), ("nothing similar", "return output"),
                             ("x" * 260, "x" * 259 + "y"), ("value\r\n", "value\n")):
            detail = failure_details(current, old, 1, (), lambda: None)
            self.assertNotIn("approximate_location", detail)

    def test_exact_whitespace_alignment_even_after_many_near_matches_wins(self):
        body = "return counnt\r\n" * 500 + "    return count\r\n"
        detail = failure_details(body, "\treturn count\n", 1, (), lambda: None)
        self.assertNotIn("approximate_location", detail)
        self.assertEqual([p["offset"] for p in detail["read_suggestions"]], [499])

    def test_near_matching_is_bounded_and_cancellable_while_searching_for_better_pages(self):
        body = "return counnt\n" * 30000
        detail = failure_details(body, "return count\n", 1, (), lambda: None)
        self.assertTrue(detail["suggestions_truncated"])
        self.assertEqual([p["offset"] for p in detail["read_suggestions"]], [1, 2, 3])
        calls = 0

        def stop():
            nonlocal calls
            calls += 1
            if calls == 800:
                raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            failure_details(body, "return count\n", 1, (), stop)

    def test_new_text_observation_is_not_evidence_of_success(self):
        body = "header\r\nupdated_value\n" * 4
        self.path.write_bytes(body.encode())
        failed = self.edit(edits=[{"old": "old_value", "new": "updated_value"}])
        self.assertEqual(failed["edit_failure"]["replacement_present"], {"line": 2, "matches_min": 2})
        self.assertNotIn("updated_value", json.dumps(failed))
        self.assertFalse(failed["changed"])
        self.assertFalse(self.prompts)
        self.assertEqual(self.path.read_bytes(), body.encode())
        for old, new in (("old", ""), ("old", "value"), ("header", "updated_value"),
                         ("old", "header\nupdated_value")):
            self.assertNotIn("replacement_present", self.edit(old=old, new=new)["edit_failure"])

    def test_optional_location_diagnostics_need_permission_privacy_and_budget(self):
        self.path.write_bytes(b"unrelated_marker\nreturn processed(value)\n")
        for args in ({"disabled_tools": ("read_file",)}, {"api_key": "unrelated_marker"}, {"max_output": 256}):
            with self.subTest(fields=list(args)), closing(Tools(Config(self.root, "fixture", **args), self.fail)) as tools:
                result = tools.execute("edit_file", {"path": "source.py", "old": "return processad(value)",
                                                      "new": "return processed(value)"})
                self.assertFalse(result["changed"])
                self.assertEqual(result["edit_failure"]["reason"], "not_found")
                self.assertNotIn("read_suggestions", result["edit_failure"])
                self.assertNotIn("replacement_present", result["edit_failure"])
                self.assertLessEqual(len(json.dumps(result).encode()), tools.config.max_output)

    def test_actual_http_agent_uses_hints_then_keeps_fresh_approval_and_acceptance(self):
        original = "# padding\n" * 1800 + "def target():\n    return 1\n"
        self.path.write_bytes(original.encode())
        requests, errors = [], []
        outer = self
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                try:
                    data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    requests.append(data)
                    number = len(requests)
                    if number == 1:
                        tool, values = "edit_file", {"path": "source.py", "old": "def target():\n  return 1\n", "new": "ignored"}
                    elif number == 2:
                        failed = json.loads(data["messages"][-1]["content"])
                        tool, values = "read_file", {"path": "source.py", **failed["edit_failure"]["read_suggestions"][0]}
                    elif number == 3:
                        page = json.loads(data["messages"][-1]["content"])
                        outer.assertIn("    return 1\n", page["content"])
                        tool, values = "edit_file", {"path": "source.py", "old": "    return 1\n", "new": "    return 2\n"}
                    else:
                        tool, values = None, None
                    message = {"role": "assistant", "content": "Finished" if tool is None else None}
                    if tool:
                        message["tool_calls"] = [{"id": "call_" + str(number), "type": "function", "function": {
                            "name": tool, "arguments": json.dumps(values)}}]
                    body = json.dumps({"choices": [{"finish_reason": "tool_calls" if tool else "stop", "message": message}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except Exception as error:
                    errors.append(type(error).__name__)
                    self.send_error(500)
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        thread.start()
        config = Config(self.root, "fixture", base_url=f"http://127.0.0.1:{server.server_port}/v1", max_steps=5,
                        api_key="fixture-private-marker", max_output=1024, checks=((sys.executable, "-I", "-B", "-c",
                            "from pathlib import Path; assert '    return 2\\n' in Path('source.py').read_text()"),))
        tools = Tools(config, lambda text: self.prompts.append(text) or True)
        try:
            history, completed = Agent(config, Provider(config), tools, lambda _: None).run("Update the return value.")
        finally:
            tools.close()
            server.shutdown()
            server.server_close()
            thread.join(5)
        self.assertFalse(errors)
        self.assertTrue(completed)
        self.assertEqual(len(requests), 4)
        self.assertEqual(len(self.prompts), 2)
        self.assertTrue(self.prompts[0].startswith("WRITE"))
        self.assertTrue(self.prompts[1].startswith("RUN"))
        self.assertEqual(self.path.read_bytes(), original.replace("return 1", "return 2").encode())
        validate_history(history)
        self.assertNotIn("fixture-private-marker", json.dumps(history))


if __name__ == "__main__":
    unittest.main()
