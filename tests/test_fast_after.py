"""Exercise the main loop and real wire bodies with a deterministic HTTP clock."""
from contextlib import closing
from dataclasses import replace
from threading import Event
import unittest
from unittest.mock import patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.metrics import RequestMeasurement
from sprig_agent.provider import Provider, ProviderError
from sprig_agent.runtime import runtime_label
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer
from tests.test_native_protocols import backend
from tests.test_provider_recovery import HTTPFixture, stream
from tests.test_transport import envelope


def elapsed(*milliseconds):
    values = iter(milliseconds)
    original = RequestMeasurement.finish

    def finish(measurement):
        record = original(measurement)
        if record["attempted"]:
            record["elapsed_ms"] = next(values)
            # The first delta and the completed request must use the same test clock.
            if record["first_text_ms"] is not None:
                record["first_text_ms"] = record["elapsed_ms"] / 2
        return record

    return patch.object(RequestMeasurement, "finish", finish)


class FastAfterTests(HTTPFixture, unittest.TestCase):
    def test_control_is_local_bound_and_incompatible_with_fixed_presets(self):
        base = Config(self.root, "fixture")
        self.assertNotIn("fast_after_seconds", base.binding())
        for invalid in (True, 1.0, "5", -1, 86401):
            with self.assertRaises(ValueError):
                Config(self.root, "fixture", fast_after_seconds=invalid)
        for options in ({"fast": True}, {"extra_body": '{"thinking":{"type":"enabled"}}'},
                        {"extra_body": '{"output_config":{"effort":"low"}}'}):
            with self.assertRaises(ValueError):
                Config(self.root, "fixture", fast_after_seconds=1, **options)
        config = Config(self.root, "fixture", fast_after_seconds=86400)
        self.assertEqual(config.binding()["fast_after_seconds"], 86400)
        self.assertEqual(config.generation_options(), base.generation_options())

    def test_after_cutoff_requires_recovery_and_never_conflicts_with_fixed_generation(self):
        self.assertNotIn("fast_after_cutoff", Config(self.root, "fixture").binding())
        for flags in ({"fast_after_cutoff": 1}, {"recover_output_limit": False}, {"fast": True},
                      {"extra_body": '{"reasoning":{"effort":"low"}}'}):
            with self.subTest(flags=flags), self.assertRaises(ValueError):
                options = {"recover_output_limit": True, "fast_after_cutoff": True, **flags}
                Config(self.root, "fixture", **options)
        cfg = Config(self.root, "fixture", recover_output_limit=True, fast_after_cutoff=True,
                     reasoning_effort="low", fast_after_seconds=600)
        self.assertTrue(cfg.binding()["fast_after_cutoff"])
        self.assertNotIn("fast_after_cutoff", cfg.generation_options())

    def test_switch_after_live_cutoff_only_keep_other_limits_and_reset_for_new_task(self):
        from tests.test_generation_options import output_limited
        for protocol in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(protocol=protocol, stream=stream):
                    captured, outputs, events = [], [], []
                    replies = [output_limited(protocol, stream, ("discard", "edit_file", {
                        "path": "private.txt", "old": "", "new": "unapproved"})),
                        answer(protocol, stream, calls=[("scan", "list_files", {})]),
                        answer(protocol, stream, "Recovered"), answer(protocol, stream, "New task")]
                    with backend(protocol, replies, captured, stream=stream) as url:
                        cfg = Config(self.root, "fixture", base_url=url, wire_api=protocol, stream=stream,
                                     fast_after_cutoff=True, recover_output_limit=True, reasoning_effort="low",
                                     max_tokens=512, max_steps=3)
                        provider = Provider(cfg)
                        with closing(Tools(cfg, self.fail)) as tools:
                            agent = Agent(cfg, provider, tools, outputs.append, on_event=events.append)
                            history, done = agent.run("Inspect")
                            self.assertTrue(done)
                            self.assertEqual(agent.work_progress.report().fast_from_step, 2)
                            self.assertTrue(agent.run("Another question", history)[1])
                            self.assertIsNone(agent.work_progress.report().fast_from_step)
                    self.assertFalse((self.root / "private.txt").exists())
                    self.assertNotIn("unapproved", repr(captured))
                    self.assertEqual(len(captured), 4)
                    self.assertEqual(provider.measurements.request_bytes, sum(r["bytes"] for r in captured))
                    self.assertEqual([e.fast_request for e in events if e.phase == "model"], [False, True, True, False])
                    self.assertTrue(any("after output cutoff" in t for t in outputs))
                    for i, request in enumerate(captured):
                        body = request["body"]
                        fast = i in (1, 2)
                        self.assertNotIn("fast_after_cutoff", body)
                        self.assertEqual(body["max_output_tokens" if protocol == "responses" else "max_tokens"], 512)
                        if protocol == "responses":
                            self.assertEqual(body["reasoning"]["effort"], "none" if fast else "low")
                        else:
                            self.assertEqual(body.get("thinking"), {"type": "disabled"} if fast else None)
                            effort = (body.get("output_config", {}).get("effort") if protocol == "messages"
                                      else body.get("reasoning_effort"))
                            self.assertEqual(effort, None if fast else "low")

    def test_incomplete_stream_needs_manual_retry_and_cannot_trigger_fast_mode(self):
        for earlier_limit in (False, True):
            with self.subTest(earlier_limit=earlier_limit):
                self.requests.clear()
                schedule = [(200, [], stream({"content": "discarded"}, "length"))] if earlier_limit else []
                schedule.extend([(200, [], stream({"content": "unfinished"}, "stop", done=False)),
                                 (200, [], stream({"content": "complete"}, "stop"))])
                cfg = replace(self.start_server(schedule), recover_output_limit=True,
                              fast_after_cutoff=True, max_steps=3, retry_attempts=0)
                history = [{"role": "system", "content": "test"}]
                with closing(Tools(cfg, self.fail)) as tools:
                    agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                    with self.assertRaises(ProviderError) as caught:
                        agent.run("Read only", history)
                    self.assertEqual(caught.exception.code, "incomplete_stream")
                    self.assertEqual(len(self.requests), 1 + earlier_limit)
                    self.assertTrue(agent.run(messages=history, retry=True)[1])
                self.assertEqual(len(self.requests), 2 + earlier_limit)
                self.assertNotIn("unfinished", repr(history))
                self.assertEqual(agent.work_progress.fast_from_step, 2 if earlier_limit else None)
                for idx, request in enumerate(self.requests):
                    self.assertEqual(request.get("thinking"),
                                     {"type": "disabled"} if idx and earlier_limit else None)
                self.assertEqual(self.server_errors, [])

    def test_switch_next_step_only_and_reset_across_tasks_on_all_wires(self):
        for protocol in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(protocol=protocol, stream=stream):
                    captured, events = [], []
                    replies = [answer(protocol, stream, calls=[("scan", "list_files", {})]),
                               answer(protocol, stream, calls=[("find", "glob", {"pattern": "*.py"})]),
                               answer(protocol, stream, "Done"), answer(protocol, stream, "New task")]
                    with backend(protocol, replies, captured, stream=stream) as url, elapsed(400, 600, 30, 20):
                        config = Config(self.root, "fixture", base_url=url, wire_api=protocol, stream=stream,
                                        fast_after_seconds=1, reasoning_effort="low", max_tokens=101,
                                        read_only=True, max_steps=4)
                        provider = Provider(config)
                        with closing(Tools(config, self.fail)) as tools:
                            agent = Agent(config, provider, tools, lambda _: None, on_event=events.append)
                            self.assertTrue(agent.run("Look around")[1])
                            self.assertEqual(agent.work_progress.report().fast_from_step, 3)
                            self.assertTrue(agent.run("Another task")[1])
                            self.assertIsNone(agent.work_progress.report().fast_from_step)
                    self.assertIs(provider.config, config)
                    self.assertEqual(["快速模式" in runtime_label(event, chinese=True)
                                      for event in events if event.phase == "model"], [False, False, True, False])
                    self.assertEqual(len(captured), 4)
                    self.assertEqual(provider.measurements.request_bytes, sum(row["bytes"] for row in captured))
                    for index, row in enumerate(captured):
                        body = row["body"]
                        self.assertNotIn("fast_after_seconds", body)
                        self.assertEqual(body["max_output_tokens" if protocol == "responses" else "max_tokens"], 101)
                        if protocol == "responses":
                            self.assertEqual(body["reasoning"]["effort"], "none" if index == 2 else "low")
                        else:
                            self.assertEqual(body.get("thinking"), {"type": "disabled"} if index == 2 else None)
                            effort = (body.get("output_config", {}).get("effort") if protocol == "messages"
                                      else body.get("reasoning_effort"))
                            self.assertEqual(effort, None if index == 2 else "low")

    def test_retries_reuse_the_same_body_and_need_fresh_edit_approval(self):
        (self.root / "a.txt").write_bytes(b"old")
        rows = [(503, [], b"retry"),
                (200, [], envelope("chat_completions", "", [("r", "read_file", {"path": "a.txt"})], True)),
                (429, [], b"retry"),
                (200, [], envelope("chat_completions", "", [("e", "edit_file",
                                   {"path": "a.txt", "old": "old", "new": "new"})], True)),
                (200, [], envelope("chat_completions", streamed=True))]
        config = replace(self.start_server(rows), retry_attempts=1, fast_after_seconds=1, thinking=True)
        provider = Provider(config)
        approvals = []
        with (closing(Tools(config, lambda text: approvals.append(text) or False)) as tools,
              patch.object(provider, "_wait_retry"), elapsed(1100, 50, 50, 50, 50)):
            agent = Agent(config, provider, tools, lambda _: None)
            agent.run("Edit a.txt")
        self.assertEqual(len(approvals), 1)
        self.assertEqual((self.root / "a.txt").read_bytes(), b"old")
        self.assertEqual(len(self.requests), 5)
        self.assertEqual(self.requests[0], self.requests[1])
        self.assertTrue(self.requests[0]["chat_template_kwargs"]["enable_thinking"])
        self.assertEqual(self.requests[2], self.requests[3])
        self.assertNotIn("chat_template_kwargs", self.requests[2])
        self.assertEqual(self.requests[2]["thinking"]["type"], "disabled")
        self.assertEqual(agent.work_progress.fast_from_step, 2)

    def test_cancel_on_switch_records_no_fast_attempt(self):
        cancel = Event()

        def on_event(event):
            if event.phase == "model" and event.fast_request:
                cancel.set()

        replies = [answer("chat_completions", True, calls=[("ls", "list_files", {})])]
        captured = []
        with backend("chat_completions", replies, captured, stream=True) as url, elapsed(1001):
            config = Config(self.root, "fixture", base_url=url, stream=True, fast_after_seconds=1)
            with closing(Tools(config, self.fail)) as tools:
                agent = Agent(config, Provider(config), tools, lambda _: None, cancel_event=cancel, on_event=on_event)
                with self.assertRaises(KeyboardInterrupt):
                    agent.run("List")
        self.assertEqual(len(captured), 1)
        self.assertIsNone(agent.work_progress.fast_from_step)
        self.assertEqual(agent.runtime_state.outcome, "cancelled")

    def test_tight_session_budget_keeps_the_initial_preset_and_exact_ledger(self):
        def two_turns(threshold, budget):
            replies = [answer("chat_completions", False, calls=[("ls", "list_files", {})]),
                       answer("chat_completions", False, "Done")]
            captured = []
            with backend("chat_completions", replies, captured) as url, elapsed(1000, 100):
                config = Config(self.root, "fixture", base_url=url, stream=False, fast_after_seconds=threshold,
                                max_session_request_bytes=budget, read_only=True)
                with closing(Tools(config, self.fail)) as tools:
                    agent = Agent(config, Provider(config), tools, lambda _: None)
                    self.assertTrue(agent.run("List")[1])
                    self.assertIsNone(agent.work_progress.fast_from_step)
                    self.assertNotIn("thinking", captured[1]["body"])
                    used = sum(row["bytes"] for row in captured)
                    if budget is not None:
                        self.assertEqual(agent.session_limits()["max_session_request_bytes"]["remaining"], 0)
                    return used

        normal = two_turns(0, None)
        self.assertEqual(two_turns(1, normal), normal)
