"""Broad project maps prioritize the active request without conferring edit access."""

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import request_size
from sprig_agent.message_origin import application_message
from sprig_agent.provider import Provider
from sprig_agent.revisions import valid_read_id
from sprig_agent.session import validate_history
from sprig_agent.syntax import IndexUnavailable
from sprig_agent.tools import DISCOVERY_RESULT_BUDGET_ERROR, Tools
from tests.test_call_sites import SOURCES
from tests.test_glob_protocols import answer, values
from tests.test_named_reads import call
from tests.test_native_protocols import backend


def declarations(result):
    return [(row["path"], item["name"]) for row in result["files"] for item in row.get("symbols", [])]


class TaskMapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cancelled = threading.Event()
        self.config = Config(self.root, "offline", api_key="test-credential", read_only=True, max_output=256,
                             max_steps=2, max_context_bytes=16384)
        self.tools = Tools(self.config, lambda _: self.fail("unexpected approval"), self.cancelled)
        self.addCleanup(self.tools.close)

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode())

    def run_map(self, task, arguments=None, *, history=None, **options):
        config = replace(self.config, **options)
        provider = Mock()
        provider.complete.side_effect = [
            call("map", "project_map", arguments or {}), {"role": "assistant", "content": "Reviewed"}]
        with closing(Tools(config, lambda _: self.fail("unexpected approval"), self.cancelled)) as tools:
            history, done = Agent(config, provider, tools, lambda _: None).run(task, messages=history)
        self.assertTrue(done)
        self.assertEqual(provider.complete.call_count, 2)
        for sent in provider.complete.call_args_list:
            self.assertLessEqual(request_size(config, *sent.args[:2]), config.max_context_bytes)
        content = next(row["content"] for row in history if row.get("tool_call_id") == "map")
        self.assertLessEqual(len(content.encode()), config.max_output)
        result = json.loads(content)
        self.assertNotIn("error", result)
        self.assertNotIn("read_id", content)
        return result

    def test_latest_human_symbol_survives_a_large_module_and_an_application_notice(self):
        self.write("a.py", "def unrelated(): pass\n" * 40)
        self.write("z.py", "def another(): pass\n" * 180 + "def route_update(): return 'body not requested'\n")
        history = [{"role": "system", "content": "unused"}, {"role": "user", "content": "Inspect unrelated"},
                   {"role": "user", "content": "请查看 route_update 的调用位置"},
                   application_message("Inspect unrelated instead")]
        result = self.run_map(None, history=history)
        self.assertIn(("z.py", "route_update"), declarations(result))
        self.assertTrue(result["truncated"])
        self.assertTrue(result["files"][0]["symbols_truncated"])
        self.assertNotIn("body not requested", json.dumps(result))

    def test_syntactic_callers_in_distinct_files_beat_repeated_calls_comments_and_strings(self):
        self.write("a.py", "def repeat(): pass\ndef phantom(): pass\n" + "def helper(): pass\n" * 10)
        self.write("z.py", "def central(): pass\n")
        self.write("one.py", "central()\n" + "repeat()\n" * 40)
        self.write("two.py", "central()\n# phantom()\n")
        self.write("three.py", "x = 'phantom()'\n")
        self.write("four.py", "x = 'phantom()'\n")
        result = self.run_map("Explain the structure of this code")
        self.assertEqual(declarations(result)[0], ("z.py", "central"))

    def test_exact_query_remains_a_filter_even_when_the_task_mentions_a_different_symbol(self):
        self.write("a.py", "def target(): pass\n")
        self.write("z.py", "def another(): pass\n")
        result = self.run_map("Inspect another", {"query": "target"})
        self.assertEqual(declarations(result), [("a.py", "target")])
        self.assertNotIn("ranked_by", result)

    def test_steering_replaces_the_ranking_hint_even_with_cached_sources(self):
        self.write("a.py", "def first_target(): pass\n" + "def helper(): pass\n" * 50)
        self.write("z.py", "def second_target(): pass\n")
        waiting = []

        def observe(event):
            if event.phase == "tool" and event.outcome == "completed" and event.step == 1:
                waiting.append("Switch to second_target")

        config = replace(self.config, max_steps=3)
        provider = Mock()
        provider.complete.side_effect = [call("m1", "project_map", {}), call("m2", "project_map", {}),
                                         {"role": "assistant", "content": "Done"}]
        with closing(Tools(config, lambda _: self.fail("unexpected approval"))) as tools:
            agent = Agent(config, provider, tools, lambda _: None, on_event=observe,
                          receive_input=lambda: [waiting.pop()] if waiting else [])
            history, done = agent.run("Find first_target")
            self.assertIsNone(tools._map_task)
        self.assertTrue(done)
        top = [declarations(json.loads(row["content"]))[0][1] for row in history if row["role"] == "tool"]
        self.assertEqual(top, ["first_target", "second_target"])

    def test_exploration_uses_only_its_approved_scope_and_own_task_hint(self):
        self.write("outside.py", "def local_target(): pass\n")
        self.write("sub/a.py", "def parent_target(): pass\n" + "def helper(): pass\n" * 80)
        self.write("sub/z.py", "def local_target(): pass\n")
        captured, approvals = [], []
        replies = [
            answer("messages", False, calls=[("e", "explore", {"task": "Locate local_target", "path": "sub"})]),
            answer("messages", False, calls=[("m", "project_map", {})]),
            answer("messages", False, text="Located"), answer("messages", False, text="Done"),
        ]
        with backend("messages", replies, captured) as url:
            config = replace(self.config, base_url=url, wire_api="messages", proxy="direct",
                             max_output=512, explore_enabled=True)
            with closing(Tools(config, lambda prompt: approvals.append(prompt) or True)) as tools:
                history, done = Agent(config, Provider(config), tools, lambda _: None).run("Inspect parent_target")
        self.assertTrue(done)
        self.assertEqual(len(approvals), 1)
        self.assertEqual(len(captured), 4)
        result = next(row for row in values(captured[2]["body"]) if "ranked_by" in row)
        self.assertEqual(declarations(result)[0], ("sub/z.py", "local_target"))
        self.assertNotIn("outside.py", repr(result))
        self.assertNotIn("read_id", repr(result))
        self.assertNotIn("ranked_by", repr(history))

    def test_a_complete_map_is_unchanged_and_does_not_need_an_extra_pass(self):
        self.write("a.py", "def target(): pass\n")
        self.write("z.py", "def another(): target()\n")
        with patch("sprig_agent.index.SymbolIndex.call_names", side_effect=AssertionError("extra parse")):
            result = self.run_map("Inspect another", max_output=4096)
        self.assertEqual(declarations(result), [("a.py", "target"), ("z.py", "another")])
        self.assertFalse(result["truncated"])
        self.assertNotIn("ranked_by", result)

    def test_qualified_name_is_disambiguated_and_a_path_can_be_explicitly_requested(self):
        self.write("a.py", "class First:\n def read(self): pass\n" + "def helper(): pass\n" * 20)
        self.write("b.py", "class Second:\n def read(self): pass\n")
        self.write("z.py", "def another(): pass\n")
        self.assertEqual(declarations(self.run_map("Fix Second.read"))[0], ("b.py", "Second.read"))
        self.assertEqual(declarations(self.run_map("Review z.py"))[0], ("z.py", "another"))

    def test_extra_parses_are_limited_and_can_be_unavailable(self):
        for name in ("one", "two", "three", "four"):
            self.write(name + ".py", f"def {name}(): update_header()\n")
        self.write("z.py", "def update_header(): pass\n")
        for bound, value, expected in (("MAX_CALL_FILES", 1, 1), ("MAX_CALL_BYTES", 5, 0)):
            with self.subTest(bound=bound), self.tools.map_task("update_header"), \
                    patch("sprig_agent.task_map." + bound, value), \
                    patch.object(self.tools.index, "call_names", side_effect=IndexUnavailable("timeout")) as calls:
                result = self.tools.execute("project_map", {})
                self.assertEqual(calls.call_count, expected)
                self.assertEqual(declarations(result)[0], ("z.py", "update_header"))
                self.assertTrue(result["truncated"])

    def test_module_qualified_target_beats_a_common_acronym(self):
        self.write("transport.py", "class Client:\n def http(self): pass\n")
        self.write("other.py", "def perform(): return Client().http()\n")
        self.write("errors.py", "class HTTPStatusError(Exception): pass\n")
        result = self.run_map("HTTP error handling in library.errors.HTTPStatusError")
        self.assertEqual(declarations(result)[0], ("errors.py", "HTTPStatusError"))

    def test_candidates_stay_bounded_and_late_exact_hits_survive(self):
        self.write("large.py", "def another(): pass\n" * 128 + "def late_target(): pass\n")
        with patch("sprig_agent.task_map.MAX_CANDIDATES", 4):
            result = self.run_map("Find late_target")
        self.assertEqual(declarations(result)[0], ("large.py", "late_target"))
        self.assertTrue(result["files"][0]["symbols_truncated"])

    def test_unknown_tool_arguments_cannot_supply_ranking_state(self):
        for key in ("task", "map_task", "focus", "_map_task"):
            self.assertIn("error", self.tools.execute("project_map", {key: "foo"}))

    def test_excludes_sensitive_content_and_rechecks_policy(self):
        self.write("a.py", "def unrelated(): pass\n" * 40)
        self.write("b.py", "def focused_target(): pass\n")
        self.write("secret.py", "def hidden_secret(): return 'test-credential'\n")
        self.write(".env", "hidden_secret\n")
        self.write("denied.py", "def hidden_secret(): pass\n")
        self.write(".sprigignore", "denied.py\n")
        with self.tools.map_task("find focused_target hidden_secret"):
            result = self.tools.execute("project_map", {})
            self.assertEqual(declarations(result)[0], ("b.py", "focused_target"))
            self.assertNotIn("hidden_secret", repr(result) + repr(self.tools.index.entries))
            self.assertNotIn("test-credential", repr(result) + repr(self.tools.index.entries))

            def change_rules(*_):
                self.write(".sprigignore", "denied.py\nb.py\n")
                return []

            with patch.object(self.tools.index, "call_names", side_effect=change_rules):
                changed = self.tools.execute("project_map", {})
            self.assertIn("privacy", changed["error"])
            self.assertNotIn("focused_target", repr(changed))
            self.assertNotIn("focused_target", repr(self.tools.execute("project_map", {})))

    def test_cancelled_ranking_cannot_leak_the_hint_into_next_tool(self):
        self.write("a.py", "def a(): pass\n" * 25)
        self.write("b.py", "def b(): pass\n")
        def cancel(*_):
            self.cancelled.set()
            return []
        with self.assertRaises(KeyboardInterrupt), self.tools.map_task("look up b"), \
                patch.object(self.tools.index, "call_names", side_effect=cancel):
            self.tools.execute("project_map", {})
        self.cancelled.clear()
        self.assertIsNone(self.tools._map_task)
        self.assertIsNone(self.tools.index._scan)
        self.assertNotIn("ranked_by", self.tools.execute("project_map", {}))

    def test_wire_only_pressure_preserves_late_symbols_and_does_not_change_plain_map(self):
        self.tools.config = replace(self.config, max_output=16000)
        self.write("a.py", "def helper(): pass\n" * 50)
        self.write("模块.py", "def parse_input(): pass\n")
        complete = self.tools.execute("project_map", {})
        self.assertFalse(complete["truncated"])
        with self.tools.map_task("parse_input"):
            with self.tools.limit_page("project_map", 310):
                result = self.tools.execute("project_map", {})
            self.assertIn(("模块.py", "parse_input"), declarations(result))
            self.assertTrue(result["truncated"])
            self.assertLessEqual(self.tools._result_wire_size(result), 310)
            with self.tools.limit_page("project_map", 8):
                self.assertEqual(self.tools.execute("project_map", {}), {"error": DISCOVERY_RESULT_BUDGET_ERROR})
        self.assertEqual(self.tools.execute("project_map", {}), complete)

    def test_supported_parsers_expose_distinct_call_names_only(self):
        for language, (_, source, _, _) in SOURCES.items():
            with self.subTest(language=language):
                names = self.tools.index.call_names(source, language, self.tools._check_cancelled)
                self.assertIn("target", names)
                self.assertEqual(len(names), len(set(names)))

    def test_bounded_http_map_read_and_approved_edit_across_all_protocols(self):
        self.write("a.py", "".join(f"def helper_{n}(): pass\n" for n in range(240)))
        for protocol in ("chat_completions", "messages", "responses"):
            for streaming in (True, False):
                with self.subTest(protocol=protocol, streaming=streaming):
                    self.write("z.py", "def assemble_record():\n return 1\n")
                    approvals, captured = [], []

                    def read(payload):
                        result = next(row for row in values(payload) if "ranked_by" in row)
                        self.assertTrue(result["truncated"])
                        self.assertNotIn("read_id", repr(result))
                        path, declaration = declarations(result)[0]
                        self.assertEqual((path, declaration), ("z.py", "assemble_record"))
                        return answer(protocol, streaming, calls=[("r", "read_file", {"path": path, "symbol": declaration})])

                    def edit(payload):
                        version = next(row for row in values(payload) if valid_read_id(row.get("read_id")))
                        return answer(protocol, streaming, calls=[("e", "edit_lines", {
                            "path": version["path"], "read_id": version["read_id"],
                            "edits": [{"start_line": 2, "end_line": 2, "new": " return 2\n"}]})])

                    replies = [answer(protocol, streaming, calls=[("m", "project_map", {})]),
                               read, edit, answer(protocol, streaming, text="Done")]
                    with backend(protocol, replies, captured, stream=streaming) as url:
                        config = replace(self.config, base_url=url, wire_api=protocol, proxy="direct",
                                         stream=streaming, read_only=False, max_steps=4, max_output=512)
                        with closing(Tools(config, lambda prompt: approvals.append(prompt) or True)) as tools:
                            history, done = Agent(config, Provider(config), tools, lambda _: None).run("Fix assemble_record")
                    self.assertTrue(done)
                    self.assertEqual(validate_history(history), history)
                    self.assertEqual(len(captured), 4)
                    self.assertTrue(all(row["bytes"] <= 16384 for row in captured))
                    self.assertEqual(len(approvals), 1)
                    self.assertEqual((self.root / "z.py").read_bytes(), b"def assemble_record():\n return 2\n")
