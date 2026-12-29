"""All independently approved file edits must remain verifiable for a focused repair."""
from contextlib import closing
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_command_reads import probe
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import offered
from tests.test_native_protocols import backend


class SiblingReceiptTests(unittest.TestCase):
    def run_case(self, protocol="chat_completions", stream=True, *, mode="complete", baseline=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        (root / "display.py").write_bytes(b"text = 'old'\n")
        (root / "mode.py").write_bytes(b"name = 'old'\n")
        requests, prompts, events, steering = [], [], [], []
        code = ("from pathlib import Path; mode=Path('mode.py'); "
                "ok='correct' in Path('display.py').read_text() and 'current' in mode.read_text(); "
                "print('ok' if ok else 'display mismatch'); ")
        if mode == "external":
            code += "mode.write_bytes(b'drift') if 'current' in mode.read_text() else None; "
        code += "raise SystemExit(not ok)"
        wrong = "'wrong'.replace('private', 'private')"
        updates = [("change", "edit_file", {"path": "display.py", "old": "'old'", "new": wrong}),
                   ("other", "edit_file", {"path": "mode.py", "old": "'old'", "new": "'current'"})]
        if mode == "missing":
            updates[1][2]["old"] = "absent"
        elif mode == "inspection":
            updates.append(("again", "read_file", {"path": "display.py"}))
        elif mode == "repeated_file":
            updates.append(("rewrite", "edit_file", {"path": "mode.py", "old": "'current'", "new": "'next'"}))
        elif mode == "declaration":
            updates[1][2]["new"] = "'current'\ndef extra(): return 1"

        def last(data):
            if mode not in ("complete", "declaration", "refuse"):
                return answer(protocol, stream, text="Unsure")
            receipt = next(row for row in values(data) if "python_api_review" in row and row.get("path") == "display.py")
            edit = {"path": "display.py", "read_id": receipt["read_id"],
                    "edits": [{"start_line": 1, "end_line": 1, "lines": ["text = 'correct'"]}]}
            return answer(protocol, stream, calls=[("fix", "edit_lines", edit)])

        def confirm(text):
            prompts.append(text.split()[0])
            if mode == "guide" and prompts.count("RUN") == 2:
                steering.append("Stop editing and report.")
            return mode != "refuse" or prompts.count("WRITE") < 3

        replies = [answer(protocol, stream, calls=[("a", "read_file", {"path": "display.py"}),
                                                  ("b", "read_file", {"path": "mode.py"})]),
                   answer(protocol, stream, calls=updates), last]
        with backend(protocol, replies, requests, stream=stream) as url:
            cfg = Config(root, "fixture", wire_api=protocol, stream=stream, base_url=url, proxy="direct",
                         checks=(tuple(probe(code)["argv"]),), check_before_task=baseline,
                         check_after_edit=True, max_steps=3, max_context_bytes=32768, syntax_guard=True)
            with closing(Tools(cfg, confirm)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None,
                              on_event=events.append, receive_input=lambda: [steering.pop()] if steering else [])
                history, done = agent.run("Update the display and the mode")
        self.assertEqual(len(requests), 3)
        self.assertTrue(all(r["bytes"] <= cfg.max_context_bytes for r in requests))
        self.assertNotIn("python_api_review", repr(history))
        self.assertNotIn("approved_diff", repr(history))
        self.assertEqual(history, validate_history(history))
        return root, requests[-1]["body"], prompts, [e.step for e in events if e.reason == "check_repair"], done

    def test_one_warning_is_enough_only_with_all_complete_receipts_and_fresh_approval(self):
        for api, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=api, stream=stream):
                root, last, prompts, steps, done = self.run_case(api, stream)
                self.assertEqual(steps, [3])
                self.assertEqual(offered(last), {"edit_file", "edit_lines", "patch_files"})
                self.assertIn("identity_replace", repr(last))
                self.assertEqual(prompts, ["RUN", "WRITE", "WRITE", "RUN", "WRITE", "RUN"])
                self.assertTrue(done)
                self.assertEqual((root / "display.py").read_bytes(), b"text = 'correct'\n")
                self.assertEqual((root / "mode.py").read_bytes(), b"name = 'current'\n")

    def test_other_visible_declaration_notes_do_not_disqualify_the_warning(self):
        _, last, _, steps, done = self.run_case(mode="declaration")
        self.assertEqual(steps, [3])
        self.assertIn("identity_replace", repr(last))
        self.assertTrue(done)

    def test_without_a_baseline_point_to_reviewed_lines_and_keep_the_full_tool_set(self):
        _, last, _, steps, done = self.run_case(baseline=False)
        self.assertEqual(steps, [])
        self.assertIn("grep", offered(last))
        edits = {r["path"]: r["approved_diff"] for r in values(last) if "approved_diff" in r}
        self.assertEqual(edits["display.py"]["review_lines"], [1])
        self.assertNotIn("review_lines", edits["mode.py"])
        self.assertNotIn("private", json.dumps(edits))
        self.assertTrue(done)

    def test_changed_sibling_missing_receipt_guidance_or_non_edit_proposal_keeps_tools(self):
        for mode in ("external", "missing", "guide", "inspection", "repeated_file"):
            with self.subTest(mode=mode):
                _, last, _, steps, done = self.run_case(mode=mode)
                self.assertFalse(done)
                self.assertEqual(steps, [])
                self.assertIn("grep", offered(last))
                self.assertNotIn("approved_diff", repr(last))

    def test_refusal_during_repair_leaves_the_first_approved_batch_in_place(self):
        root, _, prompts, steps, done = self.run_case(mode="refuse")
        self.assertEqual(steps, [3])
        self.assertFalse(done)
        self.assertEqual(prompts, ["RUN", "WRITE", "WRITE", "RUN", "WRITE"])
        self.assertIn(b"wrong", (root / "display.py").read_bytes())

    def test_only_warning_locations_inside_the_new_hunks_are_marked(self):
        from sprig_agent.edit_spans import _review_lines
        entry = {"python_api_review": {"changes": [
            {"kind": "format", "change": "parallel_punctuation", "line": 4, "use_line": 20},
            {"kind": "method", "change": "added", "line": 21},
            {"kind": "constructor", "change": "base_init_removed", "line": 8, "before_line": 23},
        ]}}
        locations = {"after_lines": [[19, 23]]}
        _review_lines(entry, locations)
        self.assertEqual(locations["review_lines"], [20])
        self.assertIn("do not prove", locations["note"])
        deletions = {"after_lines": [], "deletions_after": [20]}
        _review_lines(entry, deletions)
        self.assertNotIn("review_lines", deletions)
