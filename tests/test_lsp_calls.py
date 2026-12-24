"""Public semantic call navigation with a disposable stdio language server."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from itertools import product
import json
import sys
import time
import unittest
from unittest.mock import patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.tools import Tools
from tests import test_lsp as lsp, test_settings as settings, test_tui as ui
from tests.test_glob_protocols import answer, values
from tests.test_mcp_stdio import rows, running
from tests.test_native_protocols import backend


def span(line, start, end):
    return {"start": {"line": line, "character": start}, "end": {"line": line, "character": end}}


def symbol(path, name, selection, extent=None):
    return {"uri": path.as_uri(), "name": name, "kind": 12,
            "range": extent or selection, "selectionRange": selection}


class CallHierarchyTests(unittest.TestCase):
    server, tools, mode, unpack = lsp.LspTests.server, lsp.LspTests.tools, lsp.LspTests.mode, lsp.LspTests.unpack

    def setUp(self):
        lsp.LspTests.setUp(self)
        self.caller = self.root / "caller.cpp"
        self.caller.write_bytes("void drive() {\r\n  /*🎍*/symbol(); symbol();\r\n}\r\n".encode())
        self.target = symbol(self.root / "main.cpp", "symbol", span(0, 2, 8))
        self.target["data"] = {"opaque": ["SERVER-ONLY", 3]}
        self.driver = symbol(self.caller, "drive", span(0, 5, 10),
                             {"start": span(0, 0, 0)["start"], "end": span(2, 0, 1)["end"]})
        self.sites = [span(1, 8, 14), span(1, 18, 24)]
        self.fixture(prepareCallHierarchy=[self.target],
                     incomingCalls=[{"from": self.driver, "fromRanges": self.sites}])

    def fixture(self, **results):
        (self.state / "hierarchy.json").write_text(json.dumps(results), encoding="utf8")

    def query(self, tools, action="incoming_calls", **values):
        return tools.execute("lsp", {"action": action, "path": "main.cpp", "line": 1, "column": 2, **values})

    def test_incoming_preserves_server_data_privately_and_reports_all_sites_in_the_caller(self):
        result = self.unpack(self.query(self.tools()))
        self.assertEqual(result["target"]["name"], "symbol")
        self.assertEqual(result["target"]["start_column"], 2)
        edge, = result["results"]
        self.assertEqual((edge["caller"]["name"], edge["caller"]["start_line"]), ("drive", 1))
        self.assertEqual(edge["site_path"], "caller.cpp")
        self.assertEqual([(s["start_line"], s["start_column"], s["end_column"]) for s in edge["sites"]],
                         [(2, 8, 14), (2, 18, 24)])
        self.assertFalse(result["complete_project_index"])
        self.assertNotIn("SERVER-ONLY", json.dumps(result))
        self.assertNotIn("file:", json.dumps(result))
        self.assertNotIn("read_id", json.dumps(result))
        self.assertEqual(len(self.approvals), 1)
        self.assertIn("prepareCallHierarchy", self.approvals[0])
        self.assertIn("callHierarchy/incomingCalls", self.approvals[0])
        rpc = [r for r in rows(self.state) if "method" in r]
        self.assertEqual(rpc[0]["params"]["capabilities"]["textDocument"]["callHierarchy"],
                         {"dynamicRegistration": False})
        self.assertEqual(rpc[-2]["params"]["position"], {"line": 0, "character": 2})
        self.assertEqual(rpc[-1]["params"], {"item": self.target})
        self.assertEqual(sum(r["method"] == "textDocument/didOpen" for r in rpc), 1)

    def test_outgoing_sites_use_prepared_caller_even_when_query_is_in_another_file(self):
        self.fixture(prepareCallHierarchy=[self.driver],
                     outgoingCalls=[{"to": self.target, "fromRanges": self.sites}])
        result = self.unpack(self.query(self.tools(), "outgoing_calls"))
        edge, = result["results"]
        self.assertEqual(result["target"]["path"], "caller.cpp")
        self.assertEqual(edge["callee"]["path"], "main.cpp")
        self.assertEqual(edge["site_path"], "caller.cpp")
        self.assertEqual([(s["start_line"], s["start_column"]) for s in edge["sites"]], [(2, 8), (2, 18)])
        self.assertNotIn("SERVER-ONLY", json.dumps(result))
        self.assertIn("callHierarchy/outgoingCalls", self.approvals[0])
        self.assertEqual(rows(self.state)[-1]["params"], {"item": self.driver})

    def test_direction_request_keeps_standard_item_including_opaque_data_only(self):
        expected = dict(self.target, tags=[1], detail="PRIVATE DETAIL")
        untrusted = dict(expected, command={"command": "not a query"}, extra="unknown")
        self.fixture(prepareCallHierarchy=[untrusted], incomingCalls=[])
        visible = self.unpack(self.query(self.tools()))
        self.assertEqual(rows(self.state)[-1]["params"], {"item": expected})
        self.assertNotIn("PRIVATE DETAIL", json.dumps(visible))
        self.assertNotIn("SERVER-ONLY", json.dumps(visible))

    def test_approval_distinguishes_query_target_from_other_synchronized_documents(self):
        tools = self.tools()
        self.unpack(tools.execute("lsp", {"action": "symbols", "path": self.caller.name}))
        self.unpack(self.query(tools))
        prompt = self.approvals[-1]
        self.assertIn("caller.cpp", prompt)
        self.assertIn('Query target: "main.cpp" at line 1, column 2 (1-based Unicode)', prompt)
        self.assertIn('UTF-16): {"line": 0, "character": 2}', prompt)

    def test_multiple_targets_require_explicit_selection_bound_to_source_and_independent_of_order(self):
        tools = self.tools()
        other = dict(self.driver, name="symbol", data=5)
        self.fixture(prepareCallHierarchy=[other, self.target], incomingCalls=[])
        preview = self.unpack(self.query(tools, "call_hierarchy"))
        choices = self.unpack(self.query(tools))
        self.assertEqual(preview["candidates"], choices["candidates"])
        self.assertTrue(choices["selection_required"])
        self.assertNotIn("SERVER-ONLY", json.dumps(choices))
        self.assertFalse(any(r.get("method") == "callHierarchy/incomingCalls" for r in rows(self.state)))
        selected = choices["candidates"][1]["target_id"]
        refreshed = dict(self.target, data={"opaque": "REISSUED"})
        self.fixture(prepareCallHierarchy=[refreshed, other], incomingCalls=[])
        value = self.unpack(self.query(tools, target_id=selected))
        self.assertEqual(value["results"], [])
        self.assertEqual(value["target"]["path"], "main.cpp")
        self.assertEqual(rows(self.state)[-1]["params"], {"item": refreshed})
        self.assertIn(selected, self.approvals[-1])
        (self.root / "main.cpp").write_bytes((lsp.SOURCE + "// changed\n").encode())
        self.fixture(prepareCallHierarchy=[refreshed], incomingCalls=[])
        self.assertIn("target", self.query(tools, target_id=selected)["error"])
        self.assertEqual(sum(r.get("method") == "callHierarchy/incomingCalls" for r in rows(self.state)), 1)
        self.assertEqual(len(self.approvals), 4)

    def test_private_external_and_malformed_targets_cannot_be_queried_or_exposed(self):
        tools = self.tools()
        (self.root / ".env").write_bytes(self.caller.read_bytes())
        (self.parent / "outside.cpp").write_bytes(self.caller.read_bytes())
        hidden = [dict(self.driver, uri=p.as_uri(), name="BLOCKED")
                  for p in (self.root / ".env", self.parent / "outside.cpp")]
        bad = [dict(self.driver, selectionRange=span(4, 0, 4), name="BLOCKED"),
               dict(self.driver, name="model-fixture-secret"), dict(self.driver, uri="https://example.invalid/")]
        self.fixture(prepareCallHierarchy=hidden + [self.target],
                     incomingCalls=[{"from": self.driver, "fromRanges": self.sites}])
        choices = self.unpack(self.query(tools))
        self.assertEqual(choices["omitted"], 2)
        self.assertEqual(len(choices["candidates"]), 1)
        self.assertTrue(choices["selection_required"])
        self.assertNotIn("BLOCKED", json.dumps(choices))
        self.assertFalse(any(r.get("method") == "callHierarchy/incomingCalls" for r in rows(self.state)))
        incoming = [{"from": c, "fromRanges": self.sites} for c in [*hidden, *bad, self.driver]]
        incoming.append({"from": self.driver, "fromRanges": [span(1, 5, 6)]})  # halfway through 🎍
        self.fixture(prepareCallHierarchy=[self.target], incomingCalls=incoming)
        result = self.unpack(self.query(tools))
        self.assertEqual(result["omitted"], 6)
        self.assertEqual([e["caller"]["name"] for e in result["results"]], ["drive"])
        for marker in ("BLOCKED", "secret", "file:", "outside.cpp", "example.invalid", ".env"):
            self.assertNotIn(marker, json.dumps(result))

    def test_prepared_symbol_in_a_second_file_changes_during_outgoing_query(self):
        tools = self.tools()
        self.mode("pause_calls")
        self.fixture(prepareCallHierarchy=[self.driver], outgoingCalls=[{"to": self.target, "fromRanges": self.sites}])
        with ThreadPoolExecutor(1) as pool:
            rpc = pool.submit(self.query, tools, "outgoing_calls")
            try:
                self.wait_for_call()
                self.caller.write_bytes(self.caller.read_bytes() + b"// changed\r\n")
            finally:
                (self.state / "release").touch()
            result = rpc.result(timeout=5)
        self.assertIn("changed", result.get("error", ""))
        self.assertNotIn("result_id", result)

    def wait_for_call(self):
        end = time.monotonic() + 5
        while not (self.state / "at_call").exists():
            if time.monotonic() > end:
                self.fail("directional request never reached the language server")
            time.sleep(.01)

    def test_cancel_during_second_rpc_stops_the_owned_process_without_retry(self):
        tools = self.tools()
        self.mode("pause_calls")
        with ThreadPoolExecutor(1) as pool:
            rpc = pool.submit(self.query, tools)
            try:
                self.wait_for_call()
                self.cancel.set()
                with self.assertRaises(KeyboardInterrupt):
                    rpc.result(timeout=5)
            finally:
                (self.state / "release").touch()
                self.cancel.clear()
        sent = rows(self.state)
        self.assertEqual(sum(r.get("method") == "callHierarchy/incomingCalls" for r in sent), 1)
        self.assertFalse(any(running(row["started"]) for row in sent if "started" in row))

    def test_paged_sites_are_historical_and_expire_when_private_without_replay(self):
        self.fixture(prepareCallHierarchy=[self.target],
                     incomingCalls=[{"from": self.driver, "fromRanges": self.sites * 32}])
        tools = self.tools(max_output=1024)
        page = self.query(tools)
        self.assertFalse(page["complete"])
        parts = []
        while True:
            self.assertLessEqual(len(json.dumps(page, ensure_ascii=False).encode()), 1024)
            parts.append(page["content"])
            if page["next_offset"] is None:
                break
            page = tools.execute("lsp", {"action": "result", "result_id": page["result_id"],
                                         "offset": page["next_offset"]})
            self.assertTrue(page["historical"])
        self.assertEqual(len(json.loads("".join(parts))["results"][0]["sites"]), 64)
        (self.root / ".sprigignore").write_bytes(b"caller.cpp\n")
        result = tools.execute("lsp", {"action": "result", "result_id": page["result_id"]})
        self.assertIn("error", result)
        self.assertNotIn("caller.cpp", json.dumps(result))
        self.assertEqual(len(self.approvals), 1)
        self.assertEqual(sum(r.get("method") == "callHierarchy/incomingCalls" for r in rows(self.state)), 1)

    def test_large_file_full_site_budget_with_mixed_line_ends_and_new_snapshot(self):
        tools = self.tools()
        source = self.root / "main.cpp"
        for pad in ("🎍", "aa"):
            raw = "void f() {}\nvoid g() {\r\n" + ("/*" + pad + "*/f();\r") * 512 + "}\n" + "// note\n" * 60000
            source.write_bytes(raw.encode())
            self.fixture(prepareCallHierarchy=[symbol(source, "f", span(0, 5, 6))],
                         incomingCalls=[{"from": symbol(source, "g", span(1, 5, 6)),
                                         "fromRanges": [span(i + 2, 6, 7) for i in range(512)]}])
            page = self.query(tools, column=6)
            parts = [page["content"]]
            while page["next_offset"] is not None:
                page = tools.execute("lsp", {"action": "result", "result_id": page["result_id"],
                                             "offset": page["next_offset"]})
                parts.append(page["content"])
            edge, = json.loads("".join(parts))["results"]
            self.assertEqual([(s["start_line"], s["start_column"]) for s in edge["sites"]],
                             [(i + 3, 5 + len(pad)) for i in range(512)])

    def test_invalid_selection_and_disabled_queries_never_start_server_or_prompt(self):
        tools = self.tools()
        for action, extra in (("call_hierarchy", {"target_id": "call-" + "a" * 24}),
                              ("definition", {"target_id": "call-" + "a" * 24}),
                              ("incoming_calls", {"target_id": "../x"}),
                              ("incoming_calls", {"target_id": 8}),
                              ("incoming_calls", {"query": "no"}),
                              ("incoming_calls", {"column": 100})):
            self.assertIn("error", self.query(tools, action, **extra))
        for options in ({"read_only": True}, {"disabled_tools": ("lsp",)}, {"disabled_tools": ("read_file",)}):
            self.assertIn("error", self.query(self.tools(**options)))
        self.assertEqual(rows(self.state), [])
        self.assertEqual(self.approvals, [])

    def test_unsupported_oversize_or_malformed_hierarchies_return_no_partial_data(self):
        edge = {"from": self.driver, "fromRanges": self.sites}
        for mode, prepared, incoming in (("no_hierarchy", [self.target], []), ("normal", {}, []),
                                         ("normal", [self.target] * 33, []), ("normal", [self.target], {}),
                                         ("normal", [self.target], [edge] * 513),
                                         ("normal", [self.target], [dict(edge, fromRanges=self.sites * 257)])):
            with self.subTest(mode=mode, targets=len(prepared), count=len(incoming)):
                self.mode(mode)
                self.fixture(prepareCallHierarchy=prepared, incomingCalls=incoming)
                tools = self.tools()
                result = self.query(tools)
                self.assertIn("error", result)
                self.assertNotIn("result_id", result)
                self.assertNotIn("SERVER-ONLY", json.dumps(result))
                tools.close()

    def test_empty_unavailable_and_duplicate_server_resolutions_do_not_guess(self):
        tools = self.tools()
        self.fixture(prepareCallHierarchy=None)
        self.assertFalse(self.unpack(self.query(tools))["available"])
        self.fixture(prepareCallHierarchy=[self.target], incomingCalls=None)
        self.assertFalse(self.unpack(self.query(tools))["available"])
        self.fixture(prepareCallHierarchy=[self.target], incomingCalls=[])
        self.assertTrue(self.unpack(self.query(tools))["available"])
        self.fixture(prepareCallHierarchy=[self.target, dict(self.target, data={"different": True})])
        result = self.unpack(self.query(tools))
        self.assertTrue(result["selection_required"])
        self.assertIn("ambiguous", self.query(tools, target_id=result["candidates"][0]["target_id"])["error"])
        self.assertEqual(sum(r.get("method") == "callHierarchy/incomingCalls" for r in rows(self.state)), 2)

    def test_cli_preview_and_approved_incoming_query_run_locally(self):
        case = settings.SettingsTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.root = self.root
        command = [sys.executable, "-u", "-B", str(lsp.FIXTURE), str(self.state)]
        case.write('provider="p"\n[providers.p]\nmodel="fixture"\napi_key="model-cli-fixture-secret"\n'
                   '[lsp.servers.cpp]\ncommand=' + json.dumps(command) + '\nlanguages={".cpp"="cpp"}\n')
        inputs = iter(['/lsp call_hierarchy cpp "main.cpp" 1 2', 'yes',
                       '/lsp incoming_calls cpp "main.cpp" 1 2', 'yes', '/exit'])
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", side_effect=lambda *_: next(inputs)), \
                patch.object(Provider, "complete", side_effect=AssertionError("unexpected model request")):
            status, output, error = case.invoke(["--config", str(case.path), "--chat"])
        self.assertEqual(status, 2, error)
        self.assertIn("target_id", output)
        self.assertIn("drive", output)
        self.assertIn("caller.cpp:2:8", output)
        self.assertIn("caller.cpp:2:18", output)
        self.assertIn("/lsp result lsp-", output)
        self.assertNotIn("SERVER-ONLY", output + error)
        self.assertEqual(sum(r.get("method") == "textDocument/prepareCallHierarchy" for r in rows(self.state)), 2)
        self.assertEqual(sum(r.get("method") == "callHierarchy/incomingCalls" for r in rows(self.state)), 1)

    def test_three_protocols_select_a_caller_read_its_real_version_edit_and_verify(self):
        self.fixture(prepareCallHierarchy=[self.driver, self.target],
                     incomingCalls=[{"from": self.driver, "fromRanges": self.sites}])
        initial = self.caller.read_bytes()
        check = (sys.executable, "-I", "-B", "-c",
                 "from pathlib import Path; assert 'return;' in Path('caller.cpp').read_text(encoding='utf8')")
        query = {"action": "incoming_calls", "path": "main.cpp", "line": 1, "column": 2}
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.caller.write_bytes(initial)
                captured, approvals = [], []

                def choose(body):
                    choice = next(row for row in values(body) if row.get("path") == "main.cpp" and "target_id" in row)
                    return answer(protocol, stream, calls=[("pick", "lsp", {**query, "target_id": choice["target_id"]})])

                def inspect(body):
                    edge = next(row for row in values(body) if row.get("site_path") == self.caller.name)
                    args = {"path": edge["site_path"], "offset": edge["sites"][0]["start_line"], "limit": 1}
                    return answer(protocol, stream, calls=[("read", "read_file", args)])

                def propose(body):
                    source = next(row for row in values(body) if row.get("path") == self.caller.name and "read_id" in row)
                    args = {"path": self.caller.name, "read_id": source["read_id"],
                            "edits": [{"start_line": 2, "end_line": 2, "lines": ["  return;"]}]}
                    return answer(protocol, stream, calls=[("edit", "edit_lines", args)])

                replies = [answer(protocol, stream, calls=[("lookup", "lsp", query)]), choose, inspect, propose,
                           answer(protocol, stream, text="Updated caller")]
                with backend(protocol, replies, captured, stream=stream) as url:
                    config = Config(self.root, "fixture", base_url=url, wire_api=protocol, stream=stream, proxy="direct",
                                    max_steps=5, lsp_servers=(self.server(),), checks=(check,))
                    with closing(Tools(config, lambda text: approvals.append(text) or True)) as tools:
                        history, done = Agent(config, Provider(config), tools, lambda _: None).run("Update the caller")
                self.assertTrue(done)
                self.assertEqual(len(approvals), 4)
                self.assertTrue(history[-1]["tool_call_id"].startswith("sprig-check-"))
                self.assertEqual(json.loads(history[-1]["content"])["returncode"], 0)
                self.assertEqual(self.caller.read_bytes(), b"void drive() {\r\n  return;\r\n}\r\n")
                self.assertNotIn("SERVER-ONLY", json.dumps(captured))
                tool = next(item.get("function", item) for item in captured[0]["body"]["tools"]
                            if item.get("function", item)["name"] == "lsp")
                props = tool.get("parameters", tool.get("input_schema"))["properties"]
                self.assertIn("target_id", props)
                self.assertTrue({"incoming_calls", "outgoing_calls", "call_hierarchy"} <= set(props["action"]["enum"]))


class CallHierarchyTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp, asyncSetUp = ui.TuiTests.setUp, ui.TuiTests.asyncSetUp
    until, click, send_text = ui.TuiTests.until, ui.TuiTests.click, ui.TuiTests.send_text
    server, fixture = lsp.LspTests.server, CallHierarchyTests.fixture

    async def test_enter_reject_then_accept_outgoing_displays_source_locations_locally(self):
        self.state = self.parent / "state"
        self.state.mkdir()
        path = self.root / "main file.cpp"
        path.write_bytes("void test() { run(); }\nvoid run();\n".encode())
        self.fixture(prepareCallHierarchy=[symbol(path, "test", span(0, 5, 9))],
                     outgoingCalls=[{"to": symbol(path, "run", span(1, 5, 8)), "fromRanges": [span(0, 14, 17)]}])
        self.config = replace(self.config, lsp_servers=(self.server(),), model_commands="checks-only")
        provider = ui.ScriptedProvider([])
        app = ui.TuiTests.app(self, provider)
        async with app.run_test(size=(80, 24)) as pilot:
            for decision in ("reject", "approve"):
                await self.send_text(pilot, '/lsp outgoing_calls cpp "main file.cpp" 1 6')
                await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
                self.assertIn("callHierarchy/outgoingCalls", app.screen.description)
                await self.click(pilot, "#" + decision)
                await self.until(pilot, lambda: not app.busy)
                if decision == "reject":
                    self.assertEqual(rows(self.state), [])
            self.assertEqual(provider.calls, [])
            self.assertIn("main file.cpp:2:6", app.transcript)
            self.assertIn("main file.cpp:1:15", app.transcript)
            self.assertIn("/lsp result lsp-", app.transcript)
