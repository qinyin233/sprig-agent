"""Document and range formatting through the real stdio and approval boundary."""
import json
import unittest
from unittest.mock import Mock

from sprig_agent.agent import Agent
from sprig_agent.lsp import local_arguments
from sprig_agent.lsp_client import LspError
from tests import test_lsp as fixture
from tests.test_lsp_rename import edit


class LspFormattingTests(unittest.TestCase):
    setUp = fixture.LspTests.setUp
    server = fixture.LspTests.server
    tools = fixture.LspTests.tools
    mode = fixture.LspTests.mode

    def test_change_during_server_approval_blocks_operation_without_dispatch(self):
        self.propose([edit()])
        target = self.root / "main.cpp"
        def change(_):
            target.write_bytes(b"external")
            return True
        tools = self.tools(approve=change)
        result = self.run_format(tools)
        self.assertIn("error", result)
        self.assertEqual(target.read_bytes(), b"external")
        self.assertFalse((self.state / "rpc.jsonl").exists())
        self.assertFalse(tools.history.state["records"])

    def test_owner_cancellation_and_new_path_policy_block_the_file_after_rpc(self):
        self.propose([edit()])
        target = self.root / "main.cpp"
        original = target.read_bytes()
        for mode in ("reset", "cancel", "exclude"):
            tools = self.tools()
            def decide(text):
                if text.startswith("WRITE"):
                    if mode == "cancel":
                        self.cancel.set()
                    elif mode == "reset":
                        tools.lsp_manager.reset()
                    else:
                        (self.root / ".sprigignore").write_bytes(b"main.cpp\n")
                return True
            tools.approve = decide
            with self.subTest(mode=mode):
                if mode == "cancel":
                    with self.assertRaises(KeyboardInterrupt):
                        self.run_format(tools)
                    self.cancel.clear()
                else:
                    self.assertIn("error", self.run_format(tools))
                self.assertFalse(tools.lsp_manager.clients)
                self.assertFalse(tools.history.state["records"])
                self.assertEqual(target.read_bytes(), original)

    def test_surrogate_new_text_and_bom_replacement_are_invalid(self):
        path = self.root / "main.cpp"
        path.write_bytes("\ufeffvalue\n".encode())
        for proposal in ([edit(0, 1, "")], [edit(1, 6, "\ud800")]):
            self.propose(proposal)
            result = self.run_format(self.tools())
            self.assertIn("error", result)
            self.assertEqual(path.read_bytes(), "\ufeffvalue\n".encode())
        self.assertEqual(len(self.approvals), 2)

    def propose(self, edits):
        (self.state / "format.json").write_text(json.dumps(edits), encoding="utf-8")

    def run_format(self, tools, **extra):
        return tools.execute("lsp", {"action": "format", "server": "cpp", "path": "main.cpp", **extra})

    def rpc(self):
        return [json.loads(row) for row in (self.state / "rpc.jsonl").read_text(encoding="utf-8").splitlines()]

    def test_file_format_uses_configured_stdio_and_fresh_full_diff_after_shutdown(self):
        path = self.root / "main.cpp"
        content = "🎍symbol()  \r\nlast\r\n".encode()
        path.write_bytes(content)
        self.propose([edit(10, 12, "")])
        tools = self.tools()
        def decide(text):
            self.approvals.append(text)
            if len(self.approvals) == 2:
                self.assertEqual(tools.lsp_manager.clients, {})
                self.assertIn("-🎍symbol()  ", text)
                self.assertIn("+🎍symbol()", text)
            self.assertEqual(path.read_bytes(), content)
            return True
        tools.approve = decide
        result = self.run_format(tools)
        self.assertTrue(result.get("changed"), result)
        self.assertEqual(result["action"], "format")
        self.assertEqual(result["changed_files"], 1)
        self.assertTrue(result["not_acceptance"])
        self.assertEqual(len(self.approvals), 2)
        self.assertIn("LSP format via cpp", self.approvals[0])
        self.assertIn('"tabSize": 4', self.approvals[0])
        self.assertEqual(path.read_bytes(), "🎍symbol()\r\nlast\r\n".encode())
        request, = [row for row in self.rpc() if row.get("method") == "textDocument/formatting"]
        self.assertEqual(request["params"], {"textDocument": {"uri": path.resolve(strict=True).as_uri()},
                                             "options": {"tabSize": 4, "insertSpaces": True}})
        tools.approve = lambda _: True
        self.assertTrue(tools.change_action("undo")["changed"])
        self.assertEqual(path.read_bytes(), content)
        self.assertTrue(tools.change_action("redo")["changed"])
        self.assertEqual(path.read_bytes(), "🎍symbol()\r\nlast\r\n".encode())

    def test_unicode_range_is_exclusive_and_server_cannot_modify_outside_it(self):
        tools = self.tools()
        path = self.root / "main.cpp"
        path.write_bytes("🎍  x()  \nend\n".encode())
        options = dict(line=1, column=2, end_line=1, end_column=4, tab_size=8, insert_spaces=False)
        for edits in ([edit(0, 2, "other")], [edit(4, 4, "x")], [edit(2, 4, ""), edit(0, 1, "", 1)]):
            self.propose(edits)
            self.assertIn("error", self.run_format(tools, **options))
            self.assertEqual(path.read_bytes(), "🎍  x()  \nend\n".encode())
        self.assertEqual(len(self.approvals), 3)
        self.propose([edit(2, 4, "\t")])
        result = self.run_format(tools, **options)
        self.assertTrue(result.get("changed"), result)
        self.assertEqual(path.read_bytes(), "🎍\tx()  \nend\n".encode())
        requests = [row for row in self.rpc() if row.get("method") == "textDocument/rangeFormatting"]
        self.assertEqual(len(requests), 4)
        self.assertEqual(requests[-1]["params"]["range"], edit(2, 4)["range"])
        self.assertEqual(requests[-1]["params"]["options"], {"tabSize": 8, "insertSpaces": False})
        self.assertNotIn("position", requests[-1]["params"])

    def test_permissions_invalid_options_and_mixed_actions_are_rejected_before_rpc(self):
        for options in ({"read_only": True}, {"disabled_tools": ("read_file",)},
                        {"disabled_tools": ("edit_file",)}, {"disabled_tools": ("lsp",)}):
            tools = self.tools(**options)
            self.assertIn("error", self.run_format(tools))
            menu = Agent(tools.config, Mock(), tools, lambda _: None).schemas
            lsp = [s["function"] for s in menu if s["function"]["name"] == "lsp"]
            if lsp:
                self.assertNotIn("format", lsp[0]["parameters"]["properties"]["action"]["enum"])
                self.assertNotIn("tab_size", lsp[0]["parameters"]["properties"])
        tools = self.tools()
        for extra in ({"tab_size": True}, {"tab_size": 17}, {"tab_size": 0}, {"insert_spaces": 1},
                      {"line": 1, "column": 1}, {"line": 1, "column": 2, "end_line": 1, "end_column": 2},
                      {"end_line": 1, "end_column": 2}, {"new_name": "a"}, {"query": ""},
                      {"action": "symbols", "insert_spaces": False}, {"action": "status", "tab_size": 4}):
            with self.subTest(extra=extra):
                self.assertIn("error", self.run_format(tools, **extra))
        self.assertEqual(self.approvals, [])
        self.assertFalse((self.state / "rpc.jsonl").exists())

    def test_null_empty_unchanged_and_unadvertised_have_no_file_approval(self):
        for edits in (None, [], [edit(2, 8, "symbol")]):
            self.propose(edits)
            result = self.run_format(self.tools())
            self.assertEqual(result.get("changed"), False, result)
            self.assertNotIn("error", result)
        self.mode("no_format")
        self.assertIn("error", self.run_format(self.tools()))
        self.assertEqual(len([r for r in self.rpc() if r.get("method") == "textDocument/formatting"]), 3)
        self.assertEqual(len(self.approvals), 4)

    def test_malformed_overlapping_and_unsafe_text_never_reaches_write(self):
        tools = self.tools()
        source = (self.root / "main.cpp").read_bytes()
        for edits in ({"changes": {}}, [edit(1, 2)], [edit(), edit()], [dict(edit(), command="run")],
                      [edit(2, 8, "model-fixture-secret")], [edit(2, 8, "a\0b")], [edit(0, 0, "")] * 513):
            self.propose(edits)
            before = len(self.approvals)
            result = self.run_format(tools)
            self.assertIn("error", result)
            self.assertEqual(len(self.approvals), before + 1)
            self.assertNotIn("model-fixture-secret", repr(result))
            self.assertEqual((self.root / "main.cpp").read_bytes(), source)

    def test_decline_either_approval_or_change_file_during_review(self):
        self.propose([edit(2, 8, "symbol ")])
        path = self.root / "main.cpp"
        original = path.read_bytes()
        for decisions in ([False], [True, False]):
            refuse = Mock(side_effect=decisions)
            result = self.run_format(self.tools(approve=refuse))
            self.assertEqual(refuse.call_count, len(decisions))
            self.assertFalse(result.get("changed"))
            self.assertEqual(path.read_bytes(), original)
        def drift(text):
            if text.startswith("WRITE"):
                path.write_bytes(b"external\n")
            return True
        result = self.run_format(self.tools(approve=drift))
        self.assertIn("error", result)
        self.assertFalse(result.get("changed"))
        self.assertEqual(path.read_bytes(), b"external\n")

    def test_cli_parsing_and_option_validation(self):
        args = local_arguments('format cpp "src/my file.cpp" 1 3 2 4 --tabs --tab-size 8')
        self.assertEqual(args, {"action": "format", "server": "cpp", "path": "src/my file.cpp",
                                "line": 1, "column": 3, "end_line": 2, "end_column": 4,
                                "tab_size": 8, "insert_spaces": False})
        self.assertEqual(local_arguments("format cpp f.cpp"),
                         {"action": "format", "server": "cpp", "path": "f.cpp"})
        for args in ("1", "1 2", "1 2 3", "--tab-size", "--tab-size 0", "--tabs --tabs",
                     "--tab-size 2 --tab-size 4", "--write", "1 2 3 4 5"):
            with self.subTest(args=args), self.assertRaises((LspError, ValueError)):
                local_arguments("format cpp f.cpp " + args)
