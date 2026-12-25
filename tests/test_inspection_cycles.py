"""Detect repeated outcomes without storing source, skipping reads, or authorizing writes."""
from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.runtime import runtime_label, work_label
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from sprig_agent.work_progress import WorkProgress
from tests.test_final_repair import MARKER, inspect
from tests.test_glob_protocols import answer
from tests.test_image_inputs import raster
from tests.test_native_protocols import backend
from tests.test_tui import ScriptedProvider, call, response


def prompt(body):
    return body["system"][0]["text"] if "system" in body else (body.get("messages") or body["input"])[0]["content"]


def tools_in(body):
    return {row.get("function", row)["name"] for row in body["tools"]}


class InspectionCycleTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.path = self.root / "target.txt"
        self.path.write_bytes(b"before\n")
        self.cfg = Config(self.root, "fixture", proxy="direct", max_steps=8, max_context_bytes=32768)
        check = (sys.executable, "-I", "-B", "-c",
                 "from pathlib import Path; assert Path('target.txt').read_bytes()==b'after\\n'")
        self.checked = replace(self.cfg, checks=(check,), check_before_task=True, check_after_edit=True)

    def test_repeated_reads_leave_room_for_checked_repair_across_protocols(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.path.write_bytes(b"before\n")
                captured, approvals, events = [], [], []

                def propose(data):
                    if MARKER not in prompt(data):
                        return answer(protocol, stream, text="No focused repair offered")
                    entries, _ = json.JSONDecoder().raw_decode(prompt(data).split(MARKER)[1])
                    entry, = entries
                    return answer(protocol, stream, calls=[("change", "edit_lines", {
                        **entry, "edits": [{"start_line": 1, "end_line": 1, "lines": ["after"]}]})])

                replies = [answer(protocol, stream, calls=[(f"r{i}", "read_file", args)]) for i, args in enumerate([
                    {"path": self.path.name, "offset": 1}, {"offset": 1, "path": self.path.name},
                    {"path": self.path.name, "offset": 1}])]
                replies.extend([propose, answer(protocol, stream, text="Verified")])
                with backend(protocol, replies, captured, stream=stream) as url:
                    cfg = replace(self.checked, wire_api=protocol, stream=stream, base_url=url)
                    with closing(Tools(cfg, lambda question: approvals.append(question.split()[0]) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None, on_event=events.append)
                        history, done = agent.run("Fix the value")
                self.assertTrue(done)
                self.assertEqual(len(captured), 5)
                bodies = [request["body"] for request in captured]
                self.assertIn("Repeated inspection", prompt(bodies[2]))
                self.assertIn("run", tools_in(bodies[2]))
                self.assertIn("Repeated inspection", prompt(bodies[3]))
                self.assertNotIn("One response left", prompt(bodies[3]))
                self.assertEqual(tools_in(bodies[3]), {"edit_file", "edit_lines", "read_file"})
                self.assertIn("run", tools_in(bodies[4]))
                self.assertNotIn("Repeated inspection", prompt(bodies[4]))
                self.assertTrue(all(r["bytes"] <= cfg.max_context_bytes for r in captured))
                self.assertEqual(self.path.read_bytes(), b"after\n")
                self.assertEqual(approvals, ["RUN", "WRITE", "RUN", "RUN"])
                self.assertEqual([r["sprig_check"] for r in history if "sprig_check" in r],
                                 ["baseline", "edit-check", "acceptance"])
                self.assertNotIn("Repeated inspection", json.dumps(history))
                self.assertEqual(validate_history(history), history)
                snapshot = agent.runtime_snapshot()
                work = snapshot["work"]
                self.assertEqual((work["first_change_step"], work["repeated_inspection_rounds"]), (4, 2))
                self.assertEqual(work["repeat_focus_step"], 4)
                intervention, = [event for event in events if event.reason == "inspection_cycle"]
                self.assertIn("调查结果重复", runtime_label(intervention, chinese=True))
                self.assertIn("remaining 4", runtime_label(intervention))
                self.assertNotIn("one follow-up", runtime_label(intervention))
                self.assertEqual(work["inspection_calls"], 3)
                self.assertIn("2", work_label(snapshot, chinese=True).split("重复调查")[1])
                self.assertIn("repeated inspections 2", work_label(snapshot))
                self.assertNotIn("target.txt", json.dumps(snapshot))

    def test_one_focused_step_per_task_then_restore_tools_and_require_fresh_approval(self):
        names, approvals = [], []
        provider = ScriptedProvider([*(inspect(i) for i in range(5)),
                                     call("change", "edit_file", {
                                         "path": self.path.name, "old": "before", "new": "after"}),
                                     response()])

        def request(history, tools, on_text=None):
            names.append({item["function"]["name"] for item in tools})
            return ScriptedProvider.complete(provider, history, tools, on_text)

        provider.complete = request
        with closing(Tools(self.checked, lambda text: approvals.append(text.split()[0]) or len(approvals) == 1)) as tools:
            agent = Agent(self.checked, provider, tools, lambda _: None)
            _, done = agent.run("Fix the value")
        self.assertFalse(done)
        self.assertEqual([i for i, batch in enumerate(names, 1) if "grep" not in batch], [4])
        self.assertEqual(approvals[:2], ["RUN", "WRITE"])
        self.assertEqual(self.path.read_bytes(), b"before\n")
        self.assertTrue(agent.had_rejected_action)

    def test_same_query_different_contents_and_user_steering_are_not_a_loop(self):
        for mode in ("changed", "new guidance", "stale", "missing"):
            with self.subTest(mode=mode):
                self.path.write_bytes(b"before\n")
                pending = []

                def observe(event):
                    if event.phase != "tool" or event.tool != "read_file" or event.outcome != "completed":
                        return
                    if mode == "changed" or (mode == "stale" and event.step == 3):
                        self.path.write_text(f"updated at {event.step}", encoding="utf-8")
                    if mode == "new guidance" and event.step == 2:
                        pending.append("Review only")

                path = "missing.txt" if mode == "missing" else self.path.name
                provider = ScriptedProvider([*(inspect(i, path) for i in range(3)), response()])
                approvals = iter([True, False])
                with closing(Tools(self.checked, lambda _: next(approvals))) as tools:
                    agent = Agent(self.checked, provider, tools, lambda _: None, on_event=observe,
                                  receive_input=lambda: [pending.pop()] if pending else [])
                    agent.run("Inspect the file")
                self.assertNotIn(MARKER, provider.calls[3][0]["content"])
                if mode != "stale":
                    self.assertNotIn("Repeated inspection", provider.calls[3][0]["content"])
                self.assertEqual(agent.work_progress.repeated_inspection_rounds,
                                 {"new guidance": 1, "stale": 2}.get(mode, 0))

    def test_alternating_cycles_and_batch_order_are_distinct_and_bounded(self):
        def scan(sequence):
            progress = WorkProgress()
            for step, batch in enumerate(sequence, 1):
                requests = [("grep", {"pattern": item}, None) for item in batch]
                results = [{"role": "tool", "content": "constant"} for _ in batch]
                progress.inspection_batch(step, requests, results)
            n = len(sequence) + 1
            return progress.repetition(n), progress.should_refocus(n)

        self.assertEqual(scan(["a", "a"]), (1, False))
        self.assertEqual(scan(["b", "a", "a"]), (1, False))
        self.assertEqual(scan(["a", "b", "a"]), (0, False))
        self.assertEqual(scan(["a", "b"] * 2), (2, True))
        self.assertEqual(scan(["a", "b", "c"] * 2), (3, True))
        self.assertEqual(scan(["abc", "cba"]), (0, False))
        self.assertEqual(scan(["abc"] * 100), (1, True))
        self.assertEqual(scan(["a", "b", "c", "d"] * 2), (0, False))
        for name, args in (("run", {"argv": ["test"]}), ("read_file", {"image": True}),
                           ("edit_file", {}), ("job", {}), ("update_plan", {})):
            progress = WorkProgress()
            for step in (1, 2, 3):
                progress.inspection_batch(step, [("grep", {}, None), (name, args, None)],
                                          [{"role": "tool", "content": "identical"}] * 2)
            self.assertEqual(progress.repetition(4), 0)

    def test_alternating_reads_recheck_both_versions_and_do_not_execute_mixed_proposals(self):
        (self.root / "other.txt").write_bytes(b"other\n")
        mixed = call("edit", "edit_file", {"path": "new.txt", "old": "", "new": "unexpected"})
        mixed["tool_calls"].extend(call("cmd", "run", {"argv": [sys.executable, "-V"]})["tool_calls"])
        provider = ScriptedProvider([inspect(1), inspect(2, "other.txt"), inspect(3), inspect(4, "other.txt"),
                                     mixed, response()])
        approvals = []
        with closing(Tools(self.checked, lambda text: approvals.append(text) or len(approvals) == 1)) as tools:
            agent = Agent(self.checked, provider, tools, lambda _: None)
            history, done = agent.run("Investigate")
        self.assertFalse(done)
        shown = provider.calls[4][0]["content"]
        entries, _ = json.JSONDecoder().raw_decode(shown.split(MARKER)[1])
        self.assertEqual({r["path"] for r in entries}, {"other.txt", "target.txt"})
        self.assertEqual(agent.work_progress.repeat_focus_step, 5)
        self.assertTrue(agent.had_rejected_action)
        self.assertFalse((self.root / "new.txt").exists())
        skipped = [json.loads(row["content"])["skipped"] for row in history if row.get("tool_call_id") in {"cmd", "edit"}]
        self.assertEqual(skipped, [True, True])
        self.assertEqual(len(approvals), 2)  # Only the baseline and final check.

    def test_read_only_unchanged_negative_results_and_new_invocations(self):
        for mode in ("read_only", "no checks", "no visible lines"):
            with self.subTest(mode=mode):
                config = {"read_only": replace(self.cfg, read_only=True),
                          "no checks": self.cfg, "no visible lines": self.checked}[mode]
                reads = [call(str(i), "grep", {"pattern": "no_such_token"}) if mode == "no visible lines"
                         else inspect(i) for i in range(3)]
                provider = ScriptedProvider([*reads, response(), response()])
                approve = iter([True, False, False])
                with closing(Tools(config, lambda _: next(approve))) as tools:
                    agent = Agent(config, provider, tools, lambda _: None)
                    history, _ = agent.run("Read and report")
                    self.assertEqual(agent.work_progress.repeated_inspection_rounds, 2)
                    self.assertIsNone(agent.work_progress.repeat_focus_step)
                    self.assertIn("Repeated inspection", provider.calls[3][0]["content"])
                    self.assertNotIn(MARKER, provider.calls[3][0]["content"])
                    if mode != "no visible lines":
                        agent.run("A new question", history)
                        self.assertNotIn("Repeated inspection", provider.calls[-1][0]["content"])
                        self.assertEqual(agent.work_progress.repeated_inspection_rounds, 0)

    def test_unavailable_early_call_keeps_late_opportunity_unless_user_refuses(self):
        (self.root / "other.txt").write_bytes(b"other\n")
        (self.root / "image.png").write_bytes(raster())
        for refuse in (False, True):
            with self.subTest(refuse=refuse):
                self.path.write_bytes(b"before\n")
                approvals, events = [], []
                calls = [inspect(1), inspect(2, "other.txt"), inspect(3), inspect(4, "other.txt"),
                         call("not_offered", "grep", {"pattern": "again"}),
                         call("view", "read_file", {"path": "image.png", "image": True}) if refuse else inspect(6)]

                def propose(history, tools, on_text=None):
                    if calls:
                        return calls.pop(0)
                    if "One response left for check feedback" in history[0]["content"]:
                        return call("fix", "edit_file", {"path": self.path.name, "old": "before", "new": "after"})
                    return response("Review")

                provider = ScriptedProvider([])
                provider.complete = propose
                with closing(Tools(self.checked, lambda q: approvals.append(q) or not refuse or len(approvals) == 1)) as tools:
                    agent = Agent(self.checked, provider, tools, lambda _: None, on_event=events.append)
                    history, done = agent.run("Fix the value")
                self.assertEqual(done, not refuse)
                self.assertTrue(agent.had_rejected_action)  # No automatic advance to a queued task.
                self.assertTrue(json.loads(next(r["content"] for r in history
                                                if r.get("tool_call_id") == "not_offered"))["skipped"])
                self.assertEqual([e.step for e in events if e.reason == "inspection_cycle"], [5])
                self.assertEqual([e.step for e in events if e.reason == "repair_with_feedback"],
                                 [] if refuse else [7])
                self.assertEqual(self.path.read_bytes(), b"before\n" if refuse else b"after\n")
                self.assertEqual(len(approvals), 3 if refuse else 4)
