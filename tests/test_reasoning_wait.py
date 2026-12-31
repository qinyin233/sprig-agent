"""One explicitly requested fast switch while a stream still contains only reasoning."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
from threading import Event
import tempfile
import unittest

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider, ProviderError
from sprig_agent.tools import Tools
from tests.test_native_protocols import native, sse as native_sse, stream_events
from tests.test_streaming import chunk, sse
from tests.test_transport import envelope, peer, reply


def thinking(api):
    if api == "chat_completions":
        return sse(chunk({"reasoning_content": "private thought"}), done=False)
    events = stream_events(api, native(api, "unfinished"))
    # Just the message header and the first reasoning block/item.
    return native_sse(events[:2])


def send_partial(handler, prefix):
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.end_headers()
    handler.wfile.write(prefix)
    handler.wfile.flush()


class ReasoningWaitTests(unittest.TestCase):
    def setUp(self):
        parent = tempfile.TemporaryDirectory()
        self.addCleanup(parent.cleanup)
        self.root = Path(parent.name).resolve()

    def config(self, url, **kwargs):
        base = Config(self.root, "fixture", base_url=url, proxy="direct", stream=True, max_steps=2,
                      request_timeout=5, request_deadline=8, fast_if_reasoning=1)
        return replace(base, **kwargs)

    def test_policy_is_local_and_requires_streaming_and_compatible_parameters(self):
        base = Config(self.root, "fixture", stream=True)
        self.assertNotIn("fast_if_reasoning", base.binding())
        for value in (-1, True, 1.0, None, 3601, "10"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                replace(base, fast_if_reasoning=value)
        for settings in ({"fast": True}, {"stream": False}, {"extra_body": '{"reasoning":{"effort":"low"}}'}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                replace(base, fast_if_reasoning=10, **settings)
        cfg = replace(base, fast_if_reasoning=12)
        self.assertEqual(cfg.binding()["fast_if_reasoning"], 12)
        self.assertNotIn("fast_if_reasoning", cfg.generation_options())

    def test_replace_only_one_reasoning_only_attempt_on_each_wire_and_reset(self):
        for api in ("chat_completions", "messages", "responses"):
            with self.subTest(protocol=api):
                events, outputs = [], []
                def respond(handler, stopped):
                    if len(requests) == 1:
                        send_partial(handler, thinking(api))
                        stopped.wait(9)
                    else:
                        reply(handler, envelope(api, "finished", streamed=True))

                with peer(respond) as (url, requests, *_):
                    cfg = self.config(url, wire_api=api, max_session_requests=3)
                    with closing(Tools(cfg, self.fail)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, outputs.append, on_event=events.append)
                        history, done = agent.run("Inspect only")
                        self.assertTrue(done)
                        self.assertEqual(agent.work_progress.report().reasoning_stop_step, 1)
                        self.assertEqual(agent.work_progress.report().fast_from_step, 2)
                        self.assertTrue(agent.run("Next task", history)[1])
                        self.assertIsNone(agent.work_progress.report().reasoning_stop_step)
                        self.assertIsNone(agent.work_progress.report().fast_from_step)
                        self.assertEqual(agent.session_limits()["max_session_requests"]["remaining"], 0)
                self.assertEqual(len(requests), 3)
                self.assertEqual([e.fast_request for e in events if e.phase == "model"], [False, True, False])
                self.assertNotIn("private thought", repr((history, requests, outputs)))
                stats = agent.usage_report()
                self.assertEqual([r["outcome"] for r in stats["recent"]], ["cancelled", "success", "success"])
                self.assertIsNone(stats["recent"][0]["first_tool_ms"])
                self.assertIsNotNone(stats["recent"][0]["first_reasoning_ms"])
                self.assertEqual(stats["session_usage"]["attempts"], 3)
                for i, (_, raw) in enumerate(requests):
                    body = json.loads(raw)
                    self.assertEqual(body["model"], "fixture")
                    self.assertNotIn("fast_if_reasoning", body)
                    if api == "responses":
                        self.assertEqual(body.get("reasoning", {}).get("effort"), "none" if i == 1 else None)
                    else:
                        self.assertEqual(body.get("thinking"), {"type": "disabled"} if i == 1 else None)

    def test_live_text_tool_and_heartbeat_do_not_qualify(self):
        tool_start = {"tool_calls": [{"index": 0, "type": "function", "id": "stop",
                                      "function": {"name": "edit_file", "arguments": "{"}}]}
        for head in (b": ping\n\n", thinking("chat_completions") + sse(chunk({"content": "visible"}), done=False),
                     thinking("chat_completions") + sse(chunk(tool_start), done=False)):
            with self.subTest(head=head[:25]):
                def respond(handler, stopped):
                    send_partial(handler, head)
                    stopped.wait(1.35)
                    # No terminal event. The connection closes and needs manual recovery.

                with peer(respond) as (url, requests, *_):
                    cfg = self.config(url)
                    with closing(Tools(cfg, self.fail)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        with self.assertRaises(ProviderError) as error:
                            agent.run("Wait for a complete reply")
                self.assertEqual(error.exception.code, "incomplete_stream")
                self.assertEqual(len(requests), 1)
                self.assertIsNone(agent.work_progress.report().reasoning_stop_step)
                self.assertEqual(list(self.root.iterdir()), [])

    def test_exhausted_step_request_bytes_and_token_limit_never_cut_off_the_only_attempt(self):
        # Size the same task without a session byte ceiling. The remaining
        # 100 bytes will not fit another copy even with all tools omitted.
        def baseline(handler, _):
            reply(handler, envelope("chat_completions", streamed=True))
        with peer(baseline) as (url, initial, *_):
            cfg = self.config(url)
            with closing(Tools(cfg, self.fail)) as tools:
                self.assertTrue(Agent(cfg, Provider(cfg), tools, lambda _: None).run("Read")[1])
        for policy in ({"fast_if_reasoning": 0}, {"max_steps": 1}, {"max_session_requests": 1},
                       {"stop_after_session_tokens": 999999}, {"max_session_request_bytes": len(initial[0][1]) + 100}):
            with self.subTest(policy=policy):
                def respond(handler, stopped):
                    send_partial(handler, thinking("chat_completions"))
                    stopped.wait(1.3)
                    handler.wfile.write(sse(chunk({"content": "ok"}, "stop")))

                with peer(respond) as (url, requests, *_):
                    cfg = self.config(url, **policy)
                    with closing(Tools(cfg, self.fail)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        _, done = agent.run("Read")
                self.assertTrue(done)
                self.assertEqual(len(requests), 1)
                self.assertIsNone(agent.work_progress.report().reasoning_stop_step)

    def test_http_retry_may_leave_no_room_for_a_replacement(self):
        def respond(handler, stopped):
            if len(requests) == 1:
                handler.send_response(429)
                handler.end_headers()
            else:
                send_partial(handler, thinking("chat_completions"))
                stopped.wait(1.3)
                handler.wfile.write(sse(chunk({"content": "ok"}, "stop")))

        with peer(respond) as (url, requests, *_):
            cfg = self.config(url, retry_attempts=1, max_session_requests=2)
            with closing(Tools(cfg, self.fail)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                self.assertTrue(agent.run("Read")[1])
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0], requests[1])
        self.assertIsNone(agent.work_progress.report().reasoning_stop_step)
        self.assertEqual(agent.usage_report()["session_usage"]["attempts"], 2)

    def test_new_guidance_takes_priority_and_does_not_force_a_fast_replacement(self):
        pending = Event()
        def respond(handler, stopped):
            if len(requests) == 1:
                send_partial(handler, thinking("chat_completions"))
                pending.set()
                stopped.wait(8)
            else:
                reply(handler, envelope("chat_completions", "New answer", streamed=True))

        def receive():
            if pending.is_set():
                pending.clear()
                return ["Use the revised task"]
            return []

        with peer(respond) as (url, requests, *_):
            cfg = self.config(url)
            with closing(Tools(cfg, self.fail)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None, receive_input=receive,
                              steering_ids=lambda: {"revised"} if pending.is_set() else set())
                history, done = agent.run("Previous task")
        self.assertTrue(done)
        self.assertEqual(len(requests), 2)
        self.assertIn(b"Use the revised task", requests[1][1])
        self.assertNotIn("private thought", repr(history))
        self.assertNotIn("thinking", json.loads(requests[1][1]))
        self.assertIsNone(agent.work_progress.report().reasoning_stop_step)

    def test_one_shot_file_is_never_resent_by_a_wait_policy(self):
        (self.root / "once.txt").write_bytes(b"one-shot-context")
        def respond(handler, stopped):
            send_partial(handler, thinking("chat_completions"))
            stopped.wait(1.35)
            handler.wfile.write(sse(chunk({"content": "ok"}, "stop")))

        with peer(respond) as (url, requests, *_):
            cfg = self.config(url)
            with closing(Tools(cfg, self.fail)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                history, done = agent.run("Read", context_files=("once.txt",))
        self.assertTrue(done)
        self.assertEqual(len(requests), 1)
        self.assertIn(b"one-shot-context", requests[0][1])
        self.assertNotIn("one-shot-context", repr(history))
        self.assertIsNone(agent.work_progress.report().reasoning_stop_step)

    def test_transport_timeout_is_not_an_automatic_reason_to_resend(self):
        def respond(handler, stopped):
            send_partial(handler, thinking("chat_completions"))
            stopped.wait(5)

        with peer(respond) as (url, requests, *_):
            cfg = self.config(url, request_timeout=.4)
            with closing(Tools(cfg, self.fail)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                with self.assertRaises(ProviderError) as error:
                    agent.run("Read")
        self.assertEqual(error.exception.code, "timeout")
        self.assertEqual(len(requests), 1)
        self.assertIsNone(agent.work_progress.report().reasoning_stop_step)

    def test_replacement_has_no_preapproval_even_if_service_keeps_reasoning(self):
        prompts = []
        def respond(handler, stopped):
            if len(requests) > 2:
                reply(handler, envelope("chat_completions", "Change declined", streamed=True))
                return
            send_partial(handler, thinking("chat_completions"))
            if len(requests) == 1:
                stopped.wait(8)
            else:
                stopped.wait(1.35)
                calls = [("new", "edit_file", {"path": "new.txt", "old": "", "new": "reject me"})]
                handler.wfile.write(envelope("chat_completions", "", calls, streamed=True))

        with peer(respond) as (url, requests, *_):
            cfg = self.config(url, max_steps=4)
            with closing(Tools(cfg, lambda text: prompts.append(text) or False)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                history, _ = agent.run("Propose a change")
        self.assertTrue(agent.had_rejected_action)
        self.assertEqual(len(requests), 3)
        for _, body in requests[1:]:
            self.assertEqual(json.loads(body)["thinking"]["type"], "disabled")
        self.assertEqual(len(prompts), 1)
        self.assertIn("reject me", prompts[0])
        self.assertNotIn("private thought", repr((history, prompts)))
        self.assertFalse((self.root / "new.txt").exists())
        self.assertEqual(agent.work_progress.report().reasoning_stop_step, 1)

    def test_manual_cancel_wins_before_the_threshold(self):
        cancel = Event()
        def respond(handler, stopped):
            send_partial(handler, thinking("chat_completions"))
            cancel.set()
            stopped.wait(5)

        with peer(respond) as (url, requests, *_):
            cfg = self.config(url)
            with closing(Tools(cfg, self.fail)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None, cancel_event=cancel)
                with self.assertRaises(KeyboardInterrupt):
                    agent.run("Read")
        self.assertEqual(len(requests), 1)
        self.assertIsNone(agent.work_progress.report().reasoning_stop_step)
        self.assertEqual(agent.runtime_state.outcome, "cancelled")
