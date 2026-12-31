"""A later output recovery needs new evidence from an approved edit checkpoint."""
from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider, ProviderError
from sprig_agent.tools import Tools
from tests.test_generation_options import output_limited
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend
from tests.test_tui import call


def edit(name, old, new):
    return (name, "edit_file", {"path": "note.txt", "old": old, "new": new})


def limited():
    return ProviderError("short response", code="output_limit")


class CheckedOutputTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "note.txt"
        self.path.write_bytes(b"old\n")
        check = (sys.executable, "-I", "-B", "-c",
                 "from pathlib import Path; assert Path('note.txt').read_bytes() == b'fixed\\n'")
        self.cfg = Config(self.root, "fixture", proxy="direct", checks=(check,), check_after_edit=True,
                          recover_output_limit=True, max_steps=4, max_context_bytes=65536)

    def test_second_recovery_after_checked_progress_over_all_wire_formats(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (True, False)):
            with self.subTest(protocol=protocol, stream=stream):
                self.path.write_bytes(b"old\n")
                captured, events, prompts = [], [], []
                replies = [
                    output_limited(protocol, stream, edit("partial1", "old", "unapproved-1")),
                    answer(protocol, stream, calls=[edit("first", "old", "draft")]),
                    output_limited(protocol, stream, edit("partial2", "draft", "unapproved-2")),
                    answer(protocol, stream, calls=[edit("final", "draft", "fixed")]),
                ]
                with backend(protocol, replies, captured, stream=stream) as url:
                    cfg = replace(self.cfg, wire_api=protocol, base_url=url, stream=stream,
                                  max_output_recoveries=2, max_tokens=4096)
                    with closing(Tools(cfg, lambda p: prompts.append(p) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, events.append)
                        history, done = agent.run("Fix the file.")
                self.assertTrue(done)
                self.assertEqual(len(captured), 4)
                self.assertEqual(self.path.read_bytes(), b"fixed\n")
                self.assertEqual(len(prompts), 4)
                self.assertEqual([row["sprig_check"] for row in history if "sprig_check" in row],
                                 ["edit-check", "acceptance"])
                self.assertNotIn("unapproved-", json.dumps([prompts, history, captured]))
                self.assertIn("one small correction", json.dumps(captured[-1]))
                shown, = [row for row in values(captured[-1]["body"]) if "approved_diff" in row]
                self.assertEqual(shown["approved_diff"]["after_lines"], [[1, 1]])
                self.assertNotIn("approved_diff", json.dumps(history))
                self.assertNotIn("one small correction", json.dumps(history))
                self.assertEqual(sum("Discarded the response" in s for s in events), 2)

    def run_script(self, cfg, replies, *, approve=None):
        provider = Mock()
        queue = iter(replies)

        def send(*args, **kwargs):
            value = next(queue)
            if callable(value):
                value = value()
            if isinstance(value, Exception):
                raise value
            return value

        provider.complete.side_effect = send
        self.prompts = []
        self.provider = provider

        def ask(prompt):
            self.prompts.append(prompt)
            return not approve or approve(prompt)

        with closing(Tools(cfg, ask)) as tools:
            return Agent(cfg, provider, tools, lambda _: None).run("Fix the file.")

    def test_recovery_preserves_current_edit_after_one_failed_inspection_batch(self):
        cfg = replace(self.cfg, repair_source_paths=("note.txt",))
        self.path.write_bytes(b"old\nnearby\n")
        first = call(*edit("first", "old", "draft"))
        failure = call("read", "read_file", {"path": "absent.txt"})
        failure["tool_calls"] += call("missing", "glob", {"path": "absent", "pattern": "*.txt"})["tool_calls"]
        history, _ = self.run_script(cfg, [first, limited(), failure, {"role": "assistant", "content": "Stop"}])
        self.assertEqual(self.provider.complete.call_count, 4)
        self.assertNotIn("approved_diff", repr(history))
        self.assertNotIn("nearby", repr(history))
        for request in self.provider.complete.call_args_list[-2:]:
            records = [row for row in values(request.args[0]) if "approved_diff" in row]
            row, = records
            self.assertEqual(row["approved_diff"]["after_lines"], [[1, 1]])
            self.assertIn("nearby", repr(row["approved_diff"]["source_excerpts"]))
        self.assertIn("absent.txt", repr(self.provider.complete.call_args_list[-1].args[0]))

    def test_intervening_success_or_changed_file_forbids_carrying_forward_old_context(self):
        cfg = replace(self.cfg, repair_source_paths=("note.txt",))
        for mode in ("drift", "read", "mixed"):
            self.path.write_bytes(b"old\nnearby\n")
            def probe():
                if mode == "drift":
                    self.path.write_bytes(b"newer\n")
                read = call("read", "read_file", {"path": "note.txt" if mode != "drift" else "absent.txt"})
                if mode == "mixed":
                    read["tool_calls"] += call("fail", "read_file", {"path": "absent.txt"})["tool_calls"]
                return read
            with self.subTest(mode=mode):
                self.run_script(cfg, [call(*edit("first", "old", "draft")), limited(), probe,
                                      {"role": "assistant", "content": "Stop"}])
                calls = self.provider.complete.call_args_list
                self.assertIn("approved_diff", repr(calls[-2].args[0]))
                self.assertNotIn("approved_diff", repr(calls[-1].args[0]))

    def test_legacy_limit_and_no_progress_stop_without_spending_more(self):
        first = call(*edit("first", "old", "draft"))
        read = call("read", "read_file", {"path": "note.txt"})
        for cap, actions in ((1, [first]), (3, []), (2, [read]), (2, [first, read])):
            with self.subTest(cap=cap, actions=len(actions)):
                self.path.write_bytes(b"old\n")
                cfg = replace(self.cfg, max_steps=7, max_output_recoveries=cap)
                with self.assertRaisesRegex(ProviderError, "short response"):
                    self.run_script(cfg, [limited(), *actions, limited()])
                self.assertEqual(self.provider.complete.call_count, len(actions) + 2)
                self.assertEqual(len(self.prompts), 2 if first in actions else 0)

    def test_each_new_recovery_consumes_a_distinct_edit_checkpoint_and_budget(self):
        for cap, steps, count in ((3, 7, 6), (3, 5, 5), (2, 7, 5)):
            with self.subTest(cap=cap, steps=steps):
                self.path.write_bytes(b"old\n")
                cfg = replace(self.cfg, max_steps=steps, max_output_recoveries=cap)
                replies = [limited(), call(*edit("one", "old", "first")), limited(),
                           call(*edit("two", "first", "second")), limited(), limited()]
                with self.assertRaisesRegex(ProviderError, "short response"):
                    self.run_script(cfg, replies)
                self.assertEqual(self.provider.complete.call_count, count)
                self.assertEqual(self.path.read_bytes(), b"second\n")
                self.assertEqual(len(self.prompts), 4)

    def test_changed_watch_scope_and_success_do_not_grant_an_extra_attempt(self):
        for content in ("fixed", "draft"):
            with self.subTest(content=content):
                self.path.write_bytes(b"old\n")
                cfg = replace(self.cfg, check_files=("note.txt",), max_output_recoveries=2)

                def last():
                    if content == "draft":
                        self.path.write_bytes(b"external\n")
                    return limited()

                with self.assertRaisesRegex(ProviderError, "short response"):
                    self.run_script(cfg, [limited(), call(*edit("first", "old", content)), last])
                self.assertEqual(self.provider.complete.call_count, 3)

    def test_retry_keeps_the_exact_recovery_count(self):
        cfg = replace(self.cfg, max_steps=7, max_output_recoveries=2)
        history = [{"role": "system", "content": "system"}]
        provider = Mock()
        provider.complete.side_effect = [
            limited(), call(*edit("one", "old", "first")), limited(),
            ProviderError("offline", code="timeout"), call(*edit("two", "first", "second")), limited(),
        ]
        with closing(Tools(cfg, lambda _: True)) as tools:
            agent = Agent(cfg, provider, tools, lambda _: None)
            with self.assertRaisesRegex(ProviderError, "offline"):
                agent.run("Fix the file.", history)
            self.assertEqual(agent.retry_steps, 3)
            with self.assertRaisesRegex(ProviderError, "short response"):
                agent.run(messages=history, retry=True)
            self.assertEqual(provider.complete.call_count, 6)
            self.assertEqual(self.path.read_bytes(), b"second\n")

    def test_a_declined_checkpoint_ends_the_run(self):
        cfg = replace(self.cfg, max_output_recoveries=2)
        _, done = self.run_script(cfg, [limited(), call(*edit("one", "old", "draft"))],
                                  approve=lambda prompt: not prompt.startswith("RUN"))
        self.assertFalse(done)
        self.assertEqual(self.provider.complete.call_count, 2)
        self.assertEqual(len(self.prompts), 2)
