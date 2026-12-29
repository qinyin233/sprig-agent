"""Offline help and catalog discovery must never execute a task."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
import os
import unittest
from unittest.mock import Mock, patch

from sprig_agent import cli
from sprig_agent.cli_help import SprigParser, TOPICS
from sprig_agent.local_commands import command_help, command_matches
from sprig_agent.picker import PickerScreen
from sprig_agent.prompt_templates import PromptTemplate
from tests import test_tui as ui


class HelpTests(unittest.TestCase):
    def help(self, *args, status=0):
        normal, error = StringIO(), StringIO()
        with redirect_stdout(normal), redirect_stderr(error), patch.object(cli, "Provider") as provider, \
                patch.object(cli, "Tools") as tools, patch.dict(os.environ, {"COLUMNS": "80", "NO_COLOR": "1"}):
            with self.assertRaises(SystemExit) as exit_info:
                cli.main(["--config", "not_a_real_config.toml", *args])
        self.assertEqual(exit_info.exception.code, status)
        provider.assert_not_called()
        tools.assert_not_called()
        return normal.getvalue() + error.getvalue()

    def test_quick_start_and_all_options_still_visible(self):
        complete = self.help("--help")
        start = "\n".join(complete.splitlines()[:18])
        for label in ("--init-config", "--doctor", "--tui", "--read-only", "--help TOPIC", "Enter"):
            self.assertIn(label, start)
        for flag in ("--check", "--metrics", "--tui", "--resume", "--model", "--no-stream", "--ref-file"):
            self.assertIn(flag, complete)
        self.assertEqual(self.help("-h", "all"), complete)

    def test_only_relevant_options_for_each_topic(self):
        actual = self.help("--help", "files")
        for flag in ("--file-tail", "--pdf-pages", "--ref-file", "--file-range"):
            self.assertIn(flag, actual)
        self.assertNotIn("--model", actual)
        self.assertNotIn("--prune-sessions", actual)
        self.assertLess(len(actual), len(self.help("--help")) // 2)
        self.assertIn("--wire-api", self.help("--help=models"))
        self.assertIn("--session-usage", self.help("-h", "sessions"))

    def test_each_parser_action_assigned_once_and_documented(self):
        parser = SprigParser()
        with patch.object(cli, "SprigParser", return_value=parser), \
                patch.object(parser, "parse_args", side_effect=SystemExit), self.assertRaises(SystemExit):
            cli.main([])
        names = [next(opt[2:] for opt in action.option_strings if opt.startswith("--"))
                 for action in parser._actions if action.option_strings]
        listed = [name for _, flags in TOPICS.values() for name in flags.split()]
        self.assertCountEqual(names, listed)
        self.assertTrue(all(action.help for action in parser._actions))
        for topic, (_, flags) in TOPICS.items():
            text = parser.topic_help(topic)
            for name in flags.split():
                self.assertIn("--" + name, text)

    def test_unknown_help_topic_prints_choices_without_echoing_it(self):
        output = self.help("--help", "private-value", status=2)
        self.assertIn("models", output)
        self.assertNotIn("private-value", output)

    def test_keyword_ranking_and_safe_template_labels(self):
        self.assertEqual(command_matches("撤销")[0][0], "/undo")
        self.assertEqual(command_matches("/MODel")[0][0], "/model")
        self.assertEqual(command_matches("附件 日志")[0][0], "/add")
        self.assertEqual(command_matches("switch model")[0][0], "/model")
        review = (PromptTemplate("review", "private body", "Inspect"),)
        self.assertEqual(list(dict(command_matches("/REVIEW", templates=review))), ["/review"])
        self.assertIn("/changes", dict(command_matches("review", templates=review)))
        self.assertIn("/review", dict(command_matches("/rev", templates=review)))
        self.assertIn("/changes", dict(command_matches("/review")))
        self.assertIn("/repair", [name for name, _ in command_matches("")])
        self.assertNotIn("/files", command_help("附件", tui=False))
        self.assertNotIn("private-test", command_help("private-test"))
        self.assertEqual(command_matches("a" * 257), [])
        template = PromptTemplate("pdf", "do not search prompt body", "private description")
        options = dict(templates=(template,), safe=lambda value: value.replace("private", "***"))
        self.assertFalse(command_matches("private", **options))
        self.assertFalse(command_matches("prompt body", **options))
        choices = dict(command_matches("pdf", **options))
        self.assertIn("***", choices["/pdf"])
        self.assertNotIn("发", choices["/pdf"])
        warning = command_help("pdf", templates=(template,))
        self.assertIn("同名任务模板", warning)
        self.assertNotIn("private", warning)
        self.assertNotIn("prompt body", warning)

    def test_chat_search_neither_contacts_the_model_nor_echoes_unknown_queries(self):
        output = []
        agent = Mock()
        agent.config.prompt_templates = ()
        with patch("builtins.input", side_effect=["/help 换模型", "/help unknown-private", "/exit"]):
            self.assertEqual(cli.chat(agent, None, None, output.append), 0)
        self.assertIn("/model ", "\n".join(output))
        self.assertNotIn("unknown-private", "\n".join(output))
        agent.run.assert_not_called()


class HelpTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    send_text = ui.TuiTests.send_text

    async def test_help_keywords_and_picker_complete_only(self):
        provider = ui.ScriptedProvider([])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            await self.send_text(pilot, "/help")
            self.assertIn("/help all", app.transcript)
            self.assertNotIn("/models unfavorite", app.transcript)
            await self.send_text(pilot, "/help 附件 日志")
            self.assertIn("--tail N", app.transcript)
            await self.send_text(pilot, "/help all")
            self.assertIn("/models unfavorite", app.transcript)
            editor = app.query_one("#task")
            for keyword, expected in (("/撤销", "/undo "), ("/help 换模型", "/model ")):
                editor.load_text(keyword)
                await pilot.press("tab")
                await self.until(pilot, lambda: isinstance(app.screen, PickerScreen) and app.screen.values)
                await pilot.press("enter")
                await self.until(pilot, lambda: not isinstance(app.screen, PickerScreen))
                self.assertEqual(editor.text, expected)
            self.assertFalse(provider.calls)
            self.assertIsNone(app.messages)

    async def test_keyboard_access_to_late_entries_and_escape_does_not_replace_draft(self):
        self.config = replace(self.config, prompt_templates=(PromptTemplate("zzz", "private body", "最后一个"),))
        provider = ui.ScriptedProvider([])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            editor = app.query_one("#task")
            editor.load_text("/")
            await pilot.press("tab")
            await self.until(pilot, lambda: isinstance(app.screen, PickerScreen) and len(app.screen.values) > 20)
            self.assertIn("/merge-worktree", app.screen.values)
            self.assertIn("/zzz", app.screen.values)
            app.screen.query_one("#picker-query").value = "最后一个"
            await self.until(pilot, lambda: app.screen.values == ["/zzz"])
            await pilot.press("escape")
            self.assertEqual(editor.text, "/")
            self.assertFalse(provider.calls)
