"""Multiple proposals pinned to one original file must not leave half an edit."""

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_edit_checks import response
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


def lines(number, *text):
    return {"edits": [{"start_line": number, "end_line": number, "lines": list(text)}]}


class SameFileEdits(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "source.txt"
        self.before = "\ufefffirst\r\nkeep\r\nlast".encode()
        self.path.write_bytes(self.before)
        self.other = self.root / "other.txt"
        self.other.write_bytes(b"old\n")
        self.prompts = []
        self.cancel = threading.Event()
        self.tools = Tools(Config(self.root, "fixture"), lambda p: self.prompts.append(p) or True, self.cancel)
        self.addCleanup(self.tools.close)
        self.read_id = self.tools.read_file(self.path.name)["read_id"]
        self.first = self.propose(**lines(1, "中文", "inserted"))
        self.last = self.propose(path="./source.txt", patch="@@\n-last\n\\ No newline at end of file\n+fixed\n\\ No newline at end of file")
        self.text = ("edit_file", {"path": self.other.name, "old": "old", "new": "new"}, None)

    def propose(self, **options):
        return "edit_lines", {"path": self.path.name, "read_id": self.read_id, **options}, None

    def execute(self, *requests):
        with self.tools.edit_batch(requests, model_action=False) as blocked:
            return blocked or [self.tools.execute(name, args) for name, args, _ in requests]

    def untouched(self):
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual(self.other.read_bytes(), b"old\n")
        self.assertEqual(self.tools.history.state["records"], [])
        self.assertIsNone(self.tools.history.state["pending"])
        self.assertIsNone(self.tools._edit_batch)

    def test_patch_and_ranges_use_original_coordinates_one_approval_and_one_backup(self):
        early, final = self.execute(self.last, self.first)
        self.assertEqual(early["deferred_to_call"], 2)
        self.assertFalse(early["changed"])
        self.assertNotIn("approved", early)
        self.assertTrue(final["approved"] and final["changed"])
        self.assertNotEqual(final["read_id"], self.read_id)
        self.assertEqual(len(self.prompts), 1)
        for text in ("combined edit_lines calls 1, 2", "中文", "inserted", "-last", "+fixed"):
            self.assertIn(text, self.prompts[0])
        self.assertEqual(len(self.tools.history.state["records"]), 1)
        expected = "\ufeff中文\r\ninserted\r\nkeep\r\nfixed".encode()
        self.assertEqual(self.path.read_bytes(), expected)
        expired = self.tools.execute(*self.first[:2])
        self.assertEqual(expired["edit_failure"]["reason"], "unknown_read_id")
        self.assertTrue(self.tools.change_action("undo")["changed"])
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertTrue(self.tools.change_action("redo")["changed"])
        self.assertEqual(self.path.read_bytes(), expected)
        self.assertEqual(len(self.prompts), 3)

    def test_interleaved_files_use_their_last_call_and_restore_as_one_batch(self):
        other = self.tools.read_file(self.other.name)["read_id"]
        calls = [self.first, self.propose(path=self.other.name, read_id=other, **lines(1, "new")),
                 self.last, self.propose(path=self.other.name, read_id=other, patch="@@ -1,0 +2 @@\n+end")]
        a, b, c, d = self.execute(*calls)
        self.assertEqual((a["deferred_to_call"], b["deferred_to_call"]), (3, 4))
        self.assertTrue(c["changed"] and d["changed"])
        self.assertEqual(len(self.prompts), 2)
        self.assertIn("calls 1, 3", self.prompts[0])
        self.assertIn("calls 2, 4", self.prompts[1])
        self.assertEqual(self.other.read_bytes(), b"new\nend\n")
        self.assertTrue(self.tools.change_action("undo-batch")["complete"])
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual(self.other.read_bytes(), b"old\n")

    def test_overlap_invalid_identifiers_malformed_input_and_limits_block_all_files(self):
        cases = [
            (self.propose(**lines(1, "overlap")), "overlap"),
            (self.propose(patch="@@\n-first\n+changed"), "overlap"),
            (self.propose(patch="@@\n-missing\n+new"), "not found"),
            (self.propose(read_id="r000000000000-999", **lines(2, "new")), "read_id"),
            (self.propose(edits=[]), "between 1 and 32"),
            (self.propose(edits=[], patch="@@"), "either"),
            (self.propose(edits=[{"start_line": 2, "end_line": 2, "new": "unterminated"}]), "ending"),
            (self.propose(extra=True, **lines(2, "new")), "either"),
        ]
        for proposal, message in cases:
            with self.subTest(message=message):
                results = self.execute(self.text, self.first, proposal)
                self.assertIn(message, results[-1]["error"])
                self.assertEqual(results[-1]["batch_preflight"], "failed")
                self.assertTrue(all(row.get("skipped") for row in results[:-1]))
                self.assertFalse(self.prompts)
                self.untouched()

    def test_group_cannot_multiply_the_per_file_edit_or_byte_limit(self):
        self.path.write_bytes(b"row\n" * 33)
        self.read_id = self.tools.read_file(self.path.name)["read_id"]
        edits = [lines(i, "replacement")["edits"][0] for i in range(1, 34)]
        results = self.execute(self.propose(edits=edits[:32]), self.propose(edits=edits[32:]))
        self.assertIn("32", results[-1]["error"])
        results = self.execute(*(self.propose(**lines(i, "x" * 262144)) for i in (1, 2)))
        self.assertIn("512 KiB", results[-1]["error"])
        self.assertEqual(self.path.read_bytes(), b"row\n" * 33)
        self.assertFalse(self.prompts)

    def test_refusal_cancellation_and_changed_next_target_never_partially_edit_this_file(self):
        self.tools.approve = lambda _: False
        early, refused, skipped = self.execute(self.first, self.last, self.text)
        self.assertFalse(early["changed"] or refused["approved"])
        self.assertTrue(skipped["skipped"])
        self.untouched()
        self.tools.approve = lambda _: self.cancel.set() or True
        with self.assertRaises(KeyboardInterrupt):
            self.execute(self.first, self.last, self.text)
        self.cancel.clear()
        self.untouched()
        self.tools.approve = lambda _: self.other.write_bytes(b"external") and True
        _, failed, skipped = self.execute(self.first, self.last, self.text)
        self.assertIn("preflight", failed["error"])
        self.assertTrue(skipped["skipped"])
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual(self.other.read_bytes(), b"external")
        self.assertFalse(self.tools.history.state["records"])

    def test_tool_policy_staleness_and_changed_call_order_cannot_reuse_approval(self):
        config = self.tools.config
        for options in ({"read_only": True}, {"disabled_tools": ("edit_lines",)}, {"disabled_tools": ("edit_file",)}):
            self.tools.config = replace(config, **options)
            self.assertIn("error", self.execute(self.first, self.last)[0])
            self.untouched()
        self.tools.config = config
        with self.tools.edit_batch([self.first, self.last], model_action=False) as blocked:
            self.assertIsNone(blocked)
            self.assertIn("preflight", self.tools.execute(*self.last[:2])["error"])
            self.assertTrue(self.tools.execute(*self.first[:2])["skipped"])
        self.untouched()
        self.path.write_bytes(b"external\n")
        result = self.execute(self.text, self.first, self.last)
        self.assertEqual(result[1]["edit_failure"]["reason"], "stale_revision")
        self.assertFalse(self.prompts)
        self.assertEqual(self.other.read_bytes(), b"old\n")
        self.assertEqual(self.path.read_bytes(), b"external\n")

    def test_new_guidance_after_deferral_skips_the_whole_file_without_replay(self):
        inbox = []

        def checkpoint(history):
            if history[-1].get("tool_call_id") == "first":
                self.assertEqual(json.loads(history[-1]["content"])["deferred_to_call"], 2)
                inbox.append("Stop editing")

        def propose(*args, **kwargs):
            version = self.tools.read_file(self.path.name)["read_id"]
            return response(*[
                {"id": key, "type": "function", "function": {
                    "name": "edit_lines", "arguments": json.dumps({**call[1], "read_id": version})}}
                for key, call in (("first", self.first), ("last", self.last))
            ])

        config = replace(self.tools.config, max_steps=1)
        history, done = Agent(config, Mock(complete=Mock(side_effect=propose)), self.tools, lambda _: None,
                              checkpoint=checkpoint, receive_input=lambda: [inbox.pop()] if inbox else []).run("Fix both")
        self.assertFalse(done)
        self.assertEqual(validate_history(history), history)
        skipped = next(row for row in history if row.get("tool_call_id") == "last")
        self.assertTrue(json.loads(skipped["content"])["skipped"])
        self.assertFalse(self.prompts)
        self.untouched()

    def test_later_credential_blocks_earlier_edits_and_noop_needs_no_approval(self):
        self.tools.config = replace(self.tools.config, api_key="fixture-key-for-backup-guard")
        result = self.execute(self.first, self.propose(**lines(2, self.tools.config.api_key)))
        self.assertIn("backups", result[-1]["error"])
        self.assertNotIn("fixture-key", json.dumps(result))
        _, done = self.execute(self.propose(**lines(1, "first")), self.propose(**lines(2, "keep")))
        self.assertEqual(done, {"changed": False})
        self.assertFalse(self.prompts)
        self.untouched()


class SameFileProtocolTests(unittest.TestCase):
    def test_two_step_symbol_search_and_combined_edit_reach_independent_acceptance(self):
        for api in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(api=api, stream=stream), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    source = root / "prices.py"
                    source.write_bytes(b"def net(n):\n    return n - 1\n\ndef tax(n):\n    return n - 2\n")
                    prompts, captured = [], []
                    search = answer(api, stream, calls=[("find", "grep", {
                        "pattern": "return n -", "output_mode": "symbols", "matches_per_file": 2})])

                    def propose(body):
                        result = next(row for row in values(body) if row.get("output_mode") == "symbols" and "files" in row)
                        file, = result["files"]
                        self.assertEqual([hit["symbol"] for hit in file["hits"]], ["net", "tax"])
                        base = {"path": file["path"], "read_id": file["read_id"]}
                        return answer(api, stream, calls=[
                            ("net", "edit_lines", {**base, **lines(2, "    fee = 1", "    return n + fee")}),
                            ("tax", "edit_lines", {**base, "patch": "@@\n-    return n - 2\n+    return n + 2"}),
                        ])

                    check = (sys.executable, "-I", "-B", "-c",
                             "import runpy; p = runpy.run_path('prices.py'); assert p['net'](4)==5 and p['tax'](4)==6")
                    with backend(api, [search, propose], captured, stream=stream) as url:
                        config = Config(root, "fixture", wire_api=api, stream=stream, base_url=url, proxy="direct",
                                        checks=(check,), max_steps=2, max_context_bytes=16384)
                        with closing(Tools(config, lambda p: prompts.append(p) or True)) as tools:
                            agent = Agent(config, Provider(config), tools, lambda _: None)
                            history, done = agent.run("Fix both fees")
                    self.assertTrue(done)
                    work = agent.runtime_snapshot()["work"]
                    self.assertEqual(work["edit_outcomes"], {"combined": 1, "changed": 1})
                    self.assertEqual((work["edit_proposals"], work["first_change_step"]), (2, 2))
                    self.assertEqual(len(captured), 2)
                    self.assertEqual(len(prompts), 2)
                    self.assertIn("combined edit_lines calls 1, 2", prompts[0])
                    self.assertEqual(validate_history(history), history)
                    results = {row["tool_call_id"]: json.loads(row["content"]) for row in history if row["role"] == "tool"}
                    self.assertEqual(results["net"]["deferred_to_call"], 2)
                    self.assertTrue(results["tax"]["changed"])
