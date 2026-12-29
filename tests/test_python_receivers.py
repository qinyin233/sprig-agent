"""Newly invalid bound calls must not consume a write approval."""
from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import tool_result
from tests.test_native_protocols import backend
from tests.test_patch_retry import retry_id
from tests.test_python_binding_guard import entry


BASE = ("class Parent(Exception):\n"
        "    def __init__(self, message, context=None):\n"
        "        super().__init__(message)\n"
        "\n"
        "class Child(Parent):\n"
        "    def __init__(this, message, context=None):\n"
        "        super().__init__(message, context)\n")


class ReceiverGuardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / "module.py"
        self.path.write_text(BASE, encoding="utf-8", newline="")
        self.approve = Mock(return_value=True)
        self.config = Config(self.root, "local", python_binding_guard=True)

    def tools(self, **options):
        return self.enterContext(closing(Tools(replace(self.config, **options), self.approve)))

    def test_extra_explicit_receiver_is_blocked_with_source_free_locations(self):
        result = self.tools().edit_file("module.py", "__(message, context)", "__(this, message, context)")
        self.assertFalse(result["changed"])
        self.assertEqual(result["edit_failure"], {"reason": "python_binding", "issue": "extra_receiver",
                                                   "via": "super", "line": 7, "declaration_line": 2, "positional": 3})
        self.assertIn("already supplies", result["error"])
        for private in ("Parent", "Child", "message", "context", "this"):
            self.assertNotIn(private, json.dumps(result))
        self.approve.assert_not_called()
        self.assertEqual(self.path.read_bytes(), BASE.encode())

    def test_combined_range_uses_final_callee_signature_and_preserves_approval(self):
        tools = self.tools()
        identity = tools.read_file("module.py")["read_id"]
        calls = [("edit_lines", entry("module.py", identity, 2, 2, ["    def __init__(self, other, message, context):"]), None),
                 ("edit_lines", entry("module.py", identity, 7, 7, ["        super().__init__(this, message, context)"]), None)]
        with tools.edit_batch(calls, model_action=False) as blocked:
            self.assertIsNone(blocked)
            outputs = [tools.execute(name, args) for name, args, _ in calls]
        self.assertTrue(outputs[-1]["changed"])
        self.approve.assert_called_once()

    def test_receiver_already_bound_by_instance_and_class_methods(self):
        for kind, code, call in [
            ("instance", "    def format(self, word): pass\n    def start(origin):", "origin.format(origin, 'hello')"),
            ("class", "    @classmethod\n    def format(cls, word): pass\n    @classmethod\n    def start(cls):",
             "cls.format(cls, 'hello')"),
            ("instance", "    def format(self, a, *, b): pass\n    async def start(origin):",
             "origin.format(origin, 5, b=8)"),
            ("instance", "    def format(self, a, b): pass\n    def start(origin):", "origin.format(origin, 5, b=8)"),
        ]:
            with self.subTest(kind=kind, call=call):
                self.path.write_bytes(("class Report:\n" + code + "\n        pass\n").encode())
                result = self.tools().edit_file("module.py", "        pass", "        " + call)
                self.assertEqual(result["edit_failure"]["via"], kind)
        self.approve.assert_not_called()

    def test_valid_dynamic_unresolved_or_existing_calls_are_left_to_user_review(self):
        self.approve.return_value = False
        for parent, preamble, method, line in [
            ("Parent", "", "", "super().__init__(this, message)"),
            ("Foreign", "", "", "super().__init__(this, message, context)"),
            ("Parent, Other", "", "", "super().__init__(this, message, context)"),
            ("Parent", "super = factory\n", "", "super().__init__(this, message, context)"),
            ("Parent", "", "        super = factory\n", "super().__init__(this, message, context)"),
            ("Parent", "", "        this = plugin\n", "super().__init__(this, message, context)"),
            ("Parent", "", "", "Parent.__init__(this, message, context)"),
            ("Parent", "", "", "super().__init__(this, message, *args, **kwargs)"),
            ("Parent", "", "", "return lambda: super().__init__(this, message, context)"),
            ("Parent", "", "", "super().__init__(this, message, unknown=1)"),
            ("Parent", "Parent = factory()\n", "", "super().__init__(this, message, context)"),
            ("Parent", "Parent.__init__ = f\n", "", "super().__init__(this, message, context)"),
            ("Parent", "", "", "this.format(this, message, context)"),
        ]:
            with self.subTest(base=parent, pre=preamble, line=line):
                source = BASE.replace("class Child(Parent):", preamble + "class Child(" + parent + "):")
                self.path.write_bytes(source.encode())
                self.approve.reset_mock()
                row = self.tools().edit_file("module.py", "        super().__init__(message, context)", method + "        " + line)
                self.assertFalse(row.get("approved"), row)
                self.approve.assert_called_once()
        old = BASE.replace("__(message, context)", "__(this, message, context)")
        self.path.write_bytes(old.encode())
        self.approve.reset_mock()
        self.tools().edit_file("module.py", "class Parent", "\nclass Parent")
        self.approve.assert_called_once()

    def test_class_rebinding_and_dynamic_dispatch_are_inconclusive(self):
        self.approve.return_value = False
        for method in (
                "    def show(self, n): pass\n    show = proxy\n",
                "    def show(self, n): pass\n    def __getattribute__(self, name): return proxy\n",
                "    @staticmethod\n    def show(n): pass\n",
                "    @decorate\n    def show(self, n): pass\n",
                "    def show(self, *args): pass\n",
                "    def show(self, n): pass\n    def replace(self): self.show = other\n"):
            with self.subTest(method=method):
                self.path.write_bytes(("class Parent:\n" + method + "    def start(self): pass\n").encode())
                self.approve.reset_mock()
                row = self.tools().edit_file("module.py", "start(self): pass", "start(self): self.show(self, 5)")
                self.assertFalse(row["approved"])
                self.approve.assert_called_once()

    def test_valid_insertion_and_edit_can_introduce_new_bound_call_on_same_line(self):
        self.path.write_bytes(BASE.replace("__(message, context)", "__(this, message, context)").encode())
        row = self.tools().edit_file("module.py", "__(this, message, context)",
                                     "__(this, message, context)\n        super().__init__(this, message, context)")
        self.assertEqual(row["edit_failure"]["line"], 8)
        self.approve.assert_not_called()

    def test_read_disabled_and_guard_disabled_behaviors(self):
        result = self.tools(disabled_tools=("read_file",)).edit_file("module.py", "__(message, context)", "__(this, message, context)")
        self.assertEqual(result["edit_failure"], {"reason": "python_binding"})
        self.assertNotIn("receiver", result["error"])
        self.approve.assert_not_called()
        result = self.tools(python_binding_guard=False).edit_file("module.py", "__(message, context)", "__(this, message, context)")
        self.assertTrue(result["changed"])
        self.approve.assert_called_once()

    def test_cancel_scanning_receivers_prevents_any_action(self):
        with patch("sprig_agent.python_receivers.mistakes", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.tools().edit_file("module.py", "__(message, context)", "__(this, message, context)")
        self.approve.assert_not_called()
        self.assertEqual(self.path.read_bytes(), BASE.encode())

    def test_revise_callback_preserves_healthy_sibling_on_all_protocols(self):
        for protocol, stream in product(("chat_completions", "responses", "messages"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                (self.root / "ok.py").write_bytes(b"x = 1\n")
                self.path.write_bytes(BASE.encode())
                self.approve.reset_mock()
                files, captured = [], []

                def propose(payload):
                    ids = {row["path"]: row["read_id"] for row in values(payload) if "content" in row and "read_id" in row}
                    files.extend([entry("ok.py", ids["ok.py"], 1, 1, ["x = 2"]),
                                  entry("module.py", ids["module.py"], 7, 7, ["        super().__init__(this, message, context)"])])
                    return answer(protocol, stream, calls=[("wrong", "patch_files", {"files": files})])

                def repair(payload):
                    self.approve.assert_not_called()
                    self.assertEqual((self.root / "ok.py").read_bytes(), b"x = 1\n")
                    self.assertIn("extra_receiver", json.dumps(payload))
                    self.assertIsNotNone(retry_id(payload))
                    fixed = entry("module.py", files[1]["read_id"], 7, 7, ["        super().__init__(message, context=context)"])
                    return answer(protocol, stream, calls=[("fixed", "patch_files",
                                                           {"retry_batch": retry_id(payload), "files": [fixed]})])

                reads = [(f"r{i}", "read_file", {"path": name}) for i, name in enumerate(("ok.py", "module.py"))]
                replies = [answer(protocol, stream, calls=reads), propose, repair, answer(protocol, stream, text="ok")]
                with backend(protocol, replies, captured, stream=stream) as url:
                    config = replace(self.config, wire_api=protocol, stream=stream, proxy="direct", base_url=url, max_steps=4)
                    with closing(Tools(config, self.approve)) as tools:
                        history, done = Agent(config, Provider(config), tools, lambda _: None).run("Update module and flag")
                self.assertTrue(done)
                self.assertEqual(tool_result(history, "wrong")["changed_files"], 0)
                self.assertEqual(tool_result(history, "fixed")["changed_files"], 2)
                self.assertEqual(self.approve.call_count, 2)
                self.assertEqual((self.root / "ok.py").read_bytes(), b"x = 2\n")
