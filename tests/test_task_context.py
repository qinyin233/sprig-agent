"""Task maps travel as temporary data only after a trusted opt-in."""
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
from sprig_agent.message_origin import application_message, application_origin
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.task_context import _NOTICE, current_request
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_named_reads import call
from tests.test_native_protocols import backend
from tests.test_task_map import declarations


DONE = {"role": "assistant", "content": "Done"}


def maps(messages):
    return [row for row in messages if isinstance(row.get("content"), str) and row["content"].startswith(_NOTICE)]


def locations(messages):
    row, = maps(messages)
    assert application_origin(row)
    return declarations(json.loads(row["content"].removeprefix(_NOTICE)))


class TaskContextTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.config = Config(self.root, "fixture", task_map_bytes=2048, max_steps=4, max_context_bytes=16384)
        self.approval = Mock(return_value=False)
        (self.root / "library.py").write_bytes(b"class Library:\n    def fetch(self): return 'private literal'\n")
        (self.root / "other.py").write_bytes(b"def alternate_path(): pass\n")

    def submit(self, task, *, history=None, **options):
        config = replace(self.config, **options)
        provider = Mock()
        provider.complete.return_value = DONE
        with closing(Tools(config, self.approval)) as tools:
            with patch.object(tools, "project_map", wraps=tools.project_map) as scanned:
                agent = Agent(config, provider, tools, lambda _: None)
                result, ok = agent.run(task, messages=history)
                work = agent.runtime_snapshot()["work"]
                self.assertEqual(work["inspection_calls"], 0)
                self.assertEqual(work["prepared_task_maps"], len(maps(provider.complete.call_args.args[0])))
                self.assertLessEqual(work["prepared_task_map_bytes"], config.task_map_bytes)
            self.assertFalse(tools.read_versions.snapshot())
            self.assertIsNone(tools._map_task)
        self.assertTrue(ok)
        self.assertEqual(validate_history(result), result)
        self.assertFalse(maps(result))
        self.approval.assert_not_called()
        self.assertEqual(provider.complete.call_count, 1)
        return provider.complete.call_args.args, scanned.call_count

    def test_default_disabled_and_incompatible_tools_do_not_even_scan(self):
        for options in ({"task_map_bytes": 0}, {"disabled_tools": ("project_map",)},
                        {"disabled_tools": ("read_file",)}, {"disabled_tools": ("list_files",)}):
            with self.subTest(options=options):
                (sent, _), scanned = self.submit("Find Library.fetch", **options)
                self.assertFalse(scanned)
                self.assertFalse(maps(sent))
        for value in (1, 511, -1, True, 512.0, 16385, "1024"):
            with self.assertRaisesRegex(ValueError, "task-map-bytes"):
                replace(self.config, task_map_bytes=value)
        self.assertNotIn("task_map_bytes", Config(self.root, "fixture").binding())
        self.assertEqual(self.config.binding()["task_map_bytes"], 2048)

    def test_read_only_locations_are_narrow_and_never_saved_or_granted_versions(self):
        (messages, _), scanned = self.submit("找到 Library.fetch 的实现", read_only=True)
        self.assertEqual(scanned, 1)
        rows = locations(messages)
        self.assertIn(("library.py", "Library.fetch"), rows)
        self.assertEqual(messages[-1]["content"], "找到 Library.fetch 的实现")
        self.assertFalse(any(path != "library.py" for path, _ in rows))
        self.assertFalse(maps(messages[:1]))
        for hidden in ("private literal", "read_id", "sha256", "alternate_path", "other.py"):
            self.assertNotIn(hidden, repr(maps(messages)))
        (sent, _), _ = self.submit("explain nothing_related")
        self.assertFalse(maps(sent))

    def test_compound_identifiers_match_shared_code_and_task_words_but_not_a_generic_word(self):
        (self.root / "pages.py").write_text(
            "class MissingPage(Exception): pass\nclass MissingEntry(Exception): pass\nclass UnrelatedPage: pass\n")
        (messages, _), _ = self.submit("Implement MissingSection consistently for pages and sections")
        self.assertEqual(locations(messages), [("pages.py", "MissingPage")])

    def test_sensitive_files_ignored_paths_and_changed_rules_cannot_be_published(self):
        (self.root / ".sprigignore").write_bytes(b"other.py\n")
        (self.root / "hidden.py").write_bytes(b"def hidden_entry(): return 'sensitive-fixture'\n")
        (self.root / "sensitive-fixture.py").write_bytes(b"def hidden_path(): pass\n")
        (self.root / ".env").write_bytes(b"def hidden_entry(): pass\n")
        task = "Find hidden_entry hidden_path alternate_path Library.fetch"
        (sent, _), _ = self.submit(task, api_key="sensitive-fixture")
        payload = maps(sent)[0]["content"]
        for hidden in ("hidden_entry", "hidden_path", "other.py", "sensitive-fixture", ".env"):
            self.assertNotIn(hidden, payload)

        def change_rules(*_):
            (self.root / ".sprigignore").write_bytes(b"*.py\n")
            return {}
        with patch("sprig_agent.task_map.TaskMap._callers", side_effect=change_rules):
            (sent, _), scanned = self.submit("Library.fetch")
        self.assertEqual(scanned, 1)
        self.assertFalse(maps(sent))

    def test_fresh_task_and_steering_replace_hints_without_treating_application_data_as_a_request(self):
        pending = []

        def steer(event):
            if event.phase == "tool" and event.outcome == "completed" and event.step == 1:
                pending.append("Use alternate_path instead")

        provider = Mock()
        provider.complete.side_effect = [call("first", "list_files", {}), call("second", "list_files", {}), DONE]
        with closing(Tools(self.config, self.approval)) as tools:
            agent = Agent(self.config, provider, tools, lambda _: None, on_event=steer,
                          receive_input=lambda: [pending.pop()] if pending else [])
            history, done = agent.run("Locate Library.fetch")
        self.assertTrue(done)
        first, second, third = [item.args[0] for item in provider.complete.call_args_list]
        work = agent.runtime_snapshot()["work"]
        self.assertEqual(work["prepared_task_maps"], 2)
        self.assertEqual(work["inspection_calls"], 2)
        self.assertGreater(work["prepared_task_map_bytes"], 0)
        self.assertIn(("library.py", "Library.fetch"), locations(first))
        self.assertEqual(locations(second), [("other.py", "alternate_path")])
        self.assertFalse(maps(third))
        self.assertFalse(maps(history))
        history.append(application_message("Focus Library.fetch"))
        self.assertIsNone(current_request(history, 0, fresh=True))
        self.assertEqual(current_request(history, 0), "Use alternate_path instead")
        (continued, _), scanned = self.submit(None, history=history)
        self.assertFalse(scanned)
        self.assertFalse(maps(continued))

    def test_no_instruction_when_declared_space_or_compaction_headroom_is_too_small(self):
        (plain, schemas), _ = self.submit("Library.fetch", task_map_bytes=0)
        base = request_size(self.config, plain, schemas)
        for settings in ({"max_context_bytes": base + 100},
                         {"compact_context": True, "context_trigger_ratio": (base + 100) / 16384}):
            with self.subTest(options=settings):
                (sent, tools), scanned = self.submit("Library.fetch", **settings)
                self.assertEqual(sent, plain)
                self.assertEqual(tools, schemas)
                self.assertFalse(scanned)
        (sent, schemas), _ = self.submit("Library.fetch", task_map_bytes=512)
        self.assertTrue(maps(sent))
        self.assertLessEqual(request_size(self.config, sent, schemas) - base, 512)

    def test_cancel_during_scan_stops_before_http_and_unwinds_task_state(self):
        cancel = threading.Event()
        provider = Mock()
        with closing(Tools(self.config, self.approval, cancel)) as tools:
            previous_budget = tools._page_wire_budget
            def cancel_ranking(*_):
                cancel.set()
                return {}
            with patch("sprig_agent.task_map.TaskMap._callers", side_effect=cancel_ranking):
                agent = Agent(self.config, provider, tools, lambda _: None, cancel_event=cancel)
                with self.assertRaises(KeyboardInterrupt):
                    agent.run("Find Library.fetch")
            self.assertIsNone(tools._map_task)
            self.assertEqual(tools._page_wire_budget, previous_budget)
            self.approval.assert_not_called()
            provider.complete.assert_not_called()

    def test_actual_three_protocol_first_request_then_versioned_read_and_approved_edit(self):
        path = self.root / "library.py"
        for protocol in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(protocol=protocol, stream=stream):
                    path.write_bytes(b"class Library:\n    def fetch(self): return 0\n")
                    captured = []
                    approve = Mock(return_value=True)

                    def first(payload):
                        text = json.dumps(payload)
                        self.assertIn("library.py", text)
                        self.assertIn("Sprig task map", text)
                        self.assertNotIn("return 0", text)
                        self.assertNotIn("other.py", text)
                        return answer(protocol, stream, calls=[("see", "read_file",
                            {"path": path.name, "symbol": "Library.fetch"})])

                    def edit(payload):
                        self.assertNotIn("Sprig task map", json.dumps(payload))
                        read = next(row for row in values(payload) if row.get("path") == path.name and row.get("read_id"))
                        self.assertIn("return 0", read["content"])
                        approve.assert_not_called()
                        return answer(protocol, stream, calls=[("fix", "edit_lines", {"path": path.name,
                            "read_id": read["read_id"], "edits": [{"start_line": 2, "end_line": 2,
                            "lines": ["    def fetch(self): return 1"]}]})])

                    with backend(protocol, [first, edit, answer(protocol, stream, "Done")],
                                 captured, stream=stream) as url:
                        config = replace(self.config, base_url=url, proxy="direct", wire_api=protocol,
                                         stream=stream, task_map_bytes=512)
                        with closing(Tools(config, approve)) as tools:
                            history, done = Agent(config, Provider(config), tools, lambda _: None).run("Update Library.fetch")
                    self.assertTrue(done)
                    self.assertFalse(maps(history))
                    self.assertEqual(path.read_bytes(), b"class Library:\n    def fetch(self): return 1\n")
                    self.assertEqual(len(captured), 3)
                    self.assertTrue(all(item["bytes"] <= 16384 for item in captured))
                    approve.assert_called_once()
