"""When discovery tools leave a checked request, their space can hold historical evidence."""
from contextlib import closing
import copy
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
from sprig_agent.context import distinct_read_prefix, prepare_context, refill_focused_reads, request_size
from sprig_agent.json_budget import encoded_size
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests import test_context_reads as reads
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


class FocusedReadTests(unittest.TestCase):
    setUp = reads.ReadRetentionTests.setUp
    history = reads.ReadRetentionTests.history
    append = reads.ReadRetentionTests.append

    def initial(self, history, config=None):
        config = config or self.config
        return prepare_context(config, history, [], True, reserve_for_reads=lambda _: config.max_context_bytes)

    def refill(self, history, messages, report, *, config=None, check=lambda: None):
        return refill_focused_reads(config or self.config, history, messages, report, [], check)

    def test_repack_keeps_the_final_prompt_and_protected_turns_but_no_old_read_handle(self):
        history = self.history()
        saved = copy.deepcopy(history)
        before, report = self.initial(history)
        self.assertTrue(json.loads(before[3]["content"])["context_elided"])
        before[0]["content"] += "\nFinal response. Verified edits only."
        sent, stats = self.refill(history, before, report)
        self.assertEqual(sent[0], before[0])
        self.assertEqual(sent[-6:], before[-6:])
        self.assertEqual(validate_history(sent), sent)
        self.assertEqual(history, saved)
        self.assertNotIn("context_retained", before[3]["content"])
        snapshot = json.loads(sent[3]["content"])
        self.assertTrue(snapshot["context_retained"])
        self.assertNotIn("read_id", snapshot)
        self.assertEqual(snapshot["content"], json.loads(saved[3]["content"])["content"])
        self.assertIn("may be stale", snapshot["note"])
        self.assertEqual(stats["refilled_reads"], 1)
        self.assertEqual(stats["after_bytes"], request_size(self.config, sent, []))
        self.assertLessEqual(stats["retained_read_bytes"], self.config.context_keep_read_bytes)

    def test_existing_evidence_cannot_be_traded_away_and_cancellation_propagates(self):
        history = self.history()
        before, report = self.initial(history)
        before[-1]["content"] = "New instruction after earlier projection"
        chosen, same = self.refill(history, before, report)
        self.assertIs(chosen, before)
        self.assertIs(same, report)
        with self.assertRaises(KeyboardInterrupt):
            self.refill(history, before, report, check=Mock(side_effect=KeyboardInterrupt))

    def test_no_authority_to_expand_disabled_or_tightly_limited_context(self):
        history = self.history()
        for cap in (0, 128):
            config = replace(self.config, context_keep_read_bytes=cap)
            before, report = self.initial(history, config)
            self.assertIs(self.refill(history, before, report, config=config)[0], before)
        for override in ({"compaction_triggered": False}, {"budget_bytes": 8192}, {"within_budget": False},
                         {"folded_inspections": [{"first_message": 1}]}):
            before, report = self.initial(history)
            self.assertIs(self.refill(history, before, {**report, **override})[0], before)

    def test_incomplete_or_newer_conflicting_version_never_restores_old_source(self):
        for mode in ("incomplete", "changed", "covered"):
            history = self.history()
            original = json.loads(history[3]["content"])
            if mode == "incomplete":
                history[3]["content"] = json.dumps({**original, "line_truncated": True})
            else:
                recent = {**original, "read_id": "r0123456789ab-2"}
                if mode == "changed":
                    recent.update(sha256="b" * 64, content="fresh\n" * 80)
                self.append(history, "latest", "a.py", recent, limit=80)
            sent, info = self.initial(history)
            selected, _ = self.refill(history, sent, info)
            self.assertNotIn("content", json.loads(selected[3]["content"]))

    def test_final_overlapping_page_keeps_the_original_shared_range_and_exact_byte_accounting(self):
        history = self.history()
        tail = {"path": "b.py", "sha256": "b" * 64, "read_id": "r0123456789ab-2", "offset": 3,
                "end_line": 5, "total_lines": 6, "content": "c\rd\ne\r\n", "truncated": True,
                "line_truncated": False, "range_complete": True}
        clipped = {**tail, "offset": 1, "end_line": 4, "content": "a\r\nb\nc\rd\n",
                   "range_complete": False, "next_offset": 5}
        self.append(history, "tail", "b.py", tail, offset=3, limit=3)
        prefix = distinct_read_prefix(history[-2:], clipped, 5, lambda: None)
        self.append(history, "recent", "b.py", clipped, offset=1, limit=5)
        projected = [*history[:-1], {**history[-1], "content": json.dumps(prefix)}]
        sent, info = self.initial(projected)
        record = {"message": len(history) - 1, "tool_call_id": "recent", "fields": ["content"],
                  "operation": "fold_repeated_read", "before_bytes": encoded_size(history[-1]["content"]),
                  "after_bytes": encoded_size(projected[-1]["content"])}
        info["changes"].append(record)
        result, updated = self.refill(history, sent, info)
        self.assertEqual(updated["refilled_reads"], 1)
        self.assertIn(record, updated["changes"])
        self.assertEqual(updated["before_bytes"], request_size(self.config, history, []))
        self.assertEqual(updated["after_bytes"], request_size(self.config, result, []))
        self.assertEqual(result[-4:], projected[-4:])
        self.assertEqual(json.loads(result[-1]["content"])["previous_read_range"], [3, 5])


class CheckedTurnTests(unittest.TestCase):
    def test_all_protocols_refill_only_historical_reads_keep_patch_and_request_fresh_verification(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            paths = [f"unit{i}.txt" for i in range(7)]
            for index, name in enumerate(paths[:-1]):
                (root / name).write_bytes((f"fragment-{index} " + str(index) * 650 + "\n").encode())
            target = root / paths[-1]
            check = (sys.executable, "-I", "-B", "-c",
                     "from pathlib import Path; assert Path('unit6.txt').read_bytes()==b'after\\n'")
            for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
                with self.subTest(protocol=protocol, stream=stream):
                    target.write_bytes(b"before\n")
                    captured, approvals, events = [], [], []

                    def edit(payload):
                        names = {schema.get("function", schema)["name"] for schema in payload["tools"]}
                        self.assertEqual(names, {"edit_file", "edit_lines", "patch_files"})
                        rows = [item for item in values(payload) if item.get("context_retained") is True]
                        self.assertTrue(rows)
                        self.assertTrue(all("read_id" not in item and "may be stale" in item["note"] for item in rows))
                        current, = [item for item in values(payload)
                                    if item.get("path") == paths[-1] and isinstance(item.get("read_id"), str)]
                        proposal = {"path": paths[-1], "read_id": current["read_id"],
                                    "edits": [{"start_line": 1, "end_line": 1, "new": "after\n"}]}
                        return answer(protocol, stream, calls=[("fix", "edit_lines", proposal)])

                    script = [answer(protocol, stream, calls=[(f"r{i}", "read_file", {"path": path, "limit": 1})])
                              for i, path in enumerate(paths)]
                    with backend(protocol, [*script, edit], captured, stream=stream) as url:
                        cfg = Config(root, "fixture", api_key="fixture-context-test", base_url=url, proxy="direct",
                                     checks=(check,), check_before_task=True, check_after_edit=True, max_steps=8,
                                     max_context_bytes=16384, compact_context=True, preserve_reasoning=True,
                                     wire_api=protocol, stream=stream)
                        with closing(Tools(cfg, lambda description: approvals.append(description) or True)) as tools:
                            agent = Agent(cfg, Provider(cfg), tools, events.append)
                            history, done = agent.run("Read the units and fix the last file")
                    self.assertTrue(done)
                    self.assertEqual(len(approvals), 3)
                    self.assertEqual(len(captured), 8)
                    self.assertTrue(any("after tool selection" in event for event in events))
                    self.assertEqual([m["sprig_check"] for m in history if "sprig_check" in m],
                                     ["baseline", "acceptance"])
                    self.assertNotIn("context_retained", json.dumps(history))
                    self.assertEqual(target.read_bytes(), b"after\n")
