"""Formatting from a user, and as a model tool on each transport."""
from contextlib import closing
from dataclasses import replace
import json
import sys
import unittest
from unittest.mock import patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.lsp_config import LspServer
from sprig_agent.provider import Provider
from sprig_agent.tools import Tools
from tests import test_lsp as fixture, test_settings as settings, test_tui as ui
from tests.test_glob_protocols import answer
from tests.test_lsp_rename import edit
from tests.test_native_protocols import backend

BEFORE = b"int  value;\r\n"
AFTER = b"int value;\r\n"


def files(root, state):
    (root / "main.cpp").write_bytes(BEFORE)
    (state / "format.json").write_text(json.dumps([edit(3, 5, " ")]), encoding="utf-8")


class FormatTransportTests(unittest.TestCase):
    setUp = fixture.LspTests.setUp
    server = fixture.LspTests.server

    def test_streamed_or_json_format_is_a_real_edit_and_receives_new_checks(self):
        for api in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(api=api, stream=stream):
                    files(self.root, self.state)
                    requests, approvals = [], []
                    action = {"action": "format", "server": "cpp", "path": "main.cpp", "tab_size": 2}
                    replies = [answer(api, stream, calls=[("format", "lsp", action)]), answer(api, stream, text="Done")]
                    with backend(api, replies, requests, stream=stream) as url:
                        check = (sys.executable, "-I", "-B", "-c",
                                 "from pathlib import Path; assert Path('main.cpp').read_bytes()==" + repr(AFTER))
                        config = Config(self.root, "fixture", base_url=url, wire_api=api, stream=stream, max_steps=2,
                                        lsp_servers=(self.server(),), checks=(check,), check_after_edit=True)
                        with closing(Tools(config, lambda text: approvals.append(text) or True)) as tools:
                            agent = Agent(config, Provider(config), tools, lambda _: None)
                            history, done = agent.run("Format main.cpp")
                            self.assertTrue(done)
                            self.assertEqual(agent.work_progress.file_changes, 1)
                            self.assertEqual(agent.edit_check_status, "passed")
                            self.assertTrue(any(row.get("sprig_check") == "acceptance" for row in history))
                            self.assertEqual(len(approvals), 4)
                            self.assertIn("format", json.dumps(requests[0]["body"]["tools"]))
                            self.assertEqual((self.root / "main.cpp").read_bytes(), AFTER)

    def test_local_chat_formats_selected_range_without_calling_provider(self):
        case = settings.SettingsTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        state = case.parent / "format-state"
        state.mkdir()
        files(case.root, state)
        command = [sys.executable, "-u", "-B", str(fixture.FIXTURE), str(state)]
        case.write('provider="p"\n[providers.p]\nmodel="fixture"\napi_key="cli-fixture-private-key"\n'
                   '[lsp.servers.cpp]\ncommand=' + json.dumps(command) + '\nlanguages={".cpp"="cpp"}\n')
        inputs = ["/lsp format cpp main.cpp 1 4 1 6 --tab-size 2", "y", "y", "/exit"]
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", side_effect=inputs), \
                patch.object(Provider, "complete", side_effect=AssertionError("unexpected request")):
            status, output, error = case.invoke(["--config", str(case.path), "--chat"])
        self.assertEqual(status, 2, error)
        self.assertIn("changed_files", output)
        self.assertNotIn("cli-fixture-private-key", output + error)
        self.assertEqual((case.root / "main.cpp").read_bytes(), AFTER)


class FormatTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp, asyncSetUp = ui.TuiTests.setUp, ui.TuiTests.asyncSetUp
    until, click = ui.TuiTests.until, ui.TuiTests.click

    async def test_enter_formats_only_after_separate_rpc_and_diff_approvals(self):
        state = self.parent / "format-state"
        state.mkdir()
        files(self.root, state)
        server = LspServer("cpp", (sys.executable, "-B", "-u", str(fixture.FIXTURE), str(state)), ((".cpp", "cpp"),))
        self.config = replace(self.config, lsp_servers=(server,))
        provider = ui.ScriptedProvider([])
        app = ui.TuiTests.app(self, provider)
        async with app.run_test(size=(80, 24)) as pilot:
            for decision in ("#reject", "#approve"):
                await ui.TuiTests.send_text(self, pilot, "/lsp format cpp main.cpp")
                await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
                first = app.screen
                self.assertIn("LSP format", first.description)
                await self.click(pilot, "#approve")
                await self.until(pilot, lambda: app.screen is not first and isinstance(app.screen, ui.ApprovalScreen))
                self.assertIn("+int value;", app.screen.description)
                self.assertFalse(app.tools.lsp_manager.clients)
                await self.click(pilot, decision)
                await self.until(pilot, lambda: not app.busy)
                self.assertEqual((self.root / "main.cpp").read_bytes(), AFTER if decision == "#approve" else BEFORE)
            self.assertEqual(provider.calls, [])
