"""An approved multi-file change introduces a call but omits the matching import."""

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.cli import chat
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.tools import Tools
from tests import test_tui as ui
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


CALLER = "pkg/entry.py"
SOURCE = "pkg/errors.py"
EXPORT = "pkg/__init__.py"
OLD = {CALLER: "\ufefffrom .errors import InputError\r\n\r\ndef run():\r\n    raise InputError()",
       SOURCE: "class InputError(Exception): pass\n", EXPORT: "from .errors import InputError\n"}
NEW = {CALLER: OLD[CALLER].replace("raise InputError()", "raise MissingValue()"),
       SOURCE: OLD[SOURCE] + "class MissingValue(InputError): pass\n",
       EXPORT: OLD[EXPORT] + "from .errors import MissingValue\n"}
FIXED = NEW[CALLER].replace("\r\n\r\n", "\r\nfrom .errors import MissingValue\r\n\r\n")


def prepare(root, old=OLD):
    (root / "pkg").mkdir(exist_ok=True)
    for path, source in old.items():
        (root / path).write_bytes(source.encode())


def manifest(handles, updated=NEW):
    return {"files": [{"path": path, "read_id": handles[path],
                       "edits": [{"start_line": 1, "end_line": len(OLD[path].splitlines()),
                                  "new": source.removeprefix("\ufeff")}]}
                      for path, source in updated.items()]}


def submit(tools, updated=NEW):
    handles = {path: tools.read_file(path)["read_id"] for path in updated}
    return tools.execute("patch_files", manifest(handles, updated))


class SiblingImports(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        prepare(self.root)
        self.config = Config(self.root, "fixture", api_key="fixture-import-secret", syntax_guard=True)
        self.prompts = []

    def tools(self, approve=None):
        tools = Tools(self.config, approve or (lambda text: self.prompts.append(text) or True))
        self.addCleanup(tools.close)
        return tools

    def test_chat_targets_earlier_caller_without_an_extra_request_and_can_undo(self):
        tools = self.tools()
        self.assertEqual(submit(tools)["changed_files"], 3)
        provider = Mock()
        messages = [{"role": "system", "content": "fixture"}, {"role": "user", "content": "Fix dispatch"}]
        output = []
        agent = Agent(self.config, provider, tools, output.append)
        with patch("builtins.input", side_effect=["/changes repair-import", "/exit"]):
            status = chat(agent, None, messages, output.append, autostart=False)
        provider.complete.assert_not_called()
        self.assertEqual(len(self.prompts), 4, output)
        self.assertIn("possible NameError", self.prompts[0])
        self.assertIn("+from .errors import MissingValue", self.prompts[-1])
        self.assertIn("REPAIR", self.prompts[-1])
        self.assertEqual((self.root / CALLER).read_bytes(), FIXED.encode())
        self.assertEqual(status, 2)
        self.assertIn("repair of", messages[-1]["content"])
        self.assertNotIn("MissingValue", json.dumps(messages))
        self.assertTrue(tools.change_action("undo")["changed"])
        for path, source in NEW.items():
            self.assertEqual((self.root / path).read_bytes(), source.encode())

    def test_fresh_approval_and_change_during_review_cover_every_batch_member(self):
        for changed in (None, CALLER, SOURCE, EXPORT):
            with self.subTest(changed=changed):
                prepare(self.root)
                self.prompts.clear()

                def approve(text):
                    self.prompts.append(text)
                    if len(self.prompts) <= 3:
                        return True
                    if changed:
                        (self.root / changed).write_bytes(b"external = True\n")
                    return bool(changed)

                tools = self.tools(approve)
                self.assertEqual(submit(tools)["changed_files"], 3)
                self.assertIn("error", tools.execute("repair", {"target": "import"}))
                result = tools.change_action("repair", target="import")
                self.assertEqual(len(self.prompts), 4, result)
                if changed:
                    self.assertIn("error", result)
                else:
                    self.assertFalse(result["approved"])
                self.assertEqual(len(tools.history.state["records"]), 3)
                for path, source in NEW.items():
                    self.assertEqual((self.root / path).read_bytes(),
                                     b"external = True\n" if path == changed else source.encode())

    def test_protocols_receive_only_positions_for_complete_approved_matching_patches(self):
        reads = [(f"read{i}", "read_file", {"path": name}) for i, name in enumerate(OLD)]
        for protocol in ("chat_completions", "messages", "responses"):
            for reject_last in (False, True):
                with self.subTest(protocol=protocol, reject_last=reject_last):
                    prepare(self.root)
                    requests, output = [], []
                    approve = Mock(side_effect=[True, True, not reject_last])

                    def change(payload):
                        handles = {row["path"]: row["read_id"] for row in values(payload)
                                   if "read_id" in row and "content" in row}
                        return answer(protocol, True, calls=[("change", "patch_files", manifest(handles))])

                    replies = [answer(protocol, True, calls=reads), change, answer(protocol, True, text="Done")]
                    with backend(protocol, replies, requests, stream=True) as url:
                        config = replace(self.config, wire_api=protocol, base_url=url, proxy="direct", stream=True,
                                         max_steps=3, max_context_bytes=32768)
                        with closing(Tools(config, approve)) as tools:
                            history, _ = Agent(config, Provider(config), tools, output.append).run("Update all")
                    self.assertEqual(approve.call_count, 3)
                    self.assertTrue(all(row["bytes"] <= config.max_context_bytes for row in requests))
                    self.assertNotIn("sibling_import", json.dumps(history))
                    self.assertNotIn("MissingValue", "".join(output))
                    hints = [row["sibling_import"] for row in values(requests[-1]["body"]) if "sibling_import" in row]
                    if reject_last:
                        self.assertEqual(hints, [])
                    else:
                        self.assertEqual(hints, [{"file": 2, "definition_line": 2, "related_import_line": 1}])
                        self.assertIn("/changes repair-import", "".join(output))
                    self.assertEqual((self.root / CALLER).read_bytes(), NEW[CALLER].encode())

    def test_unrelated_definitions_dropped_anchor_and_local_bindings_do_not_trigger(self):
        for updated in (
            {**NEW, SOURCE: OLD[SOURCE] + "# class MissingValue: ...\n"},
            {**NEW, SOURCE: NEW[SOURCE] + "MissingValue = None\n"},
            {**NEW, SOURCE: OLD[SOURCE] + "@register\nclass MissingValue(InputError): pass\n"},
            {**NEW, CALLER: NEW[CALLER].replace("from .errors import InputError", "from .other import InputError")},
            {**NEW, CALLER: NEW[CALLER].replace("run()", "run(MissingValue)")},
            {**NEW, CALLER: NEW[CALLER].replace("MissingValue()", "MissingValue")},
            {**NEW, CALLER: NEW[CALLER].replace("InputError", "*")},
            {**NEW, CALLER: NEW[CALLER].replace("InputError", "(InputError,)")},
            {**NEW, CALLER: NEW[CALLER].replace("    raise", "    from .errors import MissingValue\r\n    raise")},
            {**NEW, SOURCE: NEW[SOURCE] + "def factory(): pass\n",
             CALLER: NEW[CALLER].replace("MissingValue()", "MissingValue(factory())")},
        ):
            with self.subTest(updated=updated):
                prepare(self.root)
                self.prompts.clear()
                tools = self.tools()
                self.assertEqual(submit(tools, updated)["changed_files"], 3)
                self.assertIn("error", tools.change_action("repair", target="import"))
                self.assertEqual(len(self.prompts), 3)

    def test_separate_or_ambiguous_definitions_never_cross_paths(self):
        for extra in ("other", "pkg/additional"):
            with self.subTest(extra=extra):
                prepare(self.root)
                self.prompts.clear()
                path = extra + "/errors.py" if extra == "other" else extra + ".py"
                (self.root / path).parent.mkdir(exist_ok=True)
                (self.root / path).write_bytes(OLD[SOURCE].encode())
                tools = self.tools()
                edits = {k: v for k, v in NEW.items() if k != SOURCE or extra != "other"}
                args = manifest({name: tools.read_file(name)["read_id"] for name in edits}, edits)
                args["files"].append({"path": path, "read_id": tools.read_file(path)["read_id"],
                                      "edits": [{"start_line": 1, "end_line": 1, "new": NEW[SOURCE]}]})
                self.assertTrue(tools.execute("patch_files", args)["changed"])
                self.assertIn("error", tools.change_action("repair", target="import"))
                self.assertEqual(len(self.prompts), len(args["files"]))

    def test_does_not_skip_later_edits_or_discard_redo(self):
        tools = self.tools()
        self.assertTrue(submit(tools)["changed"])
        tools.edit_file("other.py", "", "v = 1\n")
        self.assertIn("error", tools.change_action("repair", target="import"))
        self.assertTrue(tools.change_action("undo")["changed"])
        self.assertIn("redo", tools.change_action("repair", target="import")["error"])
        self.assertEqual(len(self.prompts), 5)

    def test_function_import_can_precede_first_import_without_moving_the_bom(self):
        tools = self.tools()
        updated = {CALLER: NEW[CALLER].replace("MissingValue()", "Failure()"),
                   SOURCE: OLD[SOURCE] + "def Failure(): return InputError()\n"}
        self.assertTrue(submit(tools, updated)["changed"])
        self.assertTrue(tools.change_action("repair", target="import")["changed"])
        expected = updated[CALLER].replace("\ufeff", "\ufefffrom .errors import Failure\r\n")
        self.assertEqual((self.root / CALLER).read_bytes(), expected.encode())

    def test_policy_and_backup_identity_are_rechecked(self):
        for revoke in ("path", "secret", "read-only", "read_file", "edit_file", "edit_lines", "revision"):
            with self.subTest(revoke=revoke):
                prepare(self.root)
                ignore = self.root / ".sprigignore"
                ignore.unlink(missing_ok=True)
                self.prompts.clear()
                tools = self.tools()
                self.assertTrue(submit(tools)["changed"])
                if revoke == "path":
                    ignore.write_text(SOURCE + "\n", encoding="utf-8")
                elif revoke == "revision":
                    new = self.root / "new.py"
                    new.write_bytes(NEW[SOURCE].encode())
                    new.replace(self.root / SOURCE)
                elif revoke == "secret":
                    tools.config = replace(self.config, secret_values=("MissingValue",))
                elif revoke == "read-only":
                    tools.config = replace(self.config, read_only=True)
                else:
                    tools.config = replace(self.config, disabled_tools=(revoke,))
                result = tools.change_action("repair", target="import")
                self.assertIn("error", result)
                self.assertNotIn("MissingValue", json.dumps(result))
                self.assertEqual(len(self.prompts), 3)

    def test_privacy_revocation_during_approval_blocks_the_entire_proposal(self):
        def approve(text):
            self.prompts.append(text)
            if text.startswith("REPAIR"):
                (self.root / ".sprigignore").write_text(SOURCE + "\n", encoding="utf-8")
            return True

        tools = self.tools(approve)
        self.assertTrue(submit(tools)["changed"])
        self.assertIn("error", tools.change_action("repair", target="import"))
        self.assertEqual((self.root / CALLER).read_bytes(), NEW[CALLER].encode())
        self.assertEqual(len(self.prompts), 4)

    def test_cancel_while_comparing_does_not_create_a_repair_or_request_approval(self):
        tools = self.tools()
        self.assertTrue(submit(tools)["changed"])
        with patch.object(tools.index.syntax, "diagnostics", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                tools.change_action("repair", target="import")
        self.assertEqual(len(self.prompts), 3)
        self.assertEqual(len(tools.history.state["records"]), 3)


class ImportTui(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    click = ui.TuiTests.click
    send_text = ui.TuiTests.send_text

    async def test_enter_reviews_a_distinct_batch_repair_without_another_model_turn(self):
        prepare(self.root)
        calls = [ui.call(f"edit{i}", "edit_file", {"path": path, "old": OLD[path], "new": NEW[path]})
                 ["tool_calls"][0] for i, path in enumerate(OLD)]
        provider = ui.ScriptedProvider([{"role": "assistant", "content": None, "tool_calls": calls},
                                        ui.response("Done")])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            await self.send_text(pilot, "Update the package")
            for _ in range(3):
                await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
                previous = app.screen
                await self.click(pilot, "#approve")
                await self.until(pilot, lambda: app.screen is not previous)
            await self.until(pilot, lambda: not app.busy)
            for choice in ("reject", "approve"):
                await self.send_text(pilot, "/changes repair-import")
                await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
                self.assertIn("+from .errors import MissingValue", app.screen.description)
                await self.click(pilot, "#" + choice)
                await self.until(pilot, lambda: not app.busy)
                expected = FIXED if choice == "approve" else NEW[CALLER]
                self.assertEqual((self.root / CALLER).read_bytes(), expected.encode())
            self.assertEqual(app.last_status, 2)
            self.assertIn("repair of", app.messages[-1]["content"])
            self.assertEqual(len(provider.calls), 2)
