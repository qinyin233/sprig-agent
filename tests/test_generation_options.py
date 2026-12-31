"""Generation controls through real local HTTP; no paid model calls or scores."""

from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sprig_agent import cli
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context, request_body
from sprig_agent.provider import NoRedirect, Provider, ProviderError
from sprig_agent.session import SessionError, SessionStore
from sprig_agent.tools import TOOL_SCHEMAS, Tools


@contextmanager
def local_backend(body, requests, authorizations=None):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((json.loads(raw), len(raw)))
            if authorizations is not None:
                authorizations.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def envelope(message, reason="stop"):
    return json.dumps({"choices": [{"finish_reason": reason, "message": message}]}).encode()


def stream_body(delta, reason="stop"):
    events = [{"choices": [{"index": 0, "delta": {"reasoning_content": "private reasoning"}, "finish_reason": None}]},
              {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}]
    return b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events) + b"data: [DONE]\n\n"


def output_limited(protocol, streaming, discarded):
    from tests.test_native_protocols import native, sse, stream_events

    if protocol == "chat_completions":
        call = {"id": discarded[0], "type": "function", "function": {
            "name": discarded[1], "arguments": json.dumps(discarded[2])}}
        limited = (stream_body({"tool_calls": [{"index": 0, **call}]}, "length") if streaming
                   else envelope({"role": "assistant", "tool_calls": [call]}, "length"))
    else:
        raw = native(protocol, calls=[discarded])
        if protocol == "messages":
            raw["stop_reason"] = "max_tokens"
            limited = raw
            if streaming:
                events = stream_events(protocol, raw)
                fragment = next(event["delta"] for event in events if event["type"] == "content_block_delta"
                                and event["delta"]["type"] == "input_json_delta")
                fragment["partial_json"] = '{"path":"discarded'
                limited = sse(events)
        else:
            partial = {**raw, "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}}
            limited = partial if not streaming else sse([
                *stream_events(protocol, raw)[:-1], {"type": "response.incomplete", "response": partial}])
    return limited


class GenerationOptionsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name)
        self.root = self.parent / "workspace"
        self.root.mkdir()
        self.config = Config(self.root, "fixture")

    def test_default_options_keep_binding_and_omit_tool_fields_when_no_tools_are_supplied(self):
        self.assertEqual(self.config.generation_options(), {})
        payload = json.loads(request_body(self.config, [], []))
        self.assertEqual(set(payload), {"model", "messages"})
        with_tools = json.loads(request_body(self.config, [], TOOL_SCHEMAS))
        self.assertEqual(set(with_tools), {"model", "messages", "tools", "tool_choice"})
        self.assertEqual(with_tools["tools"], TOOL_SCHEMAS)
        self.assertEqual(with_tools["tool_choice"], "auto")
        self.assertEqual(self.config.binding(), {"model": "fixture", "base_url": "https://api.openai.com/v1",
                                                "workdir": str(self.root.resolve()), "command_output_limit": 1048576})
        for value in (1, 65536):
            self.assertEqual(replace(self.config, max_tokens=value).generation_options(), {"max_tokens": value})
        for value in (0, -1, 65537, True, 1.5, "2048", float("nan")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                replace(self.config, max_tokens=value)
        for value in (None, 1, "yes"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                replace(self.config, thinking=value)

    def test_explicit_provider_thinking_disable_is_preserved_on_json_and_sse_requests(self):
        for streaming in (False, True):
            with self.subTest(stream=streaming):
                captured = []
                body = stream_body({"content": "Done"}) if streaming else envelope({"role": "assistant", "content": "Done"})
                with local_backend(body, captured) as url:
                    config = replace(self.config, base_url=url, proxy="direct", thinking=False, stream=streaming,
                                     extra_body={"thinking": {"type": "disabled"}})
                    reply = Provider(config).complete([{"role": "user", "content": "fixture"}], [])
                self.assertEqual(reply["content"], "Done")
                self.assertEqual(captured[0][0]["thinking"], {"type": "disabled"})
                self.assertNotIn("chat_template_kwargs", captured[0][0])
                self.assertEqual(config.binding()["extra_body"], {"thinking": {"type": "disabled"}})
        self.assertEqual(replace(self.config, thinking=False).generation_options(), {})

    def test_fast_is_explicit_on_all_three_wires_and_respects_exact_body_budget(self):
        from tests.test_native_protocols import native, sse, stream_events

        messages = [{"role": "user", "content": "读文件并回复" * 400}]
        for protocol in ("chat_completions", "messages", "responses"):
            for streaming in (False, True):
                with self.subTest(protocol=protocol, stream=streaming):
                    if protocol == "chat_completions":
                        body = stream_body({"content": "Done"}) if streaming else envelope({"role": "assistant", "content": "Done"})
                    else:
                        reply = native(protocol, "Done", reasoning=False)
                        body = sse(stream_events(protocol, reply)) if streaming else json.dumps(reply).encode()
                    requests = []
                    with local_backend(body, requests) as url:
                        default = replace(self.config, base_url=url, proxy="direct", stream=streaming,
                                          wire_api=protocol, max_tokens=2048, extra_body={"custom": True})
                        fast = replace(default, fast=True)
                        expected = json.loads(request_body(default, messages, []))
                        if protocol == "responses":
                            expected["reasoning"] = {"effort": "none"}
                        else:
                            expected["thinking"] = {"type": "disabled"}
                        limit = len(request_body(fast, messages, []))
                        with self.assertRaisesRegex(ProviderError, "budget"):
                            Provider(replace(fast, max_context_bytes=limit - 1)).complete(messages, [])
                        result = Provider(replace(fast, max_context_bytes=limit)).complete(messages, [])
                    self.assertEqual(result["content"], "Done")
                    self.assertEqual(requests, [(expected, limit)])
                    self.assertTrue(fast.binding()["fast"])
                    self.assertEqual(replace(fast, fast=False).binding(), default.binding())

    def test_fast_rejects_conflicting_settings_and_reaches_the_tui(self):
        for value in (1, None, "true"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                replace(self.config, fast=value)
        for other in ({"thinking": True}, {"reasoning_effort": "high"}, {"extra_body": {"thinking": {}}},
                      {"extra_body": {"reasoning": {"effort": "medium"}}},
                      {"extra_body": {"chat_template_kwargs": {"enable_thinking": True}}},
                      {"extra_body": {"output_config": {"effort": "low"}}}):
            with self.subTest(other=other), self.assertRaisesRegex(ValueError, "fast"):
                replace(self.config, fast=True, **other)
        argv = ["--no-config", "--tui", "--workdir", str(self.root), "--model", "fixture",
                "--base-url", "http://localhost/v1", "--fast"]
        with patch("sys.stdin.isatty", return_value=True), patch("sys.stdout.isatty", return_value=True), \
                patch("sprig_agent.tui.run_tui", return_value=0) as tui:
            self.assertEqual(cli.main(argv), 0)
            self.assertEqual(tui.call_args.args[0].generation_options(), {"thinking": {"type": "disabled"}})
            with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main([*argv, "--thinking"]), 1)
            tui.assert_called_once()

    def test_generation_options_are_counted_in_exact_request_budget_before_http(self):
        messages = [{"role": "system", "content": "system"}, {"role": "user", "content": ""}]
        messages[-1]["content"] = "x" * (4096 - len(request_body(self.config, messages, [])))
        ordinary = replace(self.config, max_context_bytes=4096)
        self.assertTrue(prepare_context(ordinary, messages, [])[1]["within_budget"])
        controlled = replace(ordinary, max_tokens=2048, thinking=True)
        selected, report = prepare_context(controlled, messages, [], compact=True)
        self.assertFalse(report["within_budget"])
        self.assertEqual(report["after_bytes"], len(request_body(controlled, selected, [])))
        provider = Provider(controlled)
        provider.opener = Mock()
        with self.assertRaisesRegex(ProviderError, "budget"):
            provider.complete(messages, [])
        provider.opener.open.assert_not_called()

    def test_actual_http_and_streaming_send_options_but_never_publish_reasoning(self):
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                requests, checkpoints, displayed = [], [], []
                body = stream_body({"content": "Done"}) if streaming else envelope({
                    "role": "assistant", "content": "Done", "tool_calls": None, "reasoning_content": "private reasoning"})
                with local_backend(body, requests) as url:
                    config = replace(self.config, base_url=url, thinking=True, max_tokens=2048, stream=streaming)
                    provider = Provider(config)
                    provider.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
                    tools = Tools(config, lambda _: self.fail("text result should not request approval"))
                    try:
                        agent = Agent(config, provider, tools, displayed.append,
                                      lambda messages: checkpoints.append(json.loads(json.dumps(messages))),
                                      emit_delta=displayed.append)
                        messages, complete = agent.run("explain")
                        preview = agent.context_preview(checkpoints[0])
                    finally:
                        tools.close()
                self.assertTrue(complete)
                self.assertEqual(requests[0][0]["max_tokens"], 2048)
                self.assertEqual(requests[0][0]["chat_template_kwargs"], {"enable_thinking": True})
                self.assertEqual(provider.measurements.report()["recent"][0]["request_bytes"], requests[0][1])
                self.assertEqual(messages[-1], {"role": "assistant", "content": "Done"})
                self.assertNotIn("private reasoning", json.dumps([messages, checkpoints, displayed]))
                self.assertEqual(preview["after_bytes"], requests[0][1])

    def test_output_limit_completion_cannot_execute_tool_intent_or_retry(self):
        function = {"name": "edit_file", "arguments": json.dumps({"path": "target.py", "old": "old", "new": "new"})}
        for streaming in (False, True):
            with self.subTest(streaming=streaming):
                (self.root / "target.py").write_text("old", encoding="utf-8")
                requests = []
                calls = [{"id": "edit", "type": "function", "function": function}]
                delta = {"tool_calls": [{"index": 0, **calls[0]}]}
                body = stream_body(delta, "length") if streaming else envelope({
                    "role": "assistant", "content": None, "tool_calls": calls}, "length")
                with local_backend(body, requests) as url:
                    config = replace(self.config, base_url=url, max_tokens=1, thinking=True, stream=streaming)
                    approve = Mock(return_value=True)
                    provider = Provider(config)
                    provider.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
                    tools = Tools(config, approve)
                    try:
                        with self.assertRaises(ProviderError):
                            Agent(config, provider, tools, lambda _: None, emit_delta=lambda _: None).run("change")
                    finally:
                        tools.close()
                    approve.assert_not_called()
                self.assertEqual(len(requests), 1)
                self.assertEqual((self.root / "target.py").read_text(encoding="utf-8"), "old")

    def test_opt_in_recovers_with_remaining_budget_and_fresh_tool_approval(self):
        from tests.test_glob_protocols import answer
        from tests.test_native_protocols import backend

        target = self.root / "target.py"
        discarded = ("discarded", "edit_file", {"path": target.name, "old": "old\n", "new": "discarded\n"})
        read = ("read", "read_file", {"path": target.name, "line_numbers": True})
        check = (sys.executable, "-I", "-B", "-c", "from pathlib import Path; assert Path('target.py').read_bytes()==b'new\\n'")
        hint = "Source already visible in this request (path and read_id data): "
        for protocol in ("chat_completions", "messages", "responses"):
            for streaming in (False, True):
                with self.subTest(protocol=protocol, streaming=streaming):
                    target.write_bytes(b"old\n")
                    limited = output_limited(protocol, streaming, discarded)

                    captured, saved, displayed = [], [], []
                    def repair(payload):
                        if protocol == "messages":
                            prompt = payload["system"][0]["text"]
                        else:
                            prompt = payload["input" if protocol == "responses" else "messages"][0]["content"]
                        source, = json.JSONDecoder().raw_decode(prompt.split(hint, 1)[1])[0]
                        self.assertEqual(source["path"], target.name)
                        fresh = ("fresh", "edit_lines", {**source, "edits": [
                            {"start_line": 1, "end_line": 1, "new": "new\n"}]})
                        return answer(protocol, streaming, calls=[fresh])
                    replies = [answer(protocol, streaming, calls=[read]), limited, repair,
                               answer(protocol, streaming, text="Finished")]
                    with backend(protocol, replies, captured, stream=streaming) as url:
                        config = replace(self.config, base_url=url, proxy="direct", wire_api=protocol, stream=streaming,
                                         max_steps=4, max_tokens=2048, recover_output_limit=True, checks=(check,))
                        approve = Mock(return_value=True)
                        with closing(Tools(config, approve)) as tools:
                            agent = Agent(config, Provider(config), tools, displayed.append,
                                          lambda history: saved.append(json.dumps(history)))
                            history, complete = agent.run("Update the target")
                    self.assertTrue(complete)
                    self.assertEqual(target.read_bytes(), b"new\n")
                    self.assertEqual(approve.call_count, 2)
                    self.assertEqual(len(captured), 4)
                    self.assertNotIn(hint, json.dumps(captured[1]["body"]))
                    self.assertIn("previous model response exceeded", json.dumps(captured[2]["body"]))
                    self.assertIn("model request 3 of 4", json.dumps(captured[2]["body"]))
                    self.assertIn("Propose a single focused next action", json.dumps(captured[2]["body"]))
                    self.assertIn("edits[].lines", json.dumps(captured[2]["body"]))
                    self.assertIn("Per-response output-token limit: 2048", json.dumps(captured[2]["body"]))
                    self.assertNotIn("Propose a single focused next action", json.dumps(captured[3]["body"]))
                    self.assertNotIn("Propose a single focused next action", json.dumps(saved))
                    self.assertNotIn('"discarded"', json.dumps(captured[2]["body"]))
                    self.assertFalse(any('"discarded"' in entry for entry in saved))
                    self.assertEqual([row["id"] for message in history for row in message.get("tool_calls", [])
                                      if "sprig_check" not in message], ["read", "fresh"])
                    self.assertEqual(history[-2]["sprig_check"], "acceptance")
                    cap = "max_output_tokens" if protocol == "responses" else "max_tokens"
                    self.assertEqual([entry["body"][cap] for entry in captured], [2048] * 4)
                    self.assertEqual(agent.usage_report()["attempts"], 4)
                    self.assertEqual(agent.usage_report()["failures"], {"output_limit": 1})
                    self.assertEqual(agent.usage_report()["session_usage"]["attempts"], 4)
                    self.assertEqual(agent.usage_report()["recent"][1]["finish_reason"], "length")

    def test_retry_fits_the_original_wire_budget_without_dropping_input(self):
        from tests.test_glob_protocols import answer
        from tests.test_native_protocols import backend

        task = "Explain the logs in Chinese.\n" + "原始内容🐣" * 320
        discarded = ("unsafe", "run", {"argv": ["never-run-this"]})
        for protocol in ("chat_completions", "messages", "responses"):
            for streaming in (False, True):
                with self.subTest(protocol=protocol, stream=streaming):
                    captured = []
                    approve = Mock()
                    replies = [output_limited(protocol, streaming, discarded),
                               answer(protocol, streaming, text="Complete")]
                    with backend(protocol, replies, captured, stream=streaming) as url:
                        cfg = replace(self.config, base_url=url, proxy="direct", wire_api=protocol,
                                      stream=streaming, read_only=True, max_steps=2, recover_output_limit=True)
                        with closing(Tools(cfg, approve)) as tools:
                            agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                            rows = [{"role": "system", "content": ""}, {"role": "user", "content": task}]
                            cap = agent.context_preview(rows)["after_bytes"]
                        cfg = replace(cfg, max_context_bytes=cap)
                        with closing(Tools(cfg, approve)) as tools:
                            history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run(task)
                    self.assertTrue(done)
                    self.assertEqual(len(captured), 2)
                    self.assertEqual(captured[0]["bytes"], cap)
                    self.assertLessEqual(captured[1]["bytes"], cap)
                    self.assertEqual(captured[0]["body"]["tools"], captured[1]["body"]["tools"])
                    retry = json.dumps(captured[1]["body"], ensure_ascii=False)
                    self.assertIn(json.dumps(task, ensure_ascii=False)[1:-1], retry)
                    self.assertIn("previous model response exceeded", retry)
                    self.assertIn("Give concise findings", retry)
                    self.assertNotIn("For code changes", retry)
                    self.assertNotIn("never-run-this", retry + json.dumps(history))
                    approve.assert_not_called()

    def test_old_notices_are_projected_as_facts_without_rewriting_saved_or_human_text(self):
        from sprig_agent.message_origin import application_message

        receipt = ("Application notice: the previous model response exceeded its output-token limit and was discarded. "
                   "No tool calls from that response executed.")
        old = (receipt + " Propose a single focused next action within the same limit. "
               "For code changes, use revision-pinned line edits for a small change supported by existing reads. "
               "Any write or command still needs fresh approval.")
        rows = [{"role": "system", "content": "system"}, {"role": "user", "content": "Change"},
                application_message(old)]
        agent = Agent(self.config, None, Mock(), lambda _: None)
        retry = agent._request_messages(rows, 1)
        self.assertIn("Propose a single focused next action", retry[-1]["content"])
        self.assertNotIn("For code changes", retry[-1]["content"])
        for human in (old, receipt, "Review only"):
            with self.subTest(human=human):
                request = agent._request_messages([*rows, {"role": "user", "content": human}], 1)
                self.assertEqual(request[-2]["content"], receipt)
                self.assertEqual(request[-1], {"role": "user", "content": human})
                self.assertEqual(rows[-1], application_message(old))

    def test_recovery_stops_when_budget_or_single_recovery_is_exhausted(self):
        from tests.test_native_protocols import backend, sse

        for steps, reason, count in ((1, "length", 1), (4, "length", 2), (4, "content_filter", 1)):
            with self.subTest(steps=steps, reason=reason):
                captured = []
                limited = envelope({"role": "assistant", "content": "Partial"}, reason)
                with backend("chat_completions", [limited] * count, captured) as url:
                    config = replace(self.config, base_url=url, proxy="direct", max_steps=steps, recover_output_limit=True)
                    approve = Mock(return_value=True)
                    with closing(Tools(config, approve)) as tools, self.assertRaises(ProviderError) as caught:
                        Agent(config, Provider(config), tools, lambda _: None).run("Inspect")
                self.assertEqual(len(captured), count)
                self.assertEqual(caught.exception.code, "output_limit" if reason == "length" else reason)
                approve.assert_not_called()

        for kind in ("response.failed", "response.completed"):
            with self.subTest(kind=kind):
                misleading = sse([{"type": kind, "response": {
                    "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
                }}])
                captured = []
                with backend("responses", [misleading], captured, stream=True) as url:
                    config = replace(self.config, base_url=url, proxy="direct", wire_api="responses",
                                     stream=True, max_steps=3, recover_output_limit=True)
                    with closing(Tools(config, Mock())) as tools, self.assertRaises(ProviderError):
                        Agent(config, Provider(config), tools, lambda _: None).run("Inspect")
                self.assertEqual(len(captured), 1)

    def test_reads_between_two_truncations_do_not_unlock_checked_recovery(self):
        from itertools import product
        from tests.test_glob_protocols import answer
        from tests.test_native_protocols import backend

        target = self.root / "code.py"
        target.write_bytes(b"value = 32\n")
        protocols = ("chat_completions", "messages", "responses")
        for protocol, stream, cap in product(protocols, (False, True), (1, 2, 3)):
            with self.subTest(protocol=protocol, stream=stream, cap=cap):
                captured, saved, displayed = [], [], []
                replies = []
                for step in range(1, 6):
                    if step in (3, 5):
                        proposal = (f"discard{step}", "edit_file", {
                            "path": target.name, "old": "value = 32", "new": "discarded_value = 90"})
                        replies.append(output_limited(protocol, stream, proposal))
                    else:
                        read = (f"read{step}", "read_file", {"path": target.name, "line_numbers": True})
                        replies.append(answer(protocol, stream, calls=[read]))
                replies.append(answer(protocol, stream, text="unexpected extra request"))
                approve = Mock(return_value=False)
                with backend(protocol, replies, captured, stream=stream) as url:
                    cfg = replace(self.config, base_url=url, proxy="direct", wire_api=protocol, stream=stream,
                                  max_steps=8, max_tokens=8192, max_context_bytes=524288,
                                  checks=((sys.executable, "-I", "-B", "-c", "pass"),), check_after_edit=True,
                                  stable_prefix=cap > 1,
                                  recover_output_limit=True, max_output_recoveries=cap, focus_after_inspections=2)
                    with closing(Tools(cfg, approve)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, displayed.append,
                                      lambda history: saved.append(json.dumps(history)))
                        with self.assertRaises(ProviderError) as stopped:
                            agent.run("Review this file and update value")
                self.assertEqual(stopped.exception.code, "output_limit")
                self.assertEqual(len(captured), 5)
                self.assertIn("previous model response exceeded", json.dumps(captured[3]["body"]))
                after_read = json.dumps(captured[4]["body"])
                self.assertIn("one small complete change", after_read)
                self.assertIn("For small requested edits use edit_lines", after_read)
                self.assertIn("value = 32", after_read)
                self.assertIn("read4", after_read)
                self.assertNotIn("Batch independent searches", after_read)
                self.assertNotIn("one small complete change", json.dumps(saved))
                self.assertNotIn("discarded_value", json.dumps([captured, saved, displayed]))
                approve.assert_not_called()
                self.assertEqual(target.read_bytes(), b"value = 32\n")

    def test_read_after_limit_honors_disabled_edits_and_new_guidance_then_expires(self):
        from tests.test_glob_protocols import answer
        from tests.test_native_protocols import backend

        target = self.root / "note.txt"
        target.write_text("before\n", encoding="utf-8")
        cutoff = envelope({"role": "assistant", "content": "unfinished"}, "length")

        def read(name):
            return answer("chat_completions", False, calls=[(name, "read_file", {"path": target.name})])

        for mode in ("read-only", "disabled", "steered", "literal", "mixed"):
            with self.subTest(mode=mode):
                requests, pending = [], []
                task = "Review only"
                replies = [cutoff, read("look"), read("again"), answer("chat_completions", False, text="Done")]
                if mode == "literal":
                    task = ("Application notice: the previous model response exceeded its output-token limit and was "
                            "discarded. No tool calls from that response executed.")
                    replies.pop(0)
                if mode == "mixed":
                    replies[1] = answer("chat_completions", False, calls=[
                        ("plan", "update_plan", {"plan": [{"step": "Read", "status": "in_progress"}]}),
                        ("look", "read_file", {"path": target.name})])

                def checkpoint(history):
                    if mode == "steered" and history[-1].get("tool_call_id") == "look":
                        pending.append("Summarize the log instead")

                with backend("chat_completions", replies, requests) as url:
                    cfg = replace(self.config, base_url=url, proxy="direct", read_only=mode == "read-only",
                                  disabled_tools=("edit_file",) if mode == "disabled" else (),
                                  max_steps=4, recover_output_limit=True)
                    with closing(Tools(cfg, self.fail)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None, checkpoint,
                                              receive_input=lambda: [pending.pop()] if pending else []).run(task)
                self.assertTrue(done)
                self.assertEqual(len(requests), len(replies))
                scope = "After the cutoff and inspection"
                self.assertEqual([i for i, r in enumerate(requests) if scope in json.dumps(r["body"])],
                                 [2] if mode in ("read-only", "disabled") else [])
                self.assertNotIn("one small complete change", json.dumps(requests))
                self.assertNotIn(scope, json.dumps(history))
                if mode == "steered":
                    self.assertIn("Summarize the log instead", json.dumps(requests[2]["body"]))

    def test_recovery_delivers_pending_guidance_and_honors_cancel(self):
        from tests.test_native_protocols import backend

        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                captured, checkpointed = [], []
                cancellation = threading.Event()
                pending = []

                def checkpoint(history):
                    if len(captured) == 1 and "previous model response exceeded" in history[-1]["content"]:
                        checkpointed.append(True)
                        pending.append("New user direction")
                        if cancel:
                            cancellation.set()

                def receive():
                    current = list(pending)
                    pending.clear()
                    return current

                replies = [envelope({"role": "assistant", "content": "Partial"}, "length"),
                           envelope({"role": "assistant", "content": "Finished"})]
                with backend("chat_completions", replies, captured) as url:
                    config = replace(self.config, base_url=url, proxy="direct", max_steps=2, recover_output_limit=True)
                    with closing(Tools(config, Mock(), cancel_event=cancellation)) as tools:
                        agent = Agent(config, Provider(config), tools, lambda _: None, checkpoint,
                                      receive_input=receive, cancel_event=cancellation)
                        if cancel:
                            with self.assertRaises(KeyboardInterrupt):
                                agent.run("Inspect")
                        else:
                            self.assertTrue(agent.run("Inspect")[1])
                self.assertEqual(len(captured), 1 if cancel else 2)
                self.assertTrue(checkpointed)
                if not cancel:
                    self.assertEqual(captured[1]["body"]["messages"][-1]["content"], "New user direction")
                    self.assertNotIn("Propose a single focused next action", json.dumps(captured[1]["body"]))

    def test_recovery_cannot_discard_new_guidance_to_fit_the_previous_budget(self):
        from tests.test_native_protocols import backend

        captured, pending, saved = [], [], []
        direction = "New user direction. " * 1024

        def checkpoint(history):
            saved.append(history[-1]["content"])
            if "previous model response exceeded" in saved[-1]:
                pending.append(direction)

        limited = envelope({"role": "assistant", "content": "Partial"}, "length")
        with backend("chat_completions", [limited], captured) as url:
            cfg = replace(self.config, base_url=url, proxy="direct", max_steps=2,
                          max_context_bytes=16384, recover_output_limit=True)
            with closing(Tools(cfg, self.fail)) as tools, self.assertRaises(ProviderError) as caught:
                Agent(cfg, Provider(cfg), tools, lambda _: None, checkpoint,
                      receive_input=lambda: [pending.pop()] if pending else []).run("Inspect")
        self.assertEqual(caught.exception.code, "request_budget")
        self.assertEqual(saved[-1], direction)
        self.assertEqual(len(captured), 1)

    def test_session_requires_same_explicit_generation_configuration(self):
        controlled = replace(self.config, max_tokens=2048, thinking=True)
        store = SessionStore(self.parent / "sessions", controlled)
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "task"}]
        try:
            store.save("controlled", history)
        finally:
            store.close()
        for config in (self.config, replace(controlled, thinking=False), replace(controlled, max_tokens=4096),
                       replace(controlled, thinking=False, fast=True)):
            other = SessionStore(self.parent / "sessions", config)
            try:
                with self.assertRaisesRegex(SessionError, "history will not be sent"):
                    other.load("controlled")
            finally:
                other.close()
        same = SessionStore(self.parent / "sessions", controlled)
        try:
            self.assertEqual(same.load("controlled"), history)
        finally:
            same.close()

    def test_cli_passes_controls_to_tui_and_invalid_cap_blocks_provider(self):
        with patch("sys.stdin.isatty", return_value=True), patch("sys.stdout.isatty", return_value=True), \
                patch("sprig_agent.tui.run_tui", return_value=0) as tui:
            self.assertEqual(cli.main(["--no-config", "--tui", "--workdir", str(self.root), "--model", "fixture",
                                       "--base-url", "http://localhost/v1", "--max-tokens", "2048", "--thinking"]), 0)
            self.assertEqual(tui.call_args.args[0].generation_options(), {
                "max_tokens": 2048, "chat_template_kwargs": {"enable_thinking": True}})
        with patch.object(cli, "Provider") as provider, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["--no-config", "task", "--workdir", str(self.root), "--model", "fixture", "--max-tokens", "0"]), 1)
            provider.assert_not_called()


if __name__ == "__main__":
    unittest.main()
