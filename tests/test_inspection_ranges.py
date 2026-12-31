"""Use observed source before the last two requests, without changing history or approvals."""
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
from sprig_agent.context import request_size, visible_read_ranges
from sprig_agent.message_origin import application_origin
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_generation_options import output_limited
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import offered, tool_result
from tests.test_native_protocols import backend
from tests.test_tui import call


MARKER = "Visible line ranges by read_id: "
ORIGINAL = b"first\r\nbefore\r\nthird\r\nfourth\r\nfifth"


class InspectionRangesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.target = self.root / "target.txt"
        self.target.write_bytes(ORIGINAL)
        check = (sys.executable, "-I", "-B", "-c",
                 "from pathlib import Path; assert Path('target.txt').read_text().splitlines()[1]=='after'")
        self.cfg = Config(self.root, "fixture", checks=(check,), check_before_task=True,
                          check_after_edit=True, max_steps=8, max_context_bytes=32768, proxy="direct")

    def test_three_protocols_propose_from_visible_ranges_then_see_checked_result(self):
        for i in range(8):
            (self.root / f"other{i}.txt").write_bytes(b"unrelated match\n")
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.target.write_bytes(ORIGINAL)
                requests, approvals = [], []

                def propose(data):
                    last = data["input" if protocol == "responses" else "messages"][-1]
                    note = last["content"][-1]["text"] if protocol == "messages" else last["content"]
                    self.assertIn(MARKER, note)
                    self.assertIn("4 further", note)
                    self.assertNotIn("target.txt", note)
                    self.assertNotIn("fourth", note)
                    self.assertNotIn("sprig_origin", json.dumps(data))
                    ranges = json.loads(note.split(MARKER)[1])
                    identity, = ranges
                    self.assertEqual(ranges[identity], [[1, 3], [5, 5]])
                    return answer(protocol, stream, calls=[("change", "edit_lines", {
                        "path": self.target.name, "read_id": identity,
                        "edits": [{"start_line": 2, "end_line": 2, "lines": ["after"]}]})])

                replies = [answer(protocol, stream, calls=[(f"r{i}", name, args)])
                           for i, (name, args) in enumerate([
                               ("read_file", {"path": self.target.name, "ranges": [[1, 1], [5, 5]]}),
                               ("read_file", {"path": self.target.name, **(
                                   {"start_line": 2, "end_line": 3} if stream else {"offset": 2, "limit": 2})}),
                               ("grep", {"pattern": "unrelated"})])]
                replies.extend([propose, answer(protocol, stream, text="Checked")])
                with backend(protocol, replies, requests, stream=stream) as url:
                    cfg = replace(self.cfg, wire_api=protocol, stream=stream, base_url=url)
                    with closing(Tools(cfg, lambda text: approvals.append(text) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        history, done = agent.run("Change the second line and verify")
                self.assertTrue(done)
                self.assertEqual(agent.work_progress.first_change_step, 4)
                self.assertEqual(len(requests), 5)
                self.assertEqual(len(approvals), 4)
                self.assertEqual([row["sprig_check"] for row in history if "sprig_check" in row],
                                 ["baseline", "edit-check", "acceptance"])
                self.assertEqual(self.target.read_bytes(), b"first\r\nafter\r\nthird\r\nfourth\r\nfifth")
                self.assertIn("grep", {row.get("function", row)["name"] for row in requests[3]["body"]["tools"]})
                for i, request in enumerate(requests):
                    self.assertEqual(MARKER in json.dumps(request["body"]), i == 3)
                    self.assertLessEqual(request["bytes"], cfg.max_context_bytes)
                self.assertNotIn(MARKER, json.dumps(history))
                self.assertEqual(history, validate_history(history))

    def test_without_baseline_the_model_can_use_evidence_early_without_assuming_any_failure(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.target.write_bytes(ORIGINAL)
                requests, approvals = [], []

                def propose(data):
                    last = data["input" if protocol == "responses" else "messages"][-1]
                    note = last["content"][-1]["text"] if protocol == "messages" else last["content"]
                    self.assertIn(MARKER, note)
                    self.assertIn("No pre-task check", note)
                    self.assertNotIn("failed", note)
                    self.assertNotIn(self.target.name, note)
                    self.assertIn("4 further", note)
                    identity, = json.loads(note.split(MARKER)[1])
                    self.assertEqual(json.loads(note.split(MARKER)[1])[identity], [[1, 3]])
                    self.assertTrue({"read_file", "grep", "run_check", "edit_lines"} <= offered(data))
                    return answer(protocol, stream, calls=[("fix", "edit_lines", {
                        "path": self.target.name, "read_id": identity,
                        "edits": [{"start_line": 2, "end_line": 2, "lines": ["after"]}]})])

                replies = [answer(protocol, stream, calls=[(f"line{i}", "read_file",
                           {"path": self.target.name, "offset": i, "limit": 1})]) for i in range(1, 4)]
                replies.extend([propose, answer(protocol, stream, text="Checked")])
                with backend(protocol, replies, requests, stream=stream) as url:
                    cfg = replace(self.cfg, wire_api=protocol, stream=stream, base_url=url,
                                  check_before_task=False, model_commands="checks-only" if stream else "ask")
                    with closing(Tools(cfg, lambda p: approvals.append(p.split()[0]) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        history, done = agent.run("Change the second line and verify")
                self.assertTrue(done)
                self.assertEqual(agent.baseline_status, "not_run")
                self.assertEqual(agent.work_progress.first_change_step, 4)
                self.assertEqual(len(requests), 5)
                self.assertEqual(approvals, ["WRITE", "RUN", "RUN"])
                self.assertEqual([r["sprig_check"] for r in history if "sprig_check" in r],
                                 ["edit-check", "acceptance"])
                self.assertEqual(self.target.read_bytes(), ORIGINAL.replace(b"before", b"after"))
                self.assertTrue(all(r["bytes"] <= cfg.max_context_bytes for r in requests))
                self.assertEqual([i for i, r in enumerate(requests) if MARKER in json.dumps(r["body"])], [3])
                self.assertNotIn(MARKER, json.dumps(history))
                self.assertEqual(history, validate_history(history))

    def test_inspection_after_cutoff_keeps_verified_ranges_for_one_checked_change(self):
        def read(line):
            return f"line{line}", "read_file", {"path": self.target.name, "offset": line, "limit": 1}

        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.target.write_bytes(ORIGINAL)
                requests, approvals = [], []

                def propose(data):
                    observed = next(row for row in values(data)
                                    if row.get("path") == self.target.name and "before" in row.get("content", ""))
                    return answer(protocol, stream, calls=[("fix", "edit_lines", {
                        "path": self.target.name, "read_id": observed["read_id"],
                        "edits": [{"start_line": 2, "end_line": 2, "lines": ["after"]}]})])

                replies = [answer(protocol, stream, calls=[read(1)]),
                           output_limited(protocol, stream, ("discard", "edit_file", {
                               "path": self.target.name, "old": "first", "new": "discarded-proposal"})),
                           answer(protocol, stream, calls=[read(2), read(5)]),
                           propose, answer(protocol, stream, text="Checked")]
                with backend(protocol, replies, requests, stream=stream) as url:
                    cfg = replace(self.cfg, wire_api=protocol, stream=stream, base_url=url, check_before_task=False,
                                  focus_after_inspections=2, max_tokens=2048, recover_output_limit=True)
                    with closing(Tools(cfg, lambda text: approvals.append(text.split()[0]) or True)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Fix the second line")
                self.assertTrue(done)
                self.assertEqual(approvals, ["WRITE", "RUN", "RUN"])
                self.assertEqual(self.target.read_bytes(), ORIGINAL.replace(b"before", b"after"))
                self.assertEqual([i for i, r in enumerate(requests) if MARKER in json.dumps(r["body"])], [3])
                body = requests[3]["body"]
                last = body["input" if protocol == "responses" else "messages"][-1]["content"]
                note = last[-1]["text"] if protocol == "messages" else last
                identity = tool_result(history, "line2")["read_id"]
                self.assertEqual(json.loads(note.split(MARKER)[1]), {identity: [[1, 2], [5, 5]]})
                self.assertNotIn("Propose related changes together", json.dumps(body))
                self.assertEqual([i for i, r in enumerate(requests) if "one small complete change" in json.dumps(r)], [3])
                self.assertNotIn("discarded-proposal", json.dumps([history, requests]))
                self.assertNotIn(MARKER, json.dumps(history))

    def test_foreground_probe_then_three_inspections_index_only_newly_read_lines(self):
        def read(line):
            return f"line{line}", "read_file", {"path": self.target.name, "offset": line, "limit": 1}

        probe = {"argv": [sys.executable, "-I", "-B", "-c",
                          "from pathlib import Path; print(Path('target.txt').read_text().splitlines()[1])"]}
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.target.write_bytes(ORIGINAL)
                requests, approvals = [], []

                def propose(data):
                    latest = next(row for row in values(data)
                                  if row.get("path") == self.target.name and "before" in row.get("content", ""))
                    return answer(protocol, stream, calls=[("fix", "edit_lines", {
                        "path": self.target.name, "read_id": latest["read_id"],
                        "edits": [{"start_line": 2, "end_line": 2, "lines": ["after"]}]})])

                batches = [[read(5)], [("probe", "run", probe), read(1)], [read(2)], [read(3)]]
                replies = [answer(protocol, stream, calls=batch) for batch in batches]
                replies.extend([propose, answer(protocol, stream, text="Checked")])
                with backend(protocol, replies, requests, stream=stream) as url:
                    cfg = replace(self.cfg, wire_api=protocol, stream=stream, base_url=url)
                    with closing(Tools(cfg, lambda text: approvals.append(text.split()[0]) or True)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Fix the second line")
                self.assertTrue(done)
                self.assertEqual(approvals, ["RUN", "RUN", "WRITE", "RUN", "RUN"])
                self.assertEqual(tool_result(history, "probe")["returncode"], 0)
                self.assertEqual(self.target.read_bytes(), ORIGINAL.replace(b"before", b"after"))
                self.assertEqual([i for i, row in enumerate(requests, 1) if MARKER in json.dumps(row["body"])], [5])
                body = requests[4]["body"]
                self.assertTrue({"run", "read_file", "grep", "edit_lines"} <= offered(body))
                last = body["input" if protocol == "responses" else "messages"][-1]
                note = last["content"][-1]["text"] if protocol == "messages" else last["content"]
                self.assertNotIn("Baseline failed.", note)
                current = tool_result(history, "line1")["read_id"]
                self.assertNotEqual(current, tool_result(history, "line5")["read_id"])
                self.assertEqual(json.loads(note.split(MARKER)[1]), {current: [[1, 3]]})
                self.assertTrue(all(row["bytes"] <= cfg.max_context_bytes for row in requests))
                self.assertNotIn(MARKER, json.dumps(history))
                self.assertEqual(history, validate_history(history))

    def test_probe_advice_requires_settled_current_evidence_and_never_narrows_tools(self):
        other = self.root / "other.txt"
        other.write_bytes(b"other file\n")
        for case in ("settled", "declined", "overflow", "steered", "stale"):
            with self.subTest(case=case):
                command = "print('x'*80000)" if case == "overflow" else "pass"
                cfg = replace(self.cfg, max_steps=6, command_output_limit=4000)
                pending = []
                approvals = []

                def approve(prompt):
                    approvals.append(prompt.split()[0])
                    if len(approvals) == 2 and case == "steered":
                        pending.append("Review only")
                    return len(approvals) != 2 or case != "declined"

                def on_event(event):
                    if case == "stale" and event.phase == "preparing" and event.step == 4:
                        for path in (self.target, other):
                            path.write_bytes(path.read_bytes() + b"\nexternal change\n")

                provider = Mock()
                first = call("probe", "run", {"argv": [sys.executable, "-I", "-B", "-c", command]})
                first["tool_calls"].extend(call("extra", "read_file", {"path": other.name})["tool_calls"])
                provider.complete.side_effect = [first, *(call(f"r{i}", "read_file", {
                    "path": self.target.name, "offset": i, "limit": 1}) for i in range(1, 6))]
                with closing(Tools(cfg, approve)) as tools:
                    agent = Agent(cfg, provider, tools, lambda _: None, on_event=on_event,
                                  receive_input=lambda: [pending.pop()] if pending else [])
                    history, done = agent.run("Investigate")
                self.assertFalse(done)
                self.assertEqual(approvals, ["RUN", "RUN"])
                self.assertEqual(provider.complete.call_count, 6)
                requests = provider.complete.call_args_list
                indices = [i for i, req in enumerate(requests, 1) if MARKER in json.dumps(req.args[0])]
                self.assertEqual(indices, [4] if case == "settled" else [])
                for req in requests[-2:]:
                    self.assertIn("grep", offered({"tools": req.args[1]}))
                if case == "overflow":
                    self.assertTrue(tool_result(history, "probe")["output_limited"])
                if case == "steered":
                    self.assertIn("Review only", json.dumps(history))
                if case == "stale":
                    self.assertIn(b"external change", self.target.read_bytes())

    def investigated(self, cfg):
        tools = Tools(cfg, self.fail)
        self.addCleanup(tools.close)
        agent = Agent(cfg, None, tools, lambda _: None)
        agent.baseline_status = "failed"
        rows = [{"role": "system", "content": "system"}, {"role": "user", "content": "inspect"}]
        for i, (name, args) in enumerate([
                ("read_file", {"path": self.target.name, "ranges": [[5, 9]], "clip_eof": True}),
                ("grep", {"pattern": "before", "output_mode": "windows", "context": 1}),
                ("grep", {"pattern": "fourth"})], 1):
            result = tools.execute(name, args)
            self.assertNotIn("error", result)
            rows.extend([call(str(i), name, args),
                         {"role": "tool", "tool_call_id": str(i), "content": json.dumps(result)}])
            agent.work_progress.observe(i, name, result)
        return agent, rows

    def test_only_complete_windows_in_closed_groups_of_the_current_request_count(self):
        agent, rows = self.investigated(self.cfg)
        latest = json.loads(rows[-1]["content"])
        self.assertIn("match_reads", latest)
        identity = latest["match_reads"][0]["read_id"]

        def spans(history):
            return {key[2]: value for key, value in visible_read_ranges(history, agent._check_cancelled)}

        self.assertEqual(spans(rows), {identity: [[1, 3], [5, 5]]})
        for flag in ("context_elided", "context_retained", "line_truncated", "interrupted", "window_omitted"):
            selected = copy.deepcopy(rows)
            result = json.loads(rows[5]["content"])
            result["files"][0][flag] = True
            selected[5]["content"] = json.dumps(result)
            self.assertEqual(spans(selected), {identity: [[5, 5]]}, flag)
        for change in ({"content": "5: missing\n6: invented\n"}, {"range_complete": False}, {"ranges": [[4, 5]]}):
            selected = copy.deepcopy(rows)
            selected[3]["content"] = json.dumps({**json.loads(rows[3]["content"]), **change})
            self.assertEqual(spans(selected), {identity: [[1, 3]]})
        self.assertEqual(spans([*rows, {"role": "user", "content": "new task"}]), {})
        rows[4]["tool_calls"].append(call("other", "read_file", {"path": "other"})["tool_calls"][0])
        self.assertEqual(spans(rows), {identity: [[5, 5]]})

    def test_projection_respects_wire_limits_and_never_changes_the_receipts(self):
        for protocol in ("chat_completions", "messages", "responses"):
            cfg = replace(self.cfg, wire_api=protocol)
            agent, rows = self.investigated(cfg)
            size = request_size(cfg, rows, agent.schemas)
            report = dict(budget_bytes=cfg.max_context_bytes, before_bytes=size, after_bytes=size,
                          compaction_triggered=False)
            sent = copy.deepcopy(rows)
            fitted = dict(report)
            versions = agent.tools.read_versions.snapshot()
            agent._show_inspected_ranges(sent, fitted, agent.schemas, 2)
            self.assertTrue(application_origin(sent[-1]))
            self.assertEqual(sent[:-1], rows)
            expected = request_size(cfg, sent, agent.schemas)
            self.assertEqual(fitted["after_bytes"], expected)
            self.assertEqual(fitted["before_bytes"], expected)
            for compact in (False, True):
                agent.compact_context = compact
                agent.config = replace(cfg, max_context_bytes=2 * (expected - 1), context_trigger_ratio=.5)
                budget = agent.config.max_context_bytes if compact else expected - 1
                selected = copy.deepcopy(rows)
                tight = dict(report, budget_bytes=budget)
                agent._show_inspected_ranges(selected, tight, agent.schemas, 2)
                self.assertEqual(selected, rows)
                self.assertEqual(tight, dict(report, budget_bytes=budget))
            self.assertEqual(versions, agent.tools.read_versions.snapshot())

    def test_do_not_resurface_stale_or_private_sources_or_override_user_decisions(self):
        agent, rows = self.investigated(self.cfg)

        def absent(remaining=3, schemas=None):
            selected = copy.deepcopy(rows)
            agent._show_inspected_ranges(selected, {}, agent.schemas if schemas is None else schemas, remaining)
            self.assertEqual(rows, selected)

        for remaining in (0, 1, 5):
            absent(remaining)
        absent(schemas=[tool for tool in agent.schemas if tool["function"]["name"] != "edit_lines"])
        self.target.write_bytes(ORIGINAL + b"changed after last read")
        absent()
        self.target.write_bytes(ORIGINAL)
        rules = self.root / ".sprigignore"
        rules.write_text("target.txt\n", encoding="utf8")
        absent()
        rules.unlink()
        agent.had_rejected_action = True
        absent()
        agent.had_rejected_action = False
        agent.baseline_status = "passed"
        absent()
        agent.baseline_status = "failed"
        for overrides in (dict(read_only=True, checks=(), check_after_edit=False, check_before_task=False),
                          dict(check_after_edit=False), dict(check_before_task=False)):
            agent.config = replace(self.cfg, **overrides)
            absent()
        agent.config = self.cfg
        agent.work_progress.reset_inspections()
        for step in range(4, 7):
            agent.work_progress.observe(step, "read_file", {})
        absent()
        agent, rows = self.investigated(self.cfg)
        agent.tools.read_versions.clear()
        absent()

    def test_unverified_advice_needs_current_windows_and_uninterrupted_inspection(self):
        cfg = replace(self.cfg, check_before_task=False)
        for condition in ("live", "moved", "command", "changed", "disabled", "ignored", "guidance", "denied", "budget"):
            with self.subTest(condition=condition):
                self.target.write_bytes(ORIGINAL)
                agent, rows = self.investigated(cfg)
                agent.baseline_status = "not_run"
                if condition == "moved":
                    rows = rows[:2]
                if condition == "command":
                    agent.work_progress.reset_inspections(after_command=True)
                    for i in range(4, 7):
                        agent.work_progress.observe(i, "read_file", {})
                if condition == "changed":
                    self.target.write_bytes(ORIGINAL + b"other")
                if condition == "disabled":
                    agent.config = replace(cfg, check_after_edit=False)
                if condition == "guidance":
                    rows.append({"role": "user", "content": "New task"})
                if condition == "denied":
                    agent.had_rejected_action = True
                rules = self.root / ".sprigignore"
                if condition == "ignored":
                    rules.write_bytes(b"target.txt\n")
                size = request_size(cfg, rows, agent.schemas)
                report = dict(budget_bytes=size if condition == "budget" else cfg.max_context_bytes,
                              before_bytes=size, after_bytes=size, compaction_triggered=False)
                agent._show_inspected_ranges(rows, report, agent.schemas, 3)
                self.assertEqual(MARKER in json.dumps(rows), condition == "live")
                self.assertEqual(report["after_bytes"], request_size(cfg, rows, agent.schemas))
                rules.unlink(missing_ok=True)
