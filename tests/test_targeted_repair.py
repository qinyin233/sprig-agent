"""A selected edit must still be the newest retained edit of that exact file."""

from dataclasses import replace
from unittest.mock import Mock, patch
import unittest

from sprig_agent.agent import Agent
from sprig_agent.cli import chat
from sprig_agent.session import validate_history
from tests import test_changes as changes, test_tui as ui
from tests.test_import_review import FIRST, SECOND, THIRD, BEFORE, AFTER, PREFIX


RESTORED = (PREFIX + FIRST + THIRD + SECOND + SECOND).encode()


class TargetedRepairTests(unittest.TestCase):
    setUp = changes.ChangeTests.setUp
    tools = changes.ChangeTests.tools
    edit = changes.ChangeTests.edit

    def seed(self, tools):
        path = self.root / "__init__.py"
        path.write_bytes(BEFORE.encode())
        self.edit(tools, path.name, FIRST, THIRD + SECOND)
        key = tools.history.state["records"][-1]["id"]
        self.edit(tools, "other.txt")
        self.prompts.clear()
        return path, key

    def test_chat_repairs_an_explicit_record_after_restart_without_touching_later_files(self):
        original = self.tools(persistent=True)
        path, key = self.seed(original)
        original.close()
        tools = self.tools(persistent=True)
        provider, out = Mock(), []
        history = [{"role": "system", "content": "fixture"}, {"role": "user", "content": "Update imports"}]
        agent = Agent(self.config, provider, tools, out.append)
        with patch("builtins.input", side_effect=["/repair", "/changes repair wrong", "/changes repair " + key, "/exit"]):
            status = chat(agent, None, history, out.append, autostart=False)
        self.assertEqual(len(self.prompts), 1)
        self.assertIn(key, self.prompts[0])
        self.assertIn("+" + FIRST, self.prompts[0])
        self.assertNotIn("other.txt", self.prompts[0])
        self.assertEqual(path.read_bytes(), RESTORED)
        self.assertEqual(status, 2)
        self.assertIn("repair of", history[-1]["content"])
        self.assertNotIn("PrivateOld", repr(history))
        self.assertEqual(history, validate_history(history))
        provider.complete.assert_not_called()
        self.assertTrue(tools.change_action("undo")["changed"])
        self.assertEqual(path.read_bytes(), AFTER.encode())
        self.assertEqual((self.root / "other.txt").read_bytes(), b"content")
        self.assertIn("redo", tools.change_action("repair", target=key)["error"])
        self.assertTrue(tools.change_action("redo")["changed"])
        self.assertEqual(path.read_bytes(), RESTORED)

    def test_earlier_record_cannot_bypass_permission_or_later_edits_of_same_path(self):
        tools = self.tools()
        path, key = self.seed(tools)
        for identity in (key[:8], "0" * 32, path.name, key + " X", 1, []):
            self.assertIn("error", tools.change_action("repair", target=identity))
        self.assertFalse(self.prompts)
        self.edit(tools, path.name, THIRD, FIRST)
        self.edit(tools, path.name, FIRST, THIRD)
        self.prompts.clear()
        self.assertIn("newer", tools.change_action("repair", target=key)["error"])
        self.assertEqual(path.read_bytes(), AFTER.encode())
        self.assertFalse(self.prompts)
        self.assertIn("error", tools.execute("repair", {"target": key}))

    def test_explicit_selection_does_not_authorize_approval_time_drift(self):
        for mode in ("decline", "changed", "excluded", "journal", "policy"):
            with self.subTest(mode=mode):
                tools = self.tools()
                (self.root / ".sprigignore").unlink(missing_ok=True)
                (self.root / "other.txt").unlink(missing_ok=True)
                path, key = self.seed(tools)

                def decide(_):
                    if mode == "changed":
                        path.write_bytes(b"# changed externally\n")
                    elif mode == "excluded":
                        (self.root / ".sprigignore").write_bytes(b"__init__.py\n")
                    elif mode == "journal":
                        tools.history.discard()
                    elif mode == "policy":
                        tools.config = replace(tools.config, read_only=True)
                    return mode != "decline"

                tools.approve = Mock(side_effect=decide)
                result = tools.change_action("repair", target=key)
                tools.approve.assert_called_once()
                self.assertFalse(result.get("changed"))
                self.assertEqual(path.read_bytes(), b"# changed externally\n" if mode == "changed" else AFTER.encode())


class TargetedTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    until = ui.TuiTests.until
    click = ui.TuiTests.click
    send_text = ui.TuiTests.send_text

    async def test_enter_selects_a_record_and_refusal_keeps_the_exact_proposal_rejectable(self):
        provider = ui.ScriptedProvider([])
        app = ui.TuiTests.app(self, provider)
        path = self.root / "__init__.py"
        path.write_bytes(BEFORE.encode())
        with patch.object(app.tools, "approve", return_value=True):
            for name, old, new in ((path.name, FIRST, THIRD + SECOND), ("other.txt", "", "other")):
                self.assertTrue(app.tools.execute("edit_file", {"path": name, "old": old, "new": new})["changed"])
        key = app.tools.history.state["records"][0]["id"]
        async with app.run_test(size=(80, 24)) as pilot:
            await self.send_text(pilot, "/changes repair nonsense")
            for decision in ("reject", "approve"):
                await self.send_text(pilot, "/changes repair " + key)
                await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
                self.assertIn("+" + FIRST, app.screen.description)
                self.assertIn(key, app.screen.description)
                await self.click(pilot, "#" + decision)
                await self.until(pilot, lambda: not app.busy)
                self.assertEqual(path.read_bytes(), AFTER.encode() if decision == "reject" else RESTORED)
            self.assertEqual(app.last_status, 2)
            self.assertEqual((self.root / "other.txt").read_bytes(), b"other")
            self.assertFalse(provider.calls)
