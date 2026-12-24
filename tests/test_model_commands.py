"""Model-proposed commands and user-configured checks are separate capabilities."""
from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.lsp_config import LspServer
from sprig_agent.mcp_config import McpServer
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer
from tests.test_native_protocols import backend
from tests import test_tui as ui
from tests.test_tui import ScriptedProvider, call, response


class ModelCommandsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.check = (sys.executable, "-I", "-B", "-c", "print('trusted check')")
        self.raw = [sys.executable, "-I", "-B", "-c",
                    "from pathlib import Path; Path('raw').touch()"]
        self.config = Config(self.root, "offline", model_commands="checks-only", checks=(self.check,),
                             check_before_task=True, max_steps=4, proxy="direct")

    def test_unoffered_raw_command_cannot_run_but_checks_still_need_separate_approval(self):
        provider = ScriptedProvider([call("raw", "run", {"argv": self.raw}),
                                     call("fixed", "run_check", {"index": 1}), response()])
        approvals = []
        with closing(Tools(self.config, lambda text: approvals.append(text) or True)) as tools:
            rows, done = Agent(self.config, provider, tools, lambda _: None).run("Check the project")
        self.assertFalse((self.root / "raw").exists())
        self.assertEqual(len(approvals), 3)
        self.assertTrue(all("trusted check" in text for text in approvals))
        self.assertTrue(done)
        results = {row["tool_call_id"]: json.loads(row["content"]) for row in rows if row["role"] == "tool"}
        self.assertIn("checks-only", results["raw"]["error"])
        self.assertFalse(results["fixed"]["overall_acceptance"])
        self.assertEqual([r["sprig_check"] for r in rows if "sprig_check" in r], ["baseline", "acceptance"])
        self.assertEqual(rows, validate_history(rows))

    def test_real_requests_offer_only_configured_checks_and_keep_file_tools(self):
        (self.root / ".git").mkdir()
        (self.root / "checks").mkdir()
        check = (sys.executable, "-I", "-B", "-c",
                 "from pathlib import Path; assert Path.cwd().name == 'checks'")
        hidden = {"run", "job", "git_status", "git_diff", "mcp", "lsp"}
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                captured, approvals = [], []
                replies = [answer(protocol, stream, calls=[("fixed", "run_check", {"index": 1})]),
                           answer(protocol, stream, text="Done")]
                with backend(protocol, replies, captured, stream=stream) as url:
                    cfg = replace(self.config, wire_api=protocol, stream=stream, base_url=url,
                                  checks=(check,), check_cwds=("checks",), background_enabled=True,
                                  mcp_servers=(McpServer("hidden-mcp", "https://example.invalid/mcp"),),
                                  lsp_servers=(LspServer("hidden-lsp", (sys.executable, "-I", "server.py"),
                                                        ((".py", "python"),)),))
                    with closing(Tools(cfg, lambda text: approvals.append(text) or True)) as tools:
                        rows, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Check")
                self.assertTrue(done)
                self.assertEqual(len(approvals), 3)
                self.assertEqual(len(captured), 2)
                for request in captured:
                    body = request["body"]
                    names = {item.get("function", item)["name"] for item in body["tools"]}
                    self.assertFalse(names & hidden, names)
                    self.assertTrue({"read_file", "edit_lines", "run_check"} <= names)
                    self.assertIn("checks-only", json.dumps(body))
                    self.assertNotIn("hidden-mcp", json.dumps(body))
                    self.assertNotIn("hidden-lsp", json.dumps(body))
                result = next(json.loads(r["content"]) for r in rows if r.get("tool_call_id") == "fixed")
                self.assertEqual(result["cwd"], "checks")
                self.assertEqual(result["returncode"], 0)

    def test_model_dispatch_blocks_indirect_commands_and_overrides_before_approval(self):
        approvals = []
        with closing(Tools(self.config, lambda text: approvals.append(text) or True)) as tools:
            with tools.instructions.model_action():
                for name in ("run", "job", "git_status", "git_diff", "mcp", "lsp"):
                    with self.subTest(name=name):
                        result = tools.execute(name, {"argv": self.raw} if name == "run" else {})
                        self.assertIn("checks-only", result["error"])
                for arg in ({"index": 1, "argv": self.raw}, {"index": 1, "cwd": "other"},
                            {"index": 1, "background": True}, {"index": True}, {"index": 0}):
                    self.assertIn("error", tools.execute("run_check", arg))
            self.assertEqual(approvals, [])
            self.assertFalse((self.root / "raw").exists())
            self.assertEqual(tools.execute("run", {"argv": list(self.check)})["returncode"], 0)
            self.assertEqual(len(approvals), 1)

    def test_policy_does_not_enable_disabled_checks_or_grant_approval(self):
        for value in ("always", None, True):
            with self.assertRaisesRegex(ValueError, "model_commands"):
                replace(self.config, model_commands=value)
        with self.assertRaisesRegex(ValueError, "disabled run"):
            replace(self.config, disabled_tools=("run",))
        with self.assertRaises(ValueError):
            replace(self.config, read_only=True)
        for checks, disabled in (((), ()), ((self.check,), ("run_check",))):
            cfg = replace(self.config, checks=checks, disabled_tools=disabled, check_before_task=False)
            provider = ScriptedProvider([call("try", "run_check", {"index": 1}), response()])
            approvals = []
            with closing(Tools(cfg, lambda text: approvals.append(text) or False)) as tools:
                rows, done = Agent(cfg, provider, tools, lambda _: None).run("Check")
            self.assertIn("error", json.loads(next(r for r in rows if r.get("tool_call_id") == "try")["content"]))
            self.assertEqual(len(approvals), len(checks))
            self.assertEqual(done, not checks)


class ModelCommandsTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    click = ui.TuiTests.click
    send_text = ui.TuiTests.send_text

    async def test_enter_blocks_raw_command_then_requires_diff_and_checkpoint_approval(self):
        self.config = replace(self.config, model_commands="checks-only", check_after_edit=True,
                              checks=((sys.executable, "-I", "-B", "-c", "print('fixed checkpoint')"),))
        path = self.root / "value.txt"
        path.write_bytes(b"before\n")
        provider = ScriptedProvider([
            call("raw", "run", {"argv": [sys.executable, "-c", "print('untrusted')"]}),
            call("change", "edit_file", {"path": path.name, "old": "before", "new": "after"}),
            response()])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            self.assertIn("仅固定检查", str(app.query_one("#context").render()))
            await self.send_text(pilot, "Repair")
            await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
            self.assertIn("+after", app.screen.description)
            self.assertEqual(path.read_bytes(), b"before\n")
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen)
                             and app.agent.edit_check_status == "running")
            self.assertIn("fixed checkpoint", app.screen.description)
            await self.click(pilot, "#reject")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(app.last_status, 2)
            self.assertEqual(path.read_bytes(), b"after\n")
            self.assertEqual(len(provider.calls), 2)
