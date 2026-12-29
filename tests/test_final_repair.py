"""Final checked response after inspection. Real local HTTP, edits and checks."""

from contextlib import closing
import copy
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import request_size
from sprig_agent.provider import Provider
from sprig_agent.runtime import runtime_label
from sprig_agent.session import validate_history
from sprig_agent.tools import COMPACT_PATCH_FILES_SCHEMA, PATCH_FILES_SCHEMA, Tools
from tests.test_glob_protocols import answer
from tests.test_native_protocols import backend
from tests.test_tui import ScriptedProvider, call, response


MARKER = "Rechecked versions for observed lines only: "


def inspect(index, path="target.txt"):
    return call(f"read{index}", "read_file", {"path": path, "offset": 1})


def write():
    return call("edit", "edit_file", {"path": "target.txt", "old": "before", "new": "after"})


class FinalRepairTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "target.txt"
        self.path.write_bytes(b"before\n")
        self.check = (sys.executable, "-I", "-B", "-c",
                      "from pathlib import Path; assert Path('target.txt').read_bytes() == b'after\\n'")
        self.config = Config(self.root, "fixture", checks=(self.check,), check_before_task=True,
                             check_after_edit=True, max_steps=4, max_context_bytes=16384, proxy="direct")

    def test_three_protocols_only_offer_edits_on_last_request_and_verify_with_fresh_approval(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.path.write_bytes(b"before\n")
                requests, approvals, seen = [], [], []

                def propose(data):
                    prompt = (data["system"][0]["text"] if protocol == "messages" else
                              data["input" if protocol == "responses" else "messages"][0]["content"])
                    versions, _ = json.JSONDecoder().raw_decode(prompt.split(MARKER)[1])
                    entry, = versions
                    seen.append(entry)
                    edits = {"edits": [{"start_line": 1, "end_line": 1, "lines": ["after"]}]}
                    return answer(protocol, stream, calls=[("fix", "edit_lines", {**entry, **edits})])

                replies = [answer(protocol, stream, calls=[(f"r{i}", "read_file", {
                    "path": self.path.name, "offset": 1})]) for i in range(3)] + [propose]
                with backend(protocol, replies, requests, stream=stream) as url:
                    cfg = replace(self.config, wire_api=protocol, stream=stream, base_url=url)
                    with closing(Tools(cfg, lambda prompt: approvals.append(prompt) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        rows, done = agent.run("Fix the value using the fixed check")
                self.assertTrue(done)
                self.assertFalse(agent.had_rejected_action)
                self.assertEqual(self.path.read_bytes(), b"after\n")
                self.assertEqual(len(requests), 4)
                self.assertEqual(len(approvals), 3)
                self.assertEqual([row.get("sprig_check") for row in rows if "sprig_check" in row],
                                 ["baseline", "acceptance"])
                self.assertEqual(seen[0]["path"], self.path.name)
                self.assertNotIn(MARKER, json.dumps(rows))
                self.assertEqual(rows, validate_history(rows))
                for index, request in enumerate(requests):
                    self.assertLessEqual(request["bytes"], cfg.max_context_bytes)
                    names = {item.get("function", item)["name"] for item in request["body"]["tools"]}
                    if index == 3:
                        self.assertEqual(names, {"edit_file", "edit_lines"})
                    else:
                        self.assertIn("read_file", names)
                        self.assertNotIn(MARKER, json.dumps(request["body"]))

    def test_two_diagnostics_after_an_output_limit_allow_a_last_checked_edit_on_all_protocols(self):
        from tests.test_generation_options import output_limited

        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.path.write_bytes(b"before\n")
                requests, approvals = [], []
                command = {"argv": [sys.executable, "-I", "-B", "-c", "print('observed')"]}
                read = {"path": self.path.name, "offset": 1, "limit": 1}
                def proposal(data):
                    prompt = (data["system"][0]["text"] if protocol == "messages" else
                              data["input" if protocol == "responses" else "messages"][0]["content"])
                    names = {item.get("function", item)["name"] for item in data["tools"]}
                    if names != {"edit_lines", "edit_file"} or MARKER not in prompt:
                        return answer(protocol, stream, text="Insufficient evidence.")
                    source, = json.JSONDecoder().raw_decode(prompt.split(MARKER, 1)[1])[0]
                    return answer(protocol, stream, calls=[("final", "edit_lines", {
                        **source, "edits": [{"start_line": 1, "end_line": 1, "lines": ["after"]}]})])

                replies = [answer(protocol, stream, calls=[(f"r{i}", name, args)]) for i, (name, args) in enumerate((
                    ("read_file", read), ("list_files", {}), ("glob", {"pattern": "*.txt"}), ("read_file", read)))]
                replies.extend([output_limited(protocol, stream, (
                    "discarded", "edit_file", {"path": self.path.name, "old": "before", "new": "wrong"})),
                    answer(protocol, stream, calls=[("probe1", "run", command)]),
                    answer(protocol, stream, calls=[("probe2", "run", command), ("fresh", "read_file", read)]),
                    proposal])
                with backend(protocol, replies, requests, stream=stream) as url:
                    cfg = replace(self.config, wire_api=protocol, stream=stream, base_url=url, max_steps=8,
                                  recover_output_limit=True, max_tokens=4096, max_context_bytes=32768)
                    with closing(Tools(cfg, lambda prompt: approvals.append(prompt) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        history, done = agent.run("Implement the requested fix.")
                self.assertTrue(done)
                self.assertEqual(self.path.read_bytes(), b"after\n")
                self.assertEqual(len(requests), 8)
                self.assertEqual(len(approvals), 5)
                self.assertEqual([m["sprig_check"] for m in history if "sprig_check" in m], ["baseline", "acceptance"])
                self.assertNotIn("wrong", json.dumps(history))
                self.assertNotIn(MARKER, json.dumps(history))
                self.assertEqual(validate_history(history), history)
                self.assertTrue(all(r["bytes"] <= cfg.max_context_bytes for r in requests))
                self.assertIn("after investigation and a command", json.dumps(requests[-1]["body"]))

    def test_last_response_after_late_probes_can_use_fresh_source_but_never_requires_a_write(self):
        for case in ("settled", "early", "refused", "overflow", "stale", "old", "steered", "stopped"):
            with self.subTest(case=case):
                self.path.write_bytes(b"before\n")
                before = 2 if case == "early" else 3
                args = {"argv": [sys.executable, "-I", "-B", "-c",
                                 "print('x'*70000)" if case == "overflow" else "print('observed')"]}
                first = call("probe", "run", args)
                source = (call("fresh", "list_files", {}) if case == "old" else
                          call("fresh", "read_file", {"path": "target.txt", "offset": 1, "limit": 1}))
                first["tool_calls"].extend(source["tool_calls"])
                cfg = replace(self.config, max_steps=before + 2, max_context_bytes=32768, command_output_limit=2048)
                pending, approvals = [], []
                def approve(description):
                    approvals.append(description)
                    if len(approvals) == 2 and case == "steered":
                        pending.append("Review only")
                    return len(approvals) != 2 or case != "refused"
                def on_event(event):
                    if event.phase == "preparing" and event.step == cfg.max_steps and case == "stale":
                        self.path.write_bytes(b"changed externally\n")
                provider = Mock()
                replies = [inspect(i) for i in range(before)] + [first, response("Findings only.")]
                if case == "stopped":
                    replies[-1] = call("not_offered", "run", args)
                provider.complete.side_effect = replies
                with closing(Tools(cfg, approve)) as tools:
                    agent = Agent(cfg, provider, tools, lambda _: None, on_event=on_event,
                                  receive_input=lambda: [pending.pop()] if pending else [])
                    history, done = agent.run("Investigate and give findings")
                last = provider.complete.call_args.args
                offered = {schema["function"]["name"] for schema in last[1]}
                if case in ("settled", "stopped"):
                    self.assertEqual(offered, {"edit_lines", "edit_file"})
                    self.assertIn("after investigation and a command", last[0][0]["content"])
                else:
                    self.assertIn("grep", offered)
                self.assertNotIn(MARKER, json.dumps(history))
                self.assertEqual(self.path.read_bytes(), b"changed externally\n" if case == "stale" else b"before\n")
                self.assertFalse(done)
                if case == "stopped":
                    self.assertEqual(len(approvals), 2)
                    self.assertIn("skipped", history[-1]["content"])

    def test_rejection_never_authorizes_edits_or_verification(self):
        for approvals, body, marker in (([True, False], b"before\n", "baseline"),
                                        ([True, True, False], b"after\n", "acceptance")):
            with self.subTest(marker=marker):
                self.path.write_bytes(b"before\n")
                approve = Mock(side_effect=approvals)
                provider = ScriptedProvider([*(inspect(i) for i in range(3)), write()])
                with closing(Tools(self.config, approve)) as tools:
                    agent = Agent(self.config, provider, tools, lambda _: None)
                    rows, done = agent.run("Fix the value")
                self.assertIn(MARKER, provider.calls[-1][0]["content"])
                self.assertFalse(done)
                self.assertTrue(agent.had_rejected_action)
                self.assertEqual(approve.call_count, len(approvals))
                self.assertEqual(self.path.read_bytes(), body)
                self.assertEqual([row["sprig_check"] for row in rows if "sprig_check" in row][-1], marker)

    def test_multi_file_investigation_leaves_a_response_to_repair_a_failed_check(self):
        from tests.test_work_progress import READ_HINT

        (self.root / "helper.txt").write_bytes(b"other\n")
        check = (*self.check[:-1], "from pathlib import Path; body=Path('target.txt').read_bytes(); "
                 "print('intermediate-value-failed' if body==b'interim\\n' else 'checked'); "
                 "raise SystemExit(body!=b'after\\n')")
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.path.write_bytes(b"before\n")
                requests, events, ids = [], [], []

                def decide(data):
                    # This scripted client keeps exploring while broad discovery is available.
                    retry = "intermediate-value-failed" in json.dumps(data)
                    names = {tool.get("function", tool)["name"] for tool in data["tools"]}
                    if not retry and "grep" in names:
                        return answer(protocol, stream, calls=[("more", "read_file", {"path": "helper.txt"})])
                    prompt = (data["system"][0]["text"] if protocol == "messages" else
                              data["input" if protocol == "responses" else "messages"][0]["content"])
                    versions, _ = json.JSONDecoder().raw_decode(prompt.split(READ_HINT if retry else MARKER)[1])
                    target = next(row for row in versions if row["path"] == self.path.name)
                    ids.append(target["read_id"])
                    edit = {"start_line": 1, "end_line": 1, "lines": ["after" if retry else "interim"]}
                    return answer(protocol, stream, calls=[(f"fix{len(ids)}", "edit_lines",
                                                           {**target, "edits": [edit]})])

                replies = [answer(protocol, stream, calls=[(f"r{i}", "read_file", args)])
                           for i, args in enumerate(({"path": "helper.txt"}, {"path": self.path.name},
                                                     {"path": self.path.name, "line_numbers": True}))]
                approve = Mock(side_effect=[True] * 5)
                with backend(protocol, [*replies, decide, decide], requests, stream=stream) as url:
                    cfg = replace(self.config, wire_api=protocol, stream=stream, base_url=url, checks=(check,),
                                  max_steps=5, max_context_bytes=32768)
                    with closing(Tools(cfg, approve)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None, on_event=events.append)
                        history, done = agent.run("Fix the value using the fixed check")
                self.assertTrue(done)
                self.assertEqual(self.path.read_bytes(), b"after\n")
                self.assertEqual(len(set(ids)), 2)
                self.assertEqual(approve.call_count, 5)
                self.assertEqual([row["sprig_check"] for row in history if "sprig_check" in row],
                                 ["baseline", "edit-check", "acceptance"])
                self.assertEqual(agent.edit_check_status, "failed")
                self.assertNotIn(MARKER, json.dumps(history))
                self.assertEqual(history, validate_history(history))
                self.assertEqual(len(requests), 5)
                for index, request in enumerate(requests):
                    self.assertLessEqual(request["bytes"], cfg.max_context_bytes)
                    names = {tool.get("function", tool)["name"] for tool in request["body"]["tools"]}
                    if index == 3:
                        self.assertEqual(names, {"edit_file", "edit_lines", "patch_files", "read_file"})
                    else:
                        self.assertIn("grep", names)
                focused = [e for e in events if e.reason == "repair_with_feedback"]
                self.assertEqual([(e.phase, e.step) for e in focused], [("model", 4)])
                self.assertIn("留一轮修正", runtime_label(focused[0], chinese=True))

    def test_limit_after_inspection_uses_the_last_response_for_a_fresh_checked_edit(self):
        from tests.test_generation_options import output_limited

        requests = []
        replies = [answer("chat_completions", False, calls=[
            (f"read{i}", "read_file", {"path": self.path.name, "offset": 1})]) for i in range(3)]
        replies.append(output_limited("chat_completions", False, (
            "discarded", "edit_file", {"path": self.path.name, "old": "before", "new": "wrong"})))

        def propose(data):
            prompt = data["messages"][0]["content"]
            source, = json.JSONDecoder().raw_decode(prompt.split(MARKER, 1)[1])[0]
            return answer("chat_completions", False, calls=[("fresh", "edit_lines", {
                **source, "edits": [{"start_line": 1, "end_line": 1, "lines": ["after"]}]})])

        with backend("chat_completions", [*replies, propose], requests) as url:
            cfg = replace(self.config, base_url=url, max_steps=5, max_tokens=512, recover_output_limit=True)
            approve = Mock(side_effect=[True, True, True])
            with closing(Tools(cfg, approve)) as tools:
                history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Fix the value")
        self.assertTrue(done)
        self.assertEqual(len(requests), 5)
        prompt = requests[-1]["body"]["messages"][0]["content"]
        self.assertIn("edits[].lines", prompt)
        self.assertNotIn("together now", prompt)
        self.assertNotIn("wrong", json.dumps(history))
        self.assertEqual(approve.call_count, 3)
        self.assertEqual(self.path.read_bytes(), b"after\n")
        self.assertEqual(history[-2]["sprig_check"], "acceptance")
        self.assertEqual(history, validate_history(history))

    def test_targeted_read_still_leaves_the_last_response_for_a_checked_proposal(self):
        (self.root / "helper.txt").write_bytes(b"other\n")
        provider = ScriptedProvider([inspect(1), inspect(2, "helper.txt"), inspect(3), inspect(4), write()])
        cfg = replace(self.config, max_steps=5)
        approve = Mock(side_effect=[True] * 3)
        with closing(Tools(cfg, approve)) as tools:
            history, done = Agent(cfg, provider, tools, lambda _: None).run("Fix the value")
        self.assertTrue(done)
        self.assertIn("Use read_file for a specific missing fact", provider.calls[3][0]["content"])
        self.assertIn("Final response after investigation", provider.calls[4][0]["content"])
        self.assertEqual([row["sprig_check"] for row in history if "sprig_check" in row],
                         ["baseline", "acceptance"])
        self.assertEqual(approve.call_count, 3)

    def test_unavailable_inspection_does_not_reopen_reads_on_the_last_response(self):
        (self.root / "helper.txt").write_bytes(b"other\n")
        cfg = replace(self.config, max_steps=5)
        offered = []

        class Client(ScriptedProvider):
            def complete(self, messages, tools, **kwargs):
                names = {tool["function"]["name"] for tool in tools}
                offered.append(names)
                if len(offered) == cfg.max_steps:
                    return inspect(5) if "read_file" in names else write()
                return super().complete(messages, tools, **kwargs)

        more = call("more", "grep", {"query": "before"})
        provider = Client([inspect(1), inspect(2, "helper.txt"), inspect(3), more])
        approve = Mock(side_effect=[True] * 3)
        with closing(Tools(cfg, approve)) as tools:
            agent = Agent(cfg, provider, tools, lambda _: None)
            history, done = agent.run("Fix the value")
        self.assertEqual(offered[-2], {"edit_file", "edit_lines", "patch_files", "read_file"})
        self.assertTrue(json.loads(next(row["content"] for row in history
                                        if row.get("tool_call_id") == "more"))["skipped"])
        self.assertEqual(offered[-1], {"edit_file", "edit_lines", "patch_files"})
        self.assertTrue(done)
        self.assertEqual(self.path.read_bytes(), b"after\n")
        self.assertEqual(approve.call_count, 3)
        self.assertTrue(agent.had_rejected_action)  # The queue must still stop.
        self.assertEqual(history, validate_history(history))

    def test_skipped_feedback_batch_cannot_run_and_needs_a_fresh_final_proposal(self):
        (self.root / "helper.txt").write_bytes(b"other\n")
        (self.root / "AGENTS.md").write_text("Only update the target in this fixture.", encoding="utf-8")
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.path.write_bytes(b"before\n")
                requests = []
                replies = [answer(protocol, stream, calls=[(f"r{i}", "read_file", {"path": name})])
                           for i, name in enumerate((self.path.name, "helper.txt", self.path.name))]
                replies.append(answer(protocol, stream, calls=[
                    ("stale", "edit_file", {"path": self.path.name, "old": "before", "new": "stale"}),
                    ("blocked", "run", {"argv": list(self.check)})]))
                replies.append(answer(protocol, stream, calls=[
                    ("fresh", "edit_file", {"path": self.path.name, "old": "before", "new": "after"})]))
                confirm = Mock(side_effect=[True, True, True])
                with backend(protocol, replies, requests, stream=stream) as url:
                    cfg = replace(self.config, wire_api=protocol, stream=stream, base_url=url,
                                  max_steps=5, max_context_bytes=32768)
                    with closing(Tools(cfg, confirm)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        history, done = agent.run("Fix the value")
                self.assertEqual(len(requests), 5)
                for index in (3, 4):
                    data = requests[index]["body"]
                    prompt = (data["system"][0]["text"] if protocol == "messages" else
                              data["input" if protocol == "responses" else "messages"][0]["content"])
                    names = [t.get("function", t)["name"] for t in data["tools"]]
                    self.assertEqual(set(names), {"edit_file", "edit_lines", "patch_files"} |
                                     ({"read_file"} if index == 3 else set()))
                    self.assertIn("Available tools now: " + ", ".join(names), prompt)
                    self.assertNotIn("Use glob for filenames", prompt)
                    self.assertIn("Only update the target in this fixture.", prompt)
                    self.assertIn("Every write and command needs fresh user approval", prompt)
                    self.assertLessEqual(requests[index]["bytes"], cfg.max_context_bytes)
                self.assertTrue(done)
                self.assertTrue(agent.had_rejected_action)
                self.assertEqual(self.path.read_bytes(), b"after\n")
                self.assertEqual(confirm.call_count, 3)
                self.assertNotIn("stale", confirm.call_args_list[1].args[0])
                work = agent.runtime_snapshot()["work"]
                self.assertEqual(work["edit_outcomes"], {"skipped": 1, "changed": 1})
                self.assertEqual(work["unoffered_calls"], 1)
                self.assertEqual(work["unoffered_tools"], {"run": 1})
                self.assertEqual(work["approved_commands"], 0)
                self.assertIn("Use glob for filenames", history[0]["content"])
                self.assertEqual(history, validate_history(history))

    def test_skipped_feedback_preserves_steering_version_checks_and_refusal(self):
        helper = self.root / "helper.txt"
        cfg = replace(self.config, max_steps=5)
        for action in ("steer", "stale", "refuse"):
            with self.subTest(action=action):
                helper.write_bytes(b"other\n")
                self.path.write_bytes(b"before\n")
                pending = []

                def observe(event):
                    if event.step == 4 and event.phase == "tool" and event.outcome == "skipped":
                        if action == "steer":
                            pending.append("Investigate only")
                        elif action == "stale":
                            self.path.write_bytes(b"external\n")
                            helper.write_bytes(b"external\n")

                provider = ScriptedProvider([inspect(1), inspect(2, helper.name), inspect(3),
                                             call("blocked", "unknown_tool", {}),
                                             write() if action == "refuse" else inspect(5)])
                approve = Mock(side_effect=[True, False])
                with closing(Tools(cfg, approve)) as tools:
                    agent = Agent(cfg, provider, tools, lambda _: None, on_event=observe,
                                  receive_input=lambda: [pending.pop()] if pending else [])
                    history, done = agent.run("Fix the value")
                self.assertFalse(done)
                self.assertTrue(agent.had_rejected_action)
                self.assertIn(MARKER, provider.calls[3][0]["content"])
                self.assertEqual(MARKER in provider.calls[4][0]["content"], action == "refuse")
                if action == "steer":
                    self.assertEqual(provider.calls[4][-1]["content"], "Investigate only")
                self.assertEqual(approve.call_count, 2 if action == "refuse" else 1)
                self.assertEqual(self.path.read_bytes(), b"external\n" if action == "stale" else b"before\n")
                self.assertEqual(history, validate_history(history))

    def test_feedback_turn_never_authorizes_unavailable_tools_or_an_edit_check(self):
        (self.root / "helper.txt").write_bytes(b"other\n")
        cfg = replace(self.config, max_steps=5)
        for mixed in (True, False):
            with self.subTest(mixed=mixed):
                self.path.write_bytes(b"before\n")
                proposal = write()
                if mixed:
                    proposal["tool_calls"].extend(call("forbidden", "run", {"argv": list(self.check)})["tool_calls"])
                replies = [inspect(1), inspect(2, "helper.txt"), inspect(3), proposal]
                provider = ScriptedProvider(replies + ([inspect(5)] if mixed else []))
                approve = Mock(side_effect=[True] if mixed else [True, True, False])
                with closing(Tools(cfg, approve)) as tools:
                    agent = Agent(cfg, provider, tools, lambda _: None)
                    history, done = agent.run("Fix the value")
                self.assertFalse(done)
                self.assertTrue(agent.had_rejected_action)
                self.assertIn(MARKER, provider.calls[3][0]["content"])
                self.assertEqual(history, validate_history(history))
                if mixed:
                    approve.assert_called_once()
                    skipped = [row for row in history if row.get("tool_call_id") in {"edit", "forbidden"}]
                    self.assertEqual(len(skipped), 2)
                    self.assertTrue(all(json.loads(row["content"])["skipped"] for row in skipped))
                    self.assertEqual(self.path.read_bytes(), b"before\n")
                else:
                    self.assertEqual(approve.call_count, 3)
                    self.assertEqual(len(provider.calls), 4)
                    self.assertEqual(agent.edit_check_status, "blocked")
                    self.assertEqual(self.path.read_bytes(), b"after\n")

    def test_unavailable_sibling_blocks_batch_before_preflight_or_dispatch(self):
        for name in ("read_file", "run", "question", "patch_files", "lsp"):
            with self.subTest(tool=name):
                proposal = write()
                args = {"action": "rename"} if name == "lsp" else {"path": self.path.name}
                proposal["tool_calls"].extend(call("other", name, args)["tool_calls"])
                provider = ScriptedProvider([*(inspect(i) for i in range(3)), proposal])
                confirm, events = Mock(return_value=True), []
                with closing(Tools(self.config, confirm)) as tools:
                    agent = Agent(self.config, provider, tools, lambda _: None, on_event=events.append)
                    with patch.object(tools, "edit_batch", wraps=tools.edit_batch) as batch:
                        rows, done = agent.run("Fix the value")
                        self.assertEqual(batch.call_count, 3)
                self.assertFalse(done)
                confirm.assert_called_once()
                self.assertEqual(self.path.read_bytes(), b"before\n")
                self.assertTrue(agent.had_rejected_action)
                self.assertEqual([e.tool for e in events if e.outcome == "skipped"], ["edit_file", name])
                self.assertTrue(all(json.loads(row["content"])["skipped"] for row in rows[-2:]))
                self.assertEqual([row["tool_call_id"] for row in rows[-2:]], ["edit", "other"])
                work = agent.runtime_snapshot()["work"]
                self.assertEqual(work["edit_outcomes"], {"skipped": 2 if name in {"patch_files", "lsp"} else 1})
                self.assertEqual(work["unoffered_calls"], 1)
                self.assertIsNone(work["first_change_step"])
                self.assertIn("尚未提出编辑", runtime_label(next(
                    e for e in events if e.phase == "model" and e.step == 4), chinese=True))
                self.assertEqual(rows, validate_history(rows))

    def test_no_forced_edit_and_normal_tools_return_on_continuation(self):
        supplied = []

        class InspectProvider(ScriptedProvider):
            def complete(self, messages, tools, **kwargs):
                supplied.append({tool["function"]["name"] for tool in tools})
                return super().complete(messages, tools, **kwargs)

        other = self.root / "other.txt"
        other.write_bytes(b"unchanged\n")
        provider = InspectProvider([inspect(1), inspect(2, other.name), inspect(3),
                                    response("Insufficient evidence."), response("Review only.")])
        approve = Mock(side_effect=[True, True, True, False])
        with closing(Tools(self.config, approve)) as tools:
            agent = Agent(self.config, provider, tools, lambda _: None)
            rows, done = agent.run("Review the failure. Report findings only.")
            self.assertFalse(done)
            self.assertEqual(supplied[3], {"edit_lines", "edit_file", "patch_files"})
            self.assertEqual(self.path.read_bytes(), b"before\n")
            self.assertEqual(other.read_bytes(), b"unchanged\n")
            _, done = agent.run("Continue", rows)
            self.assertFalse(done)
            self.assertEqual(approve.call_count, 4)
        self.assertIn("read_file", supplied[4])
        self.assertIn("run", supplied[4])

    def test_focus_does_not_expand_a_tight_request_or_reuse_stale_or_hidden_versions(self):
        with closing(Tools(self.config, self.fail)) as tools:
            agent = Agent(self.config, None, tools, lambda _: None)
            agent.baseline_status = "failed"
            rows = [{"role": "system", "content": "system"}, {"role": "user", "content": "fix"}]
            for i in range(3):
                result = tools.execute("read_file", {"path": self.path.name, "offset": 1})
                rows.extend([inspect(i), {"role": "tool", "tool_call_id": f"read{i}",
                                         "content": json.dumps(result)}])
                agent.work_progress.observe(i + 1, "read_file", result)
            original = copy.deepcopy(rows)
            size = request_size(self.config, rows, agent.schemas)
            report = {"budget_bytes": 1, "within_budget": False, "before_bytes": size, "after_bytes": size}
            self.assertIsNone(agent._focus_repair(rows, report))
            self.assertEqual(rows, original)
            report["budget_bytes"] = size - 1
            selected = copy.deepcopy(rows)
            schemas = agent._focus_repair(selected, report)
            self.assertTrue(report["within_budget"])
            self.assertEqual(request_size(self.config, selected, schemas), report["after_bytes"])
            self.assertLess(report["after_bytes"], size)
            report["after_bytes"] = size
            self.path.write_bytes(b"changed\n")
            self.assertIsNone(agent._focus_repair(rows, report))
            self.path.write_bytes(b"before\n")
            (self.root / ".sprigignore").write_text(self.path.name + "\n", encoding="utf-8")
            self.assertIsNone(agent._focus_repair(rows, report))
            self.assertEqual(rows, original)

    def test_feedback_turn_requires_two_visible_current_paths_and_budget_for_both(self):
        helper = self.root / "helper.txt"
        helper.write_bytes(b"other\n")
        with closing(Tools(self.config, self.fail)) as tools:
            rows = [{"role": "system", "content": "system"}, {"role": "user", "content": "fix"}]
            for i, path in enumerate((self.path, self.path, helper)):
                result = tools.execute("read_file", {"path": path.name, "offset": 1})
                rows.extend([inspect(i, path.name), {"role": "tool", "tool_call_id": f"read{i}",
                                                    "content": json.dumps(result)}])

            def investigated(*disabled):
                agent = Agent(replace(self.config, disabled_tools=disabled), None, tools, lambda _: None)
                agent.baseline_status = "failed"
                for step in range(1, 4):
                    agent.work_progress.observe(step, "read_file", {})
                return agent

            for disabled in ("patch_files", "read_file"):
                self.assertIsNone(investigated(disabled)._focus_repair(rows, {}, with_feedback=True))
            agent = investigated()
            self.assertIsNone(agent._focus_repair(rows[:-2], {}, with_feedback=True))
            size = request_size(self.config, rows, agent.schemas)
            report = {"budget_bytes": size, "before_bytes": size, "after_bytes": size}
            selected = copy.deepcopy(rows)
            schemas = agent._focus_repair(selected, report, with_feedback=True)
            self.assertEqual(request_size(self.config, selected, schemas), report["after_bytes"])
            self.assertLess(report["after_bytes"], size)
            self.assertIn(PATCH_FILES_SCHEMA, schemas)
            reduced = [COMPACT_PATCH_FILES_SCHEMA if s == PATCH_FILES_SCHEMA else s for s in schemas]
            minimum = request_size(self.config, selected, reduced)
            compact = {"budget_bytes": minimum, "before_bytes": size, "after_bytes": size}
            self.assertEqual(agent._focus_repair(copy.deepcopy(rows), compact, with_feedback=True), reduced)
            self.assertEqual(compact["after_bytes"], minimum)
            tight = {"budget_bytes": minimum - 1, "before_bytes": size, "after_bytes": size}
            original = copy.deepcopy((rows, tight))
            self.assertIsNone(agent._focus_repair(rows, tight, with_feedback=True))
            self.assertEqual((rows, tight), original)
            helper.write_bytes(b"changed\n")
            self.assertIsNone(agent._focus_repair(rows, {}, with_feedback=True))
            helper.write_bytes(b"other\n")
            (self.root / ".sprigignore").write_text(helper.name + "\n", encoding="utf-8")
            self.assertIsNone(agent._focus_repair(rows, {}, with_feedback=True))
            self.assertEqual(rows, original[0])

    def test_only_initial_failed_investigation_qualifies(self):
        for reason in ("passed", "disabled", "brief", "action", "steer", "refused", "no_source", "edit_disabled"):
            with self.subTest(reason=reason):
                cfg = replace(self.config, check_after_edit=reason != "disabled",
                              disabled_tools=("edit_lines",) if reason == "edit_disabled" else ())
                with closing(Tools(cfg, self.fail)) as tools:
                    agent = Agent(cfg, None, tools, lambda _: None)
                    agent.baseline_status = "passed" if reason == "passed" else "failed"
                    agent.had_rejected_action = reason == "refused"
                    if reason == "action":
                        agent.work_progress.observe(1, "edit_file", {"approved": True, "changed": True})
                    if reason == "steer":
                        agent.work_progress.reset_inspections()
                    for i in range(3):
                        agent.work_progress.observe(1 if reason == "brief" else i + 2, "read_file", {})
                    result = tools.execute("read_file", {"path": self.path.name, "offset": 1})
                    rows = [{"role": "system", "content": "system"}, inspect(1),
                            {"role": "tool", "tool_call_id": "read1", "content": json.dumps(result)}]
                    if reason == "no_source":
                        tools.read_versions.clear()
                    self.assertIsNone(agent._focus_repair(rows, {}))
