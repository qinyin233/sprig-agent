"""An optional, single focused response after useful source inspection."""

from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from jsonschema import Draft202012Validator

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.configuration_schema import configuration_schema
from sprig_agent.provider import Provider
from sprig_agent.runtime import runtime_label, work_label
from sprig_agent.session import validate_history
from sprig_agent.settings import load_settings, public_config
from sprig_agent.tools import Tools
from tests.test_command_reads import probe
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import offered, tool_result
from tests.test_native_protocols import backend
from tests import test_settings as settings
from tests.test_tui import ScriptedProvider, call, response


MARK = "Focused response after"
CHECK = ("from pathlib import Path; "
         "raise SystemExit(Path('one.txt').read_bytes()!=b'alpha\\ndone\\n')")


class InspectionSettingsTests(unittest.TestCase):
    setUp = settings.SettingsTests.setUp
    resolve = settings.SettingsTests.resolve
    write = settings.SettingsTests.write
    invoke = settings.SettingsTests.invoke

    def test_default_profile_cli_session_and_project_boundaries(self):
        cfg = Config(self.root, "fixture")
        self.assertEqual(cfg.focus_after_inspections, 0)
        self.assertNotIn("focus_after_inspections", cfg.binding())
        self.write('[agent]\nfocus_after_inspections = 6\n[profiles.short.agent]\nfocus_after_inspections = 2\n')
        source = load_settings(self.path)
        picked, details = self.resolve(source, model="fixture", profile="short")
        self.assertEqual(public_config(picked, details)["agent"]["focus_after_inspections"], 2)
        self.assertEqual(picked.binding()["focus_after_inspections"], 2)
        self.assertEqual(dict(picked.setting_sources)["focus_after_inspections"], "profile")
        project = self.write('[agent]\nfocus_after_inspections=0', self.parent / "ignored.toml")
        with self.assertRaisesRegex(ValueError, "project configuration cannot set agent.focus_after_inspections"):
            source.with_project(project)
        code, out, err = self.invoke(["--show-config", "--config", str(self.path), "--profile", "short",
                                      "--focus-after-inspections", "0", "--model", "fixture"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["agent"]["focus_after_inspections"], 0)

    def test_invalid_values_and_unused_profiles_are_rejected(self):
        schema = Draft202012Validator(configuration_schema())
        for index, value in enumerate((0, 1, 3, 100, -1, 101, False, 1.25, "4")):
            valid = type(value) is int and 0 <= value <= 100
            self.assertEqual(schema.is_valid({"agent": {"focus_after_inspections": value}}), valid)
            path = self.write("[profiles.disabled.agent]\nfocus_after_inspections=" + json.dumps(value),
                              self.parent / f"focus{index}.toml")
            if valid:
                self.assertEqual(Config(self.root, "m", focus_after_inspections=value).focus_after_inspections, value)
                load_settings(path)
            else:
                with self.assertRaisesRegex(ValueError, "values withheld"):
                    load_settings(path)
                with self.assertRaisesRegex(ValueError, "focus_after_inspections"):
                    Config(self.root, "m", focus_after_inspections=value)


class InvestigationBudgetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / "one.txt").write_bytes(b"alpha\nold\n")
        (self.root / "two.txt").write_bytes(b"other\n")
        self.cfg = Config(self.root, "fixture", focus_after_inspections=3, max_steps=8,
                          proxy="direct", max_context_bytes=32768)

    def test_a_single_checkpoint_with_verified_intervals_and_separate_checks_all_protocols(self):
        for api, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(api=api, stream=stream):
                (self.root / "one.txt").write_bytes(b"alpha\nold\n")
                requests, approvals, events = [], [], []

                def propose(body):
                    last = body["input" if api == "responses" else "messages"][-1]
                    instruction = last["content"][-1]["text"] if api == "messages" else last["content"]
                    self.assertIn(MARK + " 3 inspection rounds", instruction)
                    self.assertIn("4 further", instruction)
                    self.assertNotIn("Baseline failed", instruction)
                    self.assertIn("fresh approval", instruction)
                    self.assertIn("For a review", instruction)
                    self.assertTrue({"read_file", "edit_file", "edit_lines", "patch_files",
                                     "run", "grep", "run_check", "project_map"} <= offered(body))
                    self.assertNotIn("one.txt", instruction)
                    self.assertNotIn("two.txt", instruction)
                    coverage = json.loads(instruction.split("Visible line ranges by read_id: ")[1])
                    indexed = {r["path"]: r for r in values(body) if r.get("content")
                               and isinstance(r.get("path"), str) and isinstance(r.get("read_id"), str)}
                    self.assertEqual(coverage[indexed["one.txt"]["read_id"]], [[1, 2]])
                    self.assertEqual(coverage[indexed["two.txt"]["read_id"]], [[1, 1]])
                    target = indexed["one.txt"]
                    self.assertIn(target["read_id"], [r.get("read_id") for r in values(body) if r.get("content")])
                    return answer(api, stream, calls=[("change", "edit_lines", {"path": target["path"],
                                  "read_id": target["read_id"], "edits": [{"start_line": 2, "end_line": 2,
                                                                          "lines": ["done"]}]})])

                replies = [answer(api, stream, calls=[(f"r{i}", "read_file", args)]) for i, args in enumerate((
                           {"path": "one.txt", "limit": 1}, {"path": "two.txt"}, {"path": "one.txt", "offset": 2}))]
                replies.extend([propose, answer(api, stream, text="Checked")])
                with backend(api, replies, requests, stream=stream) as url:
                    cfg = replace(self.cfg, wire_api=api, stream=stream, base_url=url, check_after_edit=True,
                                  checks=(tuple(probe(CHECK)["argv"]),))
                    with closing(Tools(cfg, lambda p: approvals.append(p.split()[0]) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None, on_event=events.append)
                        history, done = agent.run("Fix the value")
                self.assertTrue(done)
                self.assertEqual([i for i, row in enumerate(requests) if MARK in repr(row)], [3])
                self.assertEqual(len(requests), 5)
                self.assertTrue(all(r["bytes"] <= cfg.max_context_bytes for r in requests))
                self.assertIn("grep", offered(requests[4]["body"]))
                self.assertEqual(approvals, ["WRITE", "RUN", "RUN"])
                self.assertNotIn(MARK, json.dumps(history))
                self.assertEqual(history, validate_history(history))
                work = agent.runtime_snapshot()["work"]
                self.assertEqual(work["inspection_focus_step"], 4)
                self.assertIsNone(work["repeat_focus_step"])
                event, = [e for e in events if e.reason == "inspection_focus"]
                self.assertIn("集中", runtime_label(event, chinese=True))
                self.assertIn("step 4", work_label(agent.runtime_snapshot()))
                self.assertEqual(work["first_change_step"], 4)

    def read(self, i, *, path="one.txt"):
        return call(f"read{i}", "read_file", {"path": path, "offset": 1 + (i % 2), "limit": 1})

    def test_targeted_read_without_tool_withdrawal_or_second_intervention(self):
        cfg = replace(self.cfg, focus_after_inspections=1)
        provider = ScriptedProvider([self.read(i) for i in range(5)] + [response()])
        schemas = []
        complete = provider.complete

        def capture(messages, tools, on_text=None):
            schemas.append(offered({"tools": tools}))
            return complete(messages, tools, on_text)

        provider.complete = capture
        with closing(Tools(cfg, self.fail)) as tools:
            agent = Agent(cfg, provider, tools, lambda _: None)
            history, done = agent.run("Review only")
        self.assertTrue(done)
        self.assertTrue({"read_file", "edit_lines", "edit_file", "run", "grep"} <= schemas[1])
        self.assertTrue(all(names == schemas[0] for names in schemas))
        self.assertEqual([i for i, data in enumerate(provider.calls) if MARK in repr(data)], [1])
        self.assertIn("old", tool_result(history, "read1")["content"])
        self.assertIsNone(agent.work_progress.repeat_focus_step)
        self.assertNotIn(MARK, repr(history))

    def test_no_sibling_can_run_when_a_focused_response_includes_an_unavailable_tool(self):
        cfg = replace(self.cfg, focus_after_inspections=1, model_commands="checks-only")
        unsafe = call("try", "edit_file", {"path": "one.txt", "old": "old", "new": "unapproved"})
        unsafe["tool_calls"].extend(call("other", "run", probe("print(1)"))["tool_calls"])
        provider = ScriptedProvider([self.read(1), unsafe, response()])
        with closing(Tools(cfg, self.fail)) as tools:
            agent = Agent(cfg, provider, tools, lambda _: None)
            history, _ = agent.run("Modify")
        self.assertTrue(agent.had_rejected_action)
        for key in ("try", "other"):
            self.assertTrue(tool_result(history, key)["skipped"])
        self.assertEqual((self.root / "one.txt").read_bytes(), b"alpha\nold\n")
        self.assertNotIn(MARK, repr(provider.calls[-1]))

    def test_decline_an_edit_or_steer_without_a_write(self):
        for action in ("decline", "steer", "cancel"):
            with self.subTest(action=action):
                stop = threading.Event()
                pending, approvals = [], []
                provider = ScriptedProvider([self.read(0), self.read(1),
                                             call("change", "edit_file", {"path": "one.txt",
                                                  "old": "old", "new": "done"}) if action == "decline" else response(),
                                             response()])
                cfg = replace(self.cfg, focus_after_inspections=2)

                def observe(event):
                    if event.phase == "model" and event.reason == "inspection_focus":
                        if action == "cancel":
                            stop.set()
                        if action == "steer":
                            pending.append("Just report")

                with closing(Tools(cfg, lambda q: approvals.append(q) or False, stop)) as tools:
                    agent = Agent(cfg, provider, tools, lambda _: None, on_event=observe, cancel_event=stop,
                                  receive_input=lambda: [pending.pop()] if pending else [])
                    if action == "cancel":
                        with self.assertRaises(KeyboardInterrupt):
                            agent.run("Update")
                        self.assertEqual(len(provider.calls), 2)
                    else:
                        history, _ = agent.run("Update")
                        self.assertEqual(history, validate_history(history))
                        if action == "steer":
                            self.assertIn("Just report", repr(history))
                        else:
                            self.assertFalse(tool_result(history, "change")["approved"])
                self.assertEqual(len(approvals), int(action == "decline"))
                self.assertEqual((self.root / "one.txt").read_bytes(), b"alpha\nold\n")

    def test_short_budget_or_missing_current_evidence_keeps_normal_tools(self):
        for case in ("short", "off", "readonly", "no_lines", "stale", "private", "disabled", "guided", "bad_read"):
            with self.subTest(case=case):
                path = self.root / "one.txt"
                path.write_bytes(b"alpha\nold\n")
                pending = []
                ignore = self.root / ".sprigignore"
                cfg = replace(self.cfg, max_steps=3 if case == "short" else 8, read_only=case == "readonly",
                              focus_after_inspections=0 if case == "off" else 1,
                              disabled_tools=("edit_lines",) if case == "disabled" else ())

                def on_event(event):
                    if event.phase == "preparing" and event.step == 2:
                        if case == "stale":
                            path.write_bytes(b"new\n")
                        if case == "private":
                            ignore.write_bytes(b"one.txt\n")
                    if event.phase == "tool" and event.outcome == "completed" and case == "guided":
                        pending.append("Findings only")

                first = call("first", "grep", {"pattern": "absent"}) if case == "no_lines" else self.read(
                    0, path="absent" if case == "bad_read" else "one.txt")
                provider = ScriptedProvider([first, response()])
                with closing(Tools(cfg, self.fail)) as tools:
                    agent = Agent(cfg, provider, tools, lambda _: None, on_event=on_event,
                                  receive_input=lambda: [pending.pop()] if pending else [])
                    agent.run("Inspect")
                self.assertIsNone(agent.work_progress.inspection_focus_step)
                self.assertNotIn(MARK, repr(provider.calls))
                ignore.unlink(missing_ok=True)

    def test_multiple_inspections_in_a_batch_count_as_one_round_and_reset_for_the_next_task(self):
        cfg = replace(self.cfg, focus_after_inspections=2)
        reads = self.read(0)
        reads["tool_calls"].extend(self.read(1)["tool_calls"])
        provider = ScriptedProvider([reads, self.read(2), response(), self.read(3), response()])
        with closing(Tools(cfg, self.fail)) as tools:
            agent = Agent(cfg, provider, tools, lambda _: None)
            history, _ = agent.run("Inspect")
            self.assertEqual(agent.work_progress.inspection_focus_step, 3)
            agent.run("Inspect again", history)
            self.assertIsNone(agent.work_progress.inspection_focus_step)
        self.assertEqual([i for i, data in enumerate(provider.calls) if MARK in repr(data)], [2])

    def test_an_oversized_reminder_is_skipped_and_only_a_fitted_one_counts(self):
        fits, attempts = Agent._advice_fits, []

        def limit(agent, messages, *args, **kwargs):
            if MARK in repr(messages[-1]):
                attempts.append(True)
                if len(attempts) == 1:
                    return False
            return fits(agent, messages, *args, **kwargs)

        provider = ScriptedProvider([self.read(i) for i in range(4)] + [response()])
        events = []
        cfg = replace(self.cfg, focus_after_inspections=1)
        with closing(Tools(cfg, self.fail)) as tools, patch.object(Agent, "_advice_fits", limit):
            agent = Agent(cfg, provider, tools, lambda _: None, on_event=events.append)
            agent.run("Inspect")
        self.assertEqual([event.step for event in events if event.reason == "inspection_focus"], [3])
        self.assertEqual([i for i, data in enumerate(provider.calls) if MARK in repr(data)], [2])
        self.assertFalse(any(event.reason == "repair_with_feedback" for event in events))

    def test_advice_cannot_displace_the_answer_under_a_tight_session_limit(self):
        def run(limit):
            requests = []
            replies = [answer("chat_completions", False, calls=[("r", "read_file", {"path": "one.txt"})]),
                       answer("chat_completions", False, text="Done")]
            with backend("chat_completions", replies, requests, stream=False) as url:
                cfg = replace(self.cfg, base_url=url, stream=False, focus_after_inspections=1,
                              max_session_request_bytes=limit)
                with closing(Tools(cfg, self.fail)) as tools:
                    agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                    _, done = agent.run("Review")
                    self.assertTrue(done)
            self.assertEqual(len(requests), 2)
            return sum(r["bytes"] for r in requests), agent.work_progress.inspection_focus_step

        size, step = run(None)
        self.assertEqual(step, 2)
        limited, step = run(size - 100)
        self.assertLessEqual(limited, size - 100)
        self.assertIsNone(step)

    def test_incomplete_windows_never_qualify_and_sessions_stay_private(self):
        for mode in ("long_line", "ignored", "output"):
            cfg = replace(self.cfg, focus_after_inspections=1, max_output=540)
            path = self.root / "one.txt"
            path.write_bytes(b"x" * 900 if mode == "long_line" else b"ordinary\n")
            scope = cfg if mode != "ignored" else replace(cfg, excluded_paths=(path.name,))
            read = self.read(0) if mode != "output" else call("other", "grep", {"pattern": "ordinary"})
            provider = ScriptedProvider([read, response()])
            with closing(Tools(scope, self.fail)) as tools:
                agent = Agent(scope, provider, tools, lambda _: None)
                agent.run("Investigate")
            self.assertNotIn(MARK, repr(provider.calls))
            self.assertNotIn(path.name, json.dumps(agent.runtime_snapshot()))
