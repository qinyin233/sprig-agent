"""Bound a single approved MCP watch and correlate the event before exposing its status."""
from contextlib import closing, contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import product
import json
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.mcp import local_arguments
from sprig_agent.mcp_config import McpServer
from sprig_agent.mcp_http import McpError
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests import test_mcp as mcp
from tests import test_tui as ui
from tests.fixtures import mcp_watch as peer
from tests.test_glob_protocols import answer
from tests.test_native_protocols import backend


@contextmanager
def listen_server(mode="normal"):
    state = SimpleNamespace(mode=mode, requests=[], headers=[], watching=threading.Event(),
                            closed=threading.Event())

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.requests.append(request)
            state.headers.append({k.lower(): v for k, v in self.headers.items()})
            listen = request["method"] == "subscriptions/listen"
            mode = state.mode
            rows = list(peer.events(request, mode))
            if listen:
                raw = b": heartbeat\n\n" + b"".join(
                    b"data: " + json.dumps(value).encode() + b"\r\n\r\n" for value in rows)
            else:
                raw = json.dumps(rows[0]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if listen else "application/json")
            stay = listen and mode in ("normal", "hold")
            if not stay:
                self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                for start in range(0, len(raw), 13):
                    self.wfile.write(raw[start:start + 13])
                self.wfile.flush()
                if listen:
                    state.watching.set()
                if stay:
                    self.close_connection = True
                    self.connection.settimeout(6)
                    if self.connection.recv(1) == b"":
                        state.closed.set()
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
                state.closed.set()
            except TimeoutError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        state.url = f"http://127.0.0.1:{server.server_port}/mcp"
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=.02))
        thread.start()
        try:
            yield state
        finally:
            server.shutdown()
            thread.join()


class McpWatchTests(unittest.TestCase):
    setUp = mcp.McpTests.setUp
    tools = mcp.McpTests.tools

    def stdio(self, mode="normal"):
        record = self.parent / (mode + ".jsonl")
        command = (sys.executable, "-I", "-u", "-B", str(Path(peer.__file__).resolve()), str(record), mode)
        endpoint = McpServer("fixture", transport="stdio", command=command, timeout=3, deadline=8)
        self.approvals = []
        tools = Tools(replace(self.config, mcp_servers=(endpoint,)),
                      lambda text: self.approvals.append(text) or True)
        self.addCleanup(tools.close)
        self.assertTrue(tools.mcp("connect", server="fixture")["approved"])
        return tools, record

    def test_resource_notification_does_not_authorize_a_read_or_adopt_body_data(self):
        approvals = []
        with listen_server() as state:
            tools = self.tools(state, approve=lambda text: approvals.append(text) or True)
            tools.mcp(**local_arguments("connect fixture"))
            status = tools.mcp(**local_arguments("watch fixture " + peer.URI))
            self.assertEqual(mcp.data(status), {"event": "notifications/resources/updated",
                                                 "watch": "changed", "content_fetched": False})
            self.assertEqual([r["method"] for r in state.requests], ["server/discover", "subscriptions/listen"])
            self.assertEqual(len(approvals), 2)
            self.assertIn(peer.URI, approvals[-1])
            self.assertIn("close this HTTP stream", approvals[-1])
            self.assertTrue(state.closed.wait(2))
            self.assertEqual(state.headers[-1]["mcp-method"], "subscriptions/listen")
            self.assertNotIn("mcp-name", state.headers[-1])
            params = state.requests[-1]["params"]
            self.assertEqual(params["notifications"], {"resourceSubscriptions": [peer.URI]})
            self.assertEqual(params["_meta"]["io.modelcontextprotocol/protocolVersion"], "2026-07-28")
            self.assertNotIn(peer.PRIVATE, repr(status))
            self.assertNotIn("ON-DEMAND-READ", repr(status))
            self.assertNotIn(peer.PRIVATE, repr(tools.mcp("result", result_id=status["result_id"])))
            self.assertEqual(len(state.requests), 2)
            self.assertIn("ON-DEMAND-READ", repr(tools.mcp(**local_arguments("read fixture " + peer.URI))))
            self.assertEqual(len(approvals), 3)
            self.assertEqual(state.requests[-1]["method"], "resources/read")

    def test_catalogue_notification_invalidates_cached_schemas_without_refreshing_them(self):
        with listen_server() as state:
            tools = self.tools(state)
            token = mcp.McpTests.ready(self, tools)
            for name in ("resources", "prompts", "tools"):
                row = mcp.data(tools.mcp(**local_arguments("watch fixture " + name)))
                self.assertEqual(row["watch"], "changed")
                self.assertEqual(row["event"], "notifications/" + name + "/list_changed")
                self.assertEqual(bool(tools.mcp_manager.tools.get("fixture")), name != "tools")
            with self.assertRaises(McpError):
                tools.mcp("call", server="fixture", name="echo", catalog_id=token)
            self.assertEqual([r["method"] for r in state.requests].count("tools/list"), 1)

    def test_declines_invalid_filters_disabled_capability_and_credentials_never_listen(self):
        with listen_server() as state:
            approvals = []
            tools = self.tools(state, approve=lambda p: approvals.append(p) or len(approvals) == 1,
                               api_key="MODEL-CREDENTIAL-FIXTURE")
            tools.mcp("connect", server="fixture")
            for args in ({}, {"name": "unknown"}, {"name": "tools", "uri": peer.URI},
                         {"arguments": {}, "uri": peer.URI}, {"uri": "relative"},
                         {"uri": "file://bad\nline"}, {"uri": "fixture://MODEL-CREDENTIAL-FIXTURE"}):
                with self.subTest(args=list(args)), self.assertRaises(McpError):
                    tools.mcp("watch", server="fixture", **args)
            self.assertFalse(tools.mcp("watch", server="fixture", uri=peer.URI)["approved"])
            self.assertEqual(len(approvals), 2)
            self.assertEqual(len(state.requests), 1)
            readonly = self.tools(state, approve=self.fail, read_only=True)
            self.assertFalse(readonly.mcp("watch", server="fixture", uri=peer.URI)["approved"])
        with listen_server("disabled") as state:
            tools = self.tools(state)
            tools.mcp("connect", server="fixture")
            with self.assertRaisesRegex(McpError, "advertise"):
                tools.mcp("watch", server="fixture", uri=peer.URI)
            self.assertEqual(len(state.requests), 1)
        with mcp.server("2025-11-25") as state:
            tools = self.tools(state, version="2025-11-25")
            tools.mcp("connect", server="fixture")
            before = len(state.requests)
            with self.assertRaisesRegex(McpError, "2026-07-28"):
                tools.mcp("watch", server="fixture", uri=peer.URI)
            self.assertEqual(len(state.requests), before)

    def test_bad_acknowledgements_unrequested_updates_or_abrupt_eof_never_look_successful(self):
        for mode in ("overbroad", "bad_ack", "before_ack", "wrong_id", "wrong_uri", "duplicate_ack",
                     "unexpected", "bad_end", "error", "eof"):
            with self.subTest(mode=mode), listen_server(mode) as state:
                tools = self.tools(state)
                tools.mcp("connect", server="fixture")
                result = tools.mcp("watch", server="fixture", uri=peer.URI)
                self.assertEqual(result["outcome"], "uncertain")
                self.assertFalse(result["automatic_retry"])
                self.assertNotIn(peer.PRIVATE, repr(result))
                self.assertNotIn("result_id", result)
                self.assertEqual(len(state.requests), 2)
                self.assertFalse(tools.mcp_manager.clients["fixture"].ready)

    def test_declined_subscription_and_graceful_close_report_distinct_status(self):
        for mode, outcome in (("disabled_ack", "unsupported"), ("end", "ended"), ("cancelled", "server_cancelled")):
            with self.subTest(mode=mode), listen_server(mode) as state:
                tools = self.tools(state)
                tools.mcp("connect", server="fixture")
                result = mcp.data(tools.mcp("watch", server="fixture", uri=peer.URI))
                self.assertEqual(result["watch"], outcome)
                self.assertNotIn(peer.PRIVATE, repr(result))
                self.assertTrue(tools.mcp_manager.clients["fixture"].ready)
                self.assertEqual(len(state.requests), 2)

    def test_http_acknowledged_timeout_and_user_cancellation_close_without_a_second_post(self):
        for reason in ("idle", "deadline", "user"):
            with self.subTest(reason=reason), listen_server("hold") as state:
                cancel = threading.Event()
                tools = self.tools(state, cancel=cancel)
                tools.mcp("connect", server="fixture")
                client = tools.mcp_manager.clients["fixture"]
                if reason == "user":
                    def stop():
                        if state.watching.wait(3):
                            cancel.set()
                    thread = threading.Thread(target=stop)
                    thread.start()
                    try:
                        with self.assertRaises(KeyboardInterrupt):
                            tools.mcp("watch", server="fixture", uri=peer.URI)
                    finally:
                        thread.join()
                        cancel.clear()
                else:
                    client.server = replace(client.server, timeout=.4 if reason == "idle" else 8,
                                            deadline=.4 if reason == "deadline" else 8)
                    result = mcp.data(tools.mcp("watch", server="fixture", uri=peer.URI))
                    self.assertEqual(result["watch"], "wait_expired")
                    self.assertTrue(client.ready)
                self.assertTrue(state.closed.wait(2))
                self.assertEqual(len(state.requests), 2)

    def stdio_idle_timeout(self, tools, *, after_ack):
        client = tools.mcp_manager.clients["fixture"]
        # Keep the real process, pipes and cancellation. Only expire the client's
        # idle clock once it has sent the request and reached the intended phase.
        elapsed = 0.0
        until = time.monotonic() + 10

        def pause(seconds):
            nonlocal elapsed
            self.assertLess(time.monotonic(), until, "stdio watch did not settle")
            if (not elapsed and client.request_sent and client.watch is not None
                    and client.watch.acknowledged == after_ack):
                elapsed = client.server.timeout + .1
            else:
                time.sleep(seconds)

        clock = SimpleNamespace(monotonic=lambda: elapsed, sleep=pause)
        with patch("sprig_agent.mcp_stdio.time", clock):
            result = tools.mcp("watch", server="fixture", uri=peer.URI)
        self.assertGreater(elapsed, 0, "did not reach the expected watch phase")
        self.assertLess(elapsed, client.server.deadline)
        return result

    def test_stdio_timeout_before_ack_is_uncertain_and_closes_without_retry(self):
        tools, _ = self.stdio("no_ack")
        result = self.stdio_idle_timeout(tools, after_ack=False)
        self.assertEqual(result["outcome"], "uncertain")
        self.assertIn("timed out", result["error"])
        self.assertFalse(result["automatic_retry"])
        self.assertNotIn("content", result)
        self.assertFalse(tools.mcp_manager.clients["fixture"].status()["process_running"])

    def test_stdio_sends_one_matching_cancel_and_ignores_a_racing_terminal_response(self):
        for mode, expected in (("normal", "changed"), ("late", "changed"), ("hold", "wait_expired"),
                               ("disabled_ack", "unsupported")):
            with self.subTest(mode=mode):
                tools, record = self.stdio(mode)
                client = tools.mcp_manager.clients["fixture"]
                if mode == "hold":
                    result = self.stdio_idle_timeout(tools, after_ack=True)
                else:
                    result = tools.mcp("watch", server="fixture", uri=peer.URI)
                self.assertIn("content", result, result.get("error"))
                self.assertEqual(mcp.data(result)["watch"], expected)
                self.assertIn("notifications/cancelled", self.approvals[-1])
                self.assertNotIn(peer.PRIVATE, repr(result))
                self.assertTrue(client.ready)
                self.assertIn("ON-DEMAND-READ", repr(tools.mcp("read_resource", server="fixture", uri=peer.URI)))
                self.assertEqual(len(self.approvals), 3)
                rpc = [json.loads(line) for line in record.read_text().splitlines()]
                self.assertEqual([r["method"] for r in rpc], ["server/discover", "subscriptions/listen",
                                                               "notifications/cancelled", "resources/read"])
                self.assertNotIn("id", rpc[2])
                self.assertEqual(rpc[2]["params"]["requestId"], rpc[1]["id"])
                self.assertTrue(client.status()["process_running"])
                tools.close()

    def test_stdio_end_does_not_cancel_an_already_closed_request(self):
        for mode in ("end", "cancelled"):
            with self.subTest(mode=mode):
                tools, record = self.stdio(mode)
                result = tools.mcp("watch", server="fixture", name="prompts")
                self.assertEqual(mcp.data(result)["watch"], "ended" if mode == "end" else "server_cancelled")
                self.assertIn("ON-DEMAND-READ", repr(tools.mcp("read_resource", server="fixture", uri=peer.URI)))
                self.assertNotIn("notifications/cancelled", record.read_text())
                tools.close()

    def test_mismatched_stdio_frames_close_the_owned_process_and_do_not_retry(self):
        tools, record = self.stdio("wrong_uri")
        result = tools.mcp("watch", server="fixture", uri=peer.URI)
        self.assertEqual(result["outcome"], "uncertain")
        self.assertFalse(tools.mcp_manager.clients["fixture"].status()["process_running"])
        self.assertEqual(len(record.read_text().splitlines()), 2)

    def test_watch_is_available_without_notification_text_in_the_next_native_request(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream), listen_server() as state:
                captured, approvals = [], []
                replies = [answer(protocol, stream, calls=[("one", "mcp", {"action": "connect", "server": "f"})]),
                           answer(protocol, stream, calls=[("two", "mcp", {"action": "watch", "server": "f",
                                                                          "uri": peer.URI})]),
                           answer(protocol, stream, text="done")]
                with backend(protocol, replies, captured, stream=stream) as url:
                    server = McpServer("f", state.url, timeout=3, deadline=5, proxy="direct")
                    cfg = Config(self.root, "fixture", base_url=url, proxy="direct", wire_api=protocol,
                                 stream=stream, mcp_servers=(server,))
                    with closing(Tools(cfg, lambda text: approvals.append(text) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        history, done = agent.run("watch a resource once")
                self.assertTrue(done)
                self.assertEqual(validate_history(history), history)
                self.assertIn("content_fetched", repr(captured[-1]["body"]))
                self.assertNotIn(peer.PRIVATE, repr((history, captured)))
                self.assertEqual(len(approvals), 2)
                self.assertEqual(len(state.requests), 2)


class WatchTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    send_text = ui.TuiTests.send_text
    until = ui.TuiTests.until
    click = ui.TuiTests.click

    async def decide(self, pilot, command, approve=True):
        await self.send_text(pilot, command)
        await self.until(pilot, lambda: isinstance(pilot.app.screen, ui.ApprovalScreen))
        await self.click(pilot, "#approve" if approve else "#reject")

    async def test_enter_watch_reject_read_and_cancel_never_send_an_implicit_model_query(self):
        with listen_server() as state:
            server = McpServer("fixture", state.url, timeout=8, deadline=12, proxy="direct")
            self.config = replace(self.config, mcp_servers=(server,))
            provider = ui.ScriptedProvider([])
            app = self.app(provider)
            async with app.run_test(size=(80, 24)) as pilot:
                await self.decide(pilot, "/mcp connect fixture")
                await self.until(pilot, lambda: not app.busy)
                await self.decide(pilot, "/mcp watch fixture " + peer.URI)
                await self.until(pilot, lambda: not app.busy)
                self.assertTrue(state.closed.is_set())
                await self.decide(pilot, "/mcp read fixture " + peer.URI, approve=False)
                await self.until(pilot, lambda: not app.busy)
                self.assertEqual(len(state.requests), 2)
                state.mode = "hold"
                state.closed.clear()
                state.watching.clear()
                await self.decide(pilot, "/mcp watch fixture tools")
                await self.until(pilot, state.watching.is_set)
                await pilot.press("ctrl+c")
                await self.until(pilot, lambda: not app.busy and state.closed.is_set())
                self.assertEqual(app.last_operation_status, 130)
                self.assertFalse(provider.calls)
                self.assertEqual([item["method"] for item in state.requests],
                                 ["server/discover", "subscriptions/listen", "subscriptions/listen"])

    async def test_cancel_active_stdio_watch_stops_process_without_read_or_replay(self):
        record = self.parent / "watch.jsonl"
        command = (sys.executable, "-I", "-u", "-B", str(Path(peer.__file__).resolve()), str(record), "hold")
        server = McpServer("fixture", transport="stdio", command=command, timeout=10, deadline=12)
        self.config = replace(self.config, mcp_servers=(server,))
        provider = ui.ScriptedProvider([])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            await self.decide(pilot, "/mcp connect fixture")
            await self.until(pilot, lambda: not app.busy)
            client = app.tools.mcp_manager.clients["fixture"]
            await self.decide(pilot, "/mcp watch fixture prompts")
            await self.until(pilot, lambda: client.watch is not None and client.watch.acknowledged)
            await pilot.press("ctrl+c")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(app.last_operation_status, 130)
            self.assertFalse(client.status()["process_running"])
            self.assertFalse(provider.calls)
        log = [json.loads(line)["method"] for line in record.read_text().splitlines()]
        self.assertEqual(log[:2], ["server/discover", "subscriptions/listen"])
        self.assertLessEqual(len(log), 3)
        self.assertNotIn("resources/read", log)
