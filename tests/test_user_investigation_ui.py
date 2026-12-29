"""User-visible investigation controls through ordinary chat and Textual Enter."""
from contextlib import closing
from dataclasses import replace
import json
import unittest
from unittest.mock import Mock, patch

from textual.widgets import TextArea
from sprig_agent.agent import Agent
from sprig_agent.cli import chat
from sprig_agent.context import provider_messages
from sprig_agent.investigation_history import lookup
from sprig_agent.prompt_templates import PromptTemplate
from sprig_agent.tools import Tools
from tests import test_tui as ui
from tests.test_exploration import chat_reply


class DirectChatTests(unittest.TestCase):
    setUp = ui.TuiTests.setUp

    def test_chat_direct_request_and_explicit_share_are_distinct(self):
        cfg = replace(self.config, explore_enabled=True)
        saved, output, approve = [], [], Mock(side_effect=[True, False, True])
        with closing(Tools(cfg, approve)) as tools:
            provider = Mock()
            provider.complete.return_value = chat_reply(text="SENSITIVE-REPORT")
            agent = Agent(cfg, provider, tools, output.append, saved.append)

            def commands():
                yield "/investigate --requests 1 question"
                yield "/investigations list"
                key = lookup(saved[-1], tools, [])["reports"][0]["id"][:8]
                self.assertNotIn("SENSITIVE-REPORT", repr(provider_messages(cfg, saved[-1])))
                yield "/investigations share " + key
                self.assertNotIn("SENSITIVE-REPORT", repr(provider_messages(cfg, saved[-1])))
                yield "/investigations share " + key
                yield "/exit"

            with patch("builtins.input", side_effect=commands()):
                chat(agent, None, None, output.append, autostart=False)
            self.assertEqual(approve.call_count, 3)
            self.assertIn("SENSITIVE-REPORT", repr(provider_messages(cfg, saved[-1])))
            self.assertIn("SENSITIVE-REPORT", "\n".join(output))
            self.assertEqual(provider.complete.call_count, 1)

    def test_direct_request_never_consumes_pending_inputs(self):
        cfg = replace(self.config, explore_enabled=True)
        with closing(Tools(cfg, Mock())) as tools:
            output = []
            agent = Agent(cfg, Mock(), tools, output.append)
            with patch("builtins.input", side_effect=["/investigate new", "/exit"]):
                chat(agent, None, None, output.append, autostart=False,
                     pending_control=lambda *_: (None, {"pending_inputs": 1}))
            self.assertIn("pending", "\n".join(output))
            agent.provider.complete.assert_not_called()
            tools.approve.assert_not_called()


class DirectTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    click = ui.TuiTests.click
    send_text = ui.TuiTests.send_text

    async def test_enter_approves_a_report_and_a_later_share_without_running_a_parent(self):
        self.config = replace(self.config, explore_enabled=True)
        provider = ui.ScriptedProvider([ui.response("FINDING-ONE"), ui.response("FINDING-TWO"), ui.response("OK")])
        app = self.app(provider, save_session="direct")
        async with app.run_test(size=(80, 24)) as pilot:
            await self.send_text(pilot, "/investigate --requests 1 question")
            await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
            self.assertIn("EXPLORE", app.screen.description)
            self.assertEqual(provider.calls, [])
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: not app.busy)
            self.assertIn("FINDING-ONE", app.transcript)
            self.assertEqual(app.last_operation_status, 0)
            key = lookup(app.messages, app.tools, [])["reports"][0]["id"][:8]
            await self.send_text(pilot, "/investigate --resume " + key + " follow up")
            await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
            self.assertIn("FINDING-ONE", app.screen.description)
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: not app.busy)
            self.assertNotIn("FINDING-", repr(provider_messages(app.config, app.messages)))
            await self.send_text(pilot, "/investigations share " + key)
            await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
            self.assertIn("FINDING-TWO", app.screen.description)
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(len(provider.calls), 2)
            await self.send_text(pilot, "use the chosen report")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(len(provider.calls), 3)
            self.assertIn("FINDING-TWO", json.dumps(provider.calls[-1]))
            self.assertNotIn("FINDING-ONE", json.dumps(provider.calls[-1]))

    async def test_invalid_commands_keep_draft_and_never_fall_back_to_a_model_prompt(self):
        provider = ui.ScriptedProvider([])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.query_one("#task", TextArea)
            for task in ("/investigate --path", "/investigate question", "/investigate prompt\nsecond"):
                await self.send_text(pilot, task)
                self.assertEqual(editor.text, task)
                self.assertFalse(app.busy)
            self.assertEqual(provider.calls, [])

    async def test_same_named_user_template_keeps_precedence(self):
        self.config = replace(self.config, prompt_templates=(PromptTemplate("investigate", "My own $ARGUMENTS"),))
        provider = ui.ScriptedProvider([ui.response("OK")])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            await self.send_text(pilot, "/investigate original")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(provider.calls[0][-1]["content"], "My own original")
