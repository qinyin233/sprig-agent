"""A final diagnostic must leave room for a proposal or an evidence-based handoff."""

import json
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from itertools import product
from pathlib import Path
from unittest.mock import Mock

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_command_reads import probe, replacements
from tests.test_final_repair import MARKER
from tests.test_glob_protocols import answer
from tests.test_native_protocols import backend
from tests.test_tui import call, response


READ = {"path": "work.txt", "offset": 1}
OBSERVE = probe("print('unchanged')")
FAIL = probe("print('missing'); raise SystemExit(1)")


class DiagnosticBudgetTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.path = root / READ["path"]
        self.path.write_bytes(b"initial\n")
        check = (sys.executable, "-I", "-B", "-c",
                 "from pathlib import Path; raise SystemExit(Path('work.txt').read_bytes()!=b'repaired\\n')")
        self.cfg = Config(root, "local", checks=(check,), check_before_task=True,
                          check_after_edit=True, max_steps=6, max_context_bytes=32768, proxy="direct")

    def test_last_two_requests_after_diagnostics_keep_only_the_checked_options(self):
        for protocol, stream in product(("chat_completions", "responses", "messages"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.path.write_bytes(b"initial\n")
                approvals, captured = [], []

                def propose(body):
                    rows = replacements(body)
                    if len(rows) != 1 or MARKER not in repr(body):
                        return answer(protocol, stream, text="No source available")
                    self.assertNotEqual(rows[0]["read_id"], rows[0]["previous_read_id"])
                    return answer(protocol, stream, calls=[("edit", "edit_lines", {
                        "path": READ["path"], "read_id": rows[0]["read_id"],
                        "edits": [{"start_line": 1, "end_line": 1, "lines": ["repaired"]}]})])

                def send(name, tool, args):
                    return answer(protocol, stream, calls=[(name, tool, args)])

                replies = [send("r1", "read_file", READ), send("r2", "list_files", {}),
                           send("r3", "read_file", {**READ, "limit": 1}), send("p1", "run", FAIL),
                           send("p2", "run", OBSERVE), propose, answer(protocol, stream, text="Checked")]
                with backend(protocol, replies, captured, stream=stream) as url:
                    cfg = replace(self.cfg, wire_api=protocol, base_url=url, stream=stream, max_steps=len(replies))
                    with closing(Tools(cfg, lambda prompt: approvals.append(prompt) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        history, done = agent.run("Fix the failure")
                self.assertTrue(done)
                self.assertEqual(len(approvals), 6)
                self.assertEqual(self.path.read_bytes(), b"repaired\n")
                self.assertEqual(validate_history(history), history)
                self.assertEqual([m["sprig_check"] for m in history if "sprig_check" in m],
                                 ["baseline", "edit-check", "acceptance"])
                self.assertNotIn(MARKER, repr(history))
                self.assertEqual(len(captured), 7)
                self.assertTrue(all(r["bytes"] <= cfg.max_context_bytes for r in captured))
                names = [{t.get("function", t)["name"] for t in r["body"]["tools"]} for r in captured]
                self.assertIn("run", names[4])
                self.assertEqual(names[5], {"edit_lines", "edit_file", "read_file"})
                self.assertIn("run", names[6])

    def test_only_verified_complete_read_and_two_distinct_rounds_allow_last_proposal(self):
        for mode in ("findings", "declined_edit", "changed", "steered", "rejected", "failed_start",
                     "truncated", "no_read", "one_batch", "not_checked", "mixed", "empty", "fixed", "early"):
            with self.subTest(mode=mode):
                self.path.write_bytes(b"initial\n")
                approvals, pending = [], []
                source = call("r1", "read_file", READ) if mode != "no_read" else call("r1", "list_files", {})
                steps = [source, call("r2", "list_files", {}), call("r3", "glob", {"pattern": "*.txt"}),
                         call("p1", "run", OBSERVE)]
                if mode == "early":
                    steps.pop(2)
                last = OBSERVE
                if mode == "empty":
                    last = probe()
                if mode == "fixed":
                    last = {"argv": list(self.cfg.checks[0])}
                if mode == "truncated":
                    last = probe("print('m' * 80000)")
                if mode == "failed_start":
                    last = {"argv": [str(self.path.parent / "missing-binary")]}
                probe2 = call("p2", "run", last)
                if mode == "one_batch":
                    steps[-1]["tool_calls"].extend(probe2["tool_calls"])
                else:
                    steps.append(probe2)
                final = response("Remaining gap")
                if mode in ("declined_edit", "mixed"):
                    final = call("edit", "edit_file", {"path": READ["path"], "old": "initial", "new": "repaired"})
                    if mode == "mixed":
                        final["tool_calls"].extend(call("p3", "run", OBSERVE)["tool_calls"])
                steps.append(final)
                cfg = replace(self.cfg, max_steps=len(steps), check_after_edit=mode != "not_checked",
                              command_output_limit=2048)

                def approve(description):
                    approvals.append(description)
                    if len(approvals) == 3 and mode == "steered":
                        pending.append("Do not edit")
                    return not ((mode == "rejected" and len(approvals) == 3)
                                or (mode == "declined_edit" and len(approvals) == 4))

                def event(row):
                    if row.phase == "preparing" and row.step == cfg.max_steps and mode == "changed":
                        self.path.write_bytes(b"external\n")

                provider = Mock()
                provider.complete.side_effect = steps
                with closing(Tools(cfg, approve)) as tools:
                    agent = Agent(cfg, provider, tools, lambda _: None, on_event=event,
                                  receive_input=lambda: [pending.pop()] if pending else [])
                    history, done = agent.run("Check work and report gaps")
                self.assertFalse(done)
                self.assertEqual(self.path.read_bytes(), b"external\n" if mode == "changed" else b"initial\n")
                body, schemas = provider.complete.call_args.args
                offered = {s["function"]["name"] for s in schemas}
                if mode in ("findings", "declined_edit", "mixed"):
                    self.assertEqual(offered, {"edit_file", "edit_lines"})
                    self.assertIn("Only the listed file versions", body[0]["content"])
                    self.assertNotIn(MARKER, repr(history))
                    self.assertEqual(len(approvals), 4 if mode != "mixed" else 3)
                else:
                    self.assertIn("run", offered)
                    self.assertNotIn(MARKER, body[0]["content"])

    def test_targeted_read_on_penultimate_turn_can_reach_a_new_file(self):
        other = self.path.parent / "other.txt"
        other.write_bytes(b"another file\n")
        steps = [call("r1", "read_file", {"path": other.name, "offset": 1}), call("r2", "list_files", {}),
                 call("r3", "glob", {"pattern": "*.txt"}), call("p1", "run", OBSERVE), call("p2", "run", FAIL),
                 call("specific", "read_file", READ),
                 call("edit", "edit_file", {"path": self.path.name, "old": "initial", "new": "repaired"})]
        cfg = replace(self.cfg, max_steps=len(steps))
        provider, approvals = Mock(), []
        provider.complete.side_effect = steps
        with closing(Tools(cfg, lambda p: approvals.append(p) or True)) as tools:
            agent = Agent(cfg, provider, tools, lambda _: None)
            history, done = agent.run("Find and fix the failure")
        self.assertTrue(done)
        self.assertEqual(len(approvals), 5)
        self.assertEqual(self.path.read_bytes(), b"repaired\n")
        self.assertEqual(other.read_bytes(), b"another file\n")
        self.assertEqual(validate_history(history), history)
        prior, last = [item.args for item in provider.complete.call_args_list[-2:]]
        self.assertEqual({s["function"]["name"] for s in prior[1]}, {"edit_lines", "edit_file", "read_file"})
        self.assertIn("after investigation and a command", last[0][0]["content"])
        self.assertIn(self.path.name, last[0][0]["content"].split(MARKER)[1])
