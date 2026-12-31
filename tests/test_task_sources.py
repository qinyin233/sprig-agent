"""Optional source on the first human request. No provider network access."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import request_size
from sprig_agent.message_origin import application_origin
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer
from tests.test_named_reads import call
from tests.test_native_protocols import backend
from tests.test_task_context import DONE, maps


def sources(messages):
    items = []
    for row in messages:
        if application_origin(row) and row["content"].startswith("Sprig task source."):
            items.extend(json.loads(row["content"].split("\n", 1)[1]))
    return items


class TaskSourceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.file = self.root / "library.py"
        self.file.write_bytes(b"class Library:\n    def fetch(self):\n        return 123\n    def other(self): return 456\n")
        self.config = Config(self.root, "fixture", max_context_bytes=16384)

    def run_task(self, task="Check Library.fetch", **options):
        cfg = replace(self.config, **options)
        provider = Mock()
        provider.complete.return_value = DONE
        with closing(Tools(cfg, self.fail)) as tools:
            agent = Agent(cfg, provider, tools, lambda _: None)
            history, done = agent.run(task)
            self.assertTrue(done)
            self.assertEqual(validate_history(history), history)
            self.assertFalse(sources(history))
            self.assertNotIn("return 123", str(history))
            sent, schemas = provider.complete.call_args.args
            self.assertEqual(sent[-1]["content"], task)
            self.assertEqual(provider.complete.call_count, 1)
            versions = tools.read_versions.snapshot()
            work = agent.runtime_snapshot()["work"]
            self.assertEqual(work["inspection_calls"], 0)
            self.assertEqual(work["prepared_task_sources"], len(sources(sent)))
            self.assertLessEqual(work["prepared_task_source_bytes"], cfg.task_source_bytes)
            return sent, schemas, versions, work

    def test_exact_qualified_source_is_first_request_data_only(self):
        bare, _, _, _ = self.run_task()
        self.assertFalse(sources(bare))
        sent, schemas, versions, work = self.run_task(task_source_bytes=2048)
        self.assertFalse(maps(sent))
        item, = sources(sent)
        self.assertEqual(item["path"], "library.py")
        self.assertEqual(item["symbol"], "Library.fetch")
        self.assertEqual(item["content"], "2:     def fetch(self):\n3:         return 123\n")
        self.assertEqual((item["start_line"], item["end_line"]), (2, 3))
        self.assertNotIn("return 456", str(sent))
        self.assertEqual([key for key, _ in versions], [item["read_id"]])
        self.assertEqual(work["prepared_task_source_bytes"],
                         request_size(self.config, sent, schemas) - request_size(self.config, bare, schemas))

    def test_limits_are_explicit_and_session_bound(self):
        self.assertNotIn("task_source_bytes", self.config.binding())
        self.assertEqual(replace(self.config, task_source_bytes=4096).binding()["task_source_bytes"], 4096)
        for value in (-1, 1, True, None, 1023, 16385, "8192"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "task-source-bytes"):
                replace(self.config, task_source_bytes=value)

    def test_native_wire_read_id_can_save_a_round_trip_but_never_approval(self):
        for protocol in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(protocol=protocol, stream=stream):
                    self.file.write_bytes(b"class Library:\r\n    def fetch(self): return 123\r\n")
                    captured = []
                    approve = Mock(return_value=True)

                    def edit(payload):
                        text = json.dumps(payload)
                        self.assertIn("Sprig task source", text)
                        self.assertIn("return 123", text)
                        read_id, = re.findall(r"r[0-9a-f]{12}-[1-9][0-9]*", text)
                        approve.assert_not_called()
                        return answer(protocol, stream, calls=[("fix", "edit_lines", {
                            "path": "library.py", "read_id": read_id,
                            "edits": [{"start_line": 2, "end_line": 2,
                                       "lines": ["    def fetch(self): return 4"]}]})])

                    def finish(payload):
                        self.assertNotIn("Sprig task source", json.dumps(payload))
                        return answer(protocol, stream, "Done")

                    with backend(protocol, [edit, finish], captured, stream=stream) as url:
                        cfg = replace(self.config, base_url=url, wire_api=protocol, proxy="direct", stream=stream,
                                      task_source_bytes=2048, task_map_bytes=512, max_steps=2)
                        with closing(Tools(cfg, approve)) as tools:
                            history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Update Library.fetch")
                    self.assertTrue(done)
                    self.assertEqual(len(captured), 2)
                    self.assertTrue(all(row["bytes"] <= 16384 for row in captured))
                    approve.assert_called_once()
                    self.assertEqual(self.file.read_bytes(), b"class Library:\r\n    def fetch(self): return 4\r\n")
                    self.assertFalse(sources(history) or maps(history))

    def test_named_repair_and_fresh_acceptance_reduce_three_requests_to_one(self):
        before = b"class Library:\n    def fetch(self): return 123\n"
        expected = before.replace(b"123", b"4")
        check = (sys.executable, "-I", "-B", "-c",
                 f"from pathlib import Path; assert Path('library.py').read_bytes() == {expected!r}")
        for protocol in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                for direct in (False, True):
                    with self.subTest(protocol=protocol, stream=stream, direct=direct):
                        self.file.write_bytes(before)
                        captured, approvals = [], []

                        def edit(payload):
                            text = json.dumps(payload)
                            self.assertIn("return 123", text)
                            read_id, = set(re.findall(r"r[0-9a-f]{12}-[1-9][0-9]*", text))
                            self.assertFalse(approvals)
                            return answer(protocol, stream, calls=[("fix", "edit_lines", {
                                "path": "library.py", "read_id": read_id,
                                "edits": [{"start_line": 2, "end_line": 2,
                                           "lines": ["    def fetch(self): return 4"]}]})])

                        replies = [edit] if direct else [
                            answer(protocol, stream, calls=[("read", "read_file", {"path": "library.py"})]),
                            edit, answer(protocol, stream, "Done")]
                        with backend(protocol, replies, captured, stream=stream) as url:
                            cfg = replace(self.config, base_url=url, wire_api=protocol, proxy="direct", stream=stream,
                                          max_steps=5, max_context_bytes=32768, task_source_bytes=4096 if direct else 0,
                                          checks=(check,), check_after_edit=True, finish_on_checks=direct)
                            with closing(Tools(cfg, lambda action: approvals.append(action) or True)) as tools:
                                history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run(
                                    "Change Library.fetch in library.py to return 4")
                        self.assertTrue(done)
                        self.assertEqual(len(captured), 1 if direct else 3)
                        self.assertEqual(self.file.read_bytes(), expected)
                        self.assertEqual(len(approvals), 3)
                        self.assertEqual([row["sprig_check"] for row in history if "sprig_check" in row],
                                         ["edit-check", "acceptance"])
                        self.assertFalse(sources(history))
                        self.assertEqual(validate_history(history), history)

    def test_skip_if_unrequested_ambiguous_or_out_of_space(self):
        for task in ("try fetch", "test Library", "try library.fetch", "Fix OtherClass.fetch"):
            with self.subTest(task=task):
                sent, _, versions, _ = self.run_task(task, task_source_bytes=2048)
                self.assertFalse(sources(sent) or versions)
        self.assertTrue(sources(self.run_task("解释`fetch`的实现", task_source_bytes=2048)[0]))
        self.assertTrue(sources(self.run_task("修复Library.fetch返回值", task_source_bytes=2048)[0]))
        other = self.root / "another.py"
        other.write_bytes(self.file.read_bytes())
        sent, _, versions, _ = self.run_task(task_source_bytes=2048, task_map_bytes=512)
        self.assertFalse(sources(sent) or versions)
        other.unlink()
        self.file.write_bytes(b"class Library:\n    def fetch(self):\n" + b"        pass\n" * 300)
        sent, _, versions, work = self.run_task(task_source_bytes=1024)
        self.assertFalse(sources(sent) or versions or work["prepared_task_source_bytes"])

    def test_read_only_has_no_handles_and_disabled_tools_never_scan(self):
        sent, _, versions, _ = self.run_task(read_only=True, task_source_bytes=2048)
        self.assertFalse(versions)
        item, = sources(sent)
        self.assertNotIn("read_id", item)
        for disabled in ("project_map", "read_file", "list_files"):
            with self.subTest(disabled=disabled), patch.object(Tools, "project_map", side_effect=self.fail):
                sent, _, versions, _ = self.run_task(task_source_bytes=2048, disabled_tools=(disabled,))
                self.assertFalse(sources(sent) or versions)

    def test_qualified_module_keeps_related_names_from_other_modules_out(self):
        folder = self.root / "src" / "example"
        folder.mkdir(parents=True)
        (folder / "library.py").write_bytes(self.file.read_bytes().replace(b"123", b"321"))
        sent, _, _, _ = self.run_task("Explain example.library.Library.fetch", task_source_bytes=4096)
        item, = sources(sent)
        self.assertIn("return 321", item["content"])
        self.assertEqual(item["path"], "src/example/library.py")
        self.assertFalse(sources(self.run_task("Check Library.fetch", task_source_bytes=4096)[0]))

    def test_explicit_locations_and_source_have_separate_wire_limits(self):
        for protocol in ("chat_completions", "messages", "responses"):
            with self.subTest(protocol=protocol):
                cfg = replace(self.config, wire_api=protocol)
                self.config = cfg
                bare, _, _, _ = self.run_task()
                mapped, _, _, _ = self.run_task(task_map_bytes=512)
                sent, menus, _, work = self.run_task(task_map_bytes=512, task_source_bytes=1024)
                self.assertTrue(maps(sent) and sources(sent))
                total = request_size(cfg, sent, menus)
                self.assertLessEqual(total, cfg.max_context_bytes)
                hint = request_size(cfg, mapped, menus) - request_size(cfg, bare, menus)
                self.assertEqual(hint, work["prepared_task_map_bytes"])
                self.assertLessEqual(hint, 512)
                self.assertEqual(total - request_size(cfg, mapped, menus), work["prepared_task_source_bytes"])
                limited, _, versions, _ = self.run_task(task_source_bytes=1024, max_context_bytes=total-hint-120)
                self.assertFalse(sources(limited) or versions)

    def test_new_user_input_replaces_first_source_and_cancelled_scan_sends_nothing(self):
        cfg = replace(self.config, task_source_bytes=3072)
        provider = Mock()
        provider.complete.return_value = DONE
        (self.root / "other.py").write_text("def fetch_again(): return 777\n", encoding="utf-8")
        with closing(Tools(cfg, self.fail)) as tools:
            agent = Agent(cfg, provider, tools, lambda _: None)
            history, _ = agent.run("Check Library.fetch")
            history, _ = agent.run("Now explain fetch_again", messages=history)
            self.assertFalse(sources(history))
            item, = sources(provider.complete.call_args.args[0])
            self.assertEqual(item["symbol"], "fetch_again")
            previous = tools.read_versions.snapshot()
            with patch.object(tools, "_read_file", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    agent.run("Explain Library.fetch", messages=history)
            self.assertEqual(provider.complete.call_count, 2)
            self.assertIsNone(tools._map_task)
            self.assertFalse(set(tools.read_versions.snapshot()) - set(previous))

    def test_session_byte_cap_preserves_a_task_that_fits_without_optional_hints(self):
        task = "Check Library.fetch"
        bare, menu, _, _ = self.run_task(task)
        cap = request_size(self.config, bare, menu)
        captured = []
        with backend("chat_completions", [answer("chat_completions", False, "Done")],
                     captured, stream=False) as url:
            cfg = replace(self.config, task_source_bytes=4096, task_map_bytes=1024, base_url=url, proxy="direct",
                          max_session_request_bytes=cap)
            with closing(Tools(cfg, self.fail)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                _, done = agent.run(task)
                self.assertTrue(done)
                self.assertFalse(tools.read_versions.snapshot())
                self.assertEqual(agent.usage_report()["session_limits"]["max_session_request_bytes"]["remaining"], 0)
        self.assertEqual([entry["bytes"] for entry in captured], [cap])

    def test_refusing_first_request_edit_changes_nothing(self):
        cfg = replace(self.config, task_source_bytes=4096)
        original = self.file.read_bytes()
        provider, approvals = Mock(), []

        def propose(messages, schemas):
            if provider.complete.call_count > 1:
                return DONE
            item, = sources(messages)
            return call("edit", "edit_lines", {"path": item["path"], "read_id": item["read_id"],
                                                "edits": [{"start_line": 3, "end_line": 3,
                                                           "lines": ["        return 8"]}]})

        provider.complete.side_effect = propose
        with closing(Tools(cfg, lambda prompt: approvals.append(prompt) or False)) as tools:
            Agent(cfg, provider, tools, lambda _: None).run("Change Library.fetch")
        self.assertEqual(self.file.read_bytes(), original)
        self.assertEqual(len(approvals), 1)
        self.assertIn("return 8", approvals[0])

    def test_no_excerpt_or_version_when_rules_change_during_selection(self):
        original = Tools._read_file

        def read(tools, path, **kwargs):
            result = original(tools, path, **kwargs)
            (self.root / ".sprigignore").write_text("library.py\n", encoding="utf-8")
            return result

        with patch.object(Tools, "_read_file", read):
            sent, _, versions, _ = self.run_task(task_source_bytes=4096)
        self.assertFalse(sources(sent) or versions)

    def test_first_source_is_bounded_and_large_declarations_cannot_crowd_out_small_ones(self):
        path = self.root / "selection.py"
        path.write_text("def too_big():\n" + "    pass\n" * 4000
                        + "".join(f"def take_{i}(): return {i}\n" for i in range(10)), encoding="utf-8")
        sent, _, versions, _ = self.run_task("Read too_big and " + " ".join(f"take_{i}" for i in range(10)),
                                            task_source_bytes=4096)
        rows = sources(sent)
        self.assertEqual([item["symbol"] for item in rows], [f"take_{i}" for i in range(4)])
        self.assertEqual({item["read_id"] for item in rows}, {key for key, _ in versions})
        self.assertEqual(len(versions), 1)

    def test_protected_content_elsewhere_in_file_and_ignored_paths_prevent_sharing(self):
        original = self.file.read_bytes()
        self.file.write_bytes(original + b"# protected-test-string\n")
        sent, _, versions, _ = self.run_task(task_source_bytes=2048, api_key="protected-test-string")
        self.assertFalse(sources(sent) or versions)
        self.file.write_bytes(original)
        (self.root / ".sprigignore").write_text("library.py\n", encoding="utf-8")
        sent, _, versions, _ = self.run_task(task_source_bytes=2048)
        self.assertFalse(sources(sent) or versions)

    def test_scoped_rules_fit_together_and_stale_source_cannot_be_approved(self):
        folder = self.root / "pkg"
        folder.mkdir()
        nested = folder / self.file.name
        self.file.rename(nested)
        rules = folder / "AGENTS.md"
        rules.write_text("Respect nested rules.", encoding="utf-8")
        cfg = replace(self.config, task_source_bytes=4096)
        provider = Mock()

        def stale(messages, schemas):
            self.assertIn("Respect nested rules.", messages[0]["content"])
            item, = sources(messages)
            nested.write_bytes(b"class Library:\n    def fetch(self): return 456\n")
            return call("fix", "edit_lines", {"path": item["path"], "read_id": item["read_id"],
                                               "edits": [{"start_line": 2, "end_line": 2, "lines": ["    pass"]}]})

        provider.complete.side_effect = lambda *args: stale(*args) if provider.complete.call_count == 1 else DONE
        with closing(Tools(cfg, self.fail)) as tools:
            Agent(cfg, provider, tools, lambda _: None).run("Update Library.fetch")
        self.assertIn("stale_revision", str(provider.complete.call_args.args))
        self.assertIn(b"return 456", nested.read_bytes())
        rules.write_text("nested-fixture-only " * 200, encoding="utf-8")
        sent, _, versions, _ = self.run_task(task_source_bytes=1024)
        self.assertFalse(sources(sent) or versions)
        self.assertNotIn("nested-fixture-only", sent[0]["content"])
