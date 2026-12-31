"""Stop newly unresolved uses of removed Python declarations before approval."""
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
from sprig_agent.settings import load_settings
from sprig_agent.tools import Tools
from tests import test_settings as settings
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import tool_result
from tests.test_native_protocols import backend
from tests.test_patch_retry import retry_id


SOURCE = ("def label():\r\n    return 'ready'\r\n\r\n"
          "class PrivateBase(Exception):\r\n    def detail(self):\r\n        return 1\r\n"
          "\r\nclass PublicError(PrivateBase):\r\n    pass\r\n")


def entry(path, identity, start, end, lines):
    return {"path": path, "read_id": identity, "edits": [{"start_line": start, "end_line": end, "lines": lines}]}


class BindingGuardTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root / "main.py"
        self.path.write_bytes(SOURCE.encode())
        self.approve = Mock(return_value=True)
        self.config = Config(self.root, "offline", python_binding_guard=True, api_key="fixture-test")

    def tools(self, **options):
        return self.enterContext(closing(Tools(replace(self.config, **options), self.approve)))

    def test_orphaned_documented_class_would_replace_a_new_method_before_any_local_use(self):
        existing = ('class PrivateError(Exception):\n    """original private detail"""\n'
                    '    def __init__(self, reason):\n        self.reason = reason\n')
        added = ('class NewError(Exception):\n    """new detail"""\n'
                 '    def __init__(self, code):\n        self.code = code\n')
        for newline in ("\n", "\r\n"):
            self.approve.reset_mock()
            before = existing.replace("\n", newline)
            self.path.write_bytes(before.encode())
            tools = self.tools()
            identity = tools.read_file("main.py")["read_id"]
            failed = tools.edit_lines(**entry("main.py", identity, 1, 1, added.splitlines()))
            self.assertFalse(failed["changed"])
            self.assertEqual(failed["edit_failure"], {
                "reason": "python_binding", "binding": "class", "source": "read_id",
                "issue": "orphaned_class_body", "before_line": 1, "line": 6, "declaration_line": 3})
            self.assertIn("class header", failed["error"])
            for word in ("PrivateError", "NewError", "__init__", "private detail"):
                self.assertNotIn(word, json.dumps(failed))
            self.assertEqual(self.path.read_bytes(), before.encode())
            self.approve.assert_not_called()
            fixed = tools.edit_lines(**entry("main.py", identity, 1, 0, added.splitlines()))
            self.assertTrue(fixed["changed"])
            self.approve.assert_called_once()
            self.assertEqual(self.path.read_bytes(), (added.replace("\n", newline) + before).encode())

    def test_orphaned_class_never_reports_source_when_reads_are_disabled(self):
        source = ('class A:\n    def code(self): return 1\nclass B:\n'
                  '    "private class text"\n    def code(self): return 2\n')
        self.path.write_bytes(source.encode())
        failed = self.tools(disabled_tools=("read_file",)).edit_file("main.py", "class B:\n", "")
        self.assertEqual(failed["edit_failure"], {"reason": "python_binding"})
        self.assertNotIn("private", json.dumps(failed))
        self.assertNotIn("line", json.dumps(failed))
        self.approve.assert_not_called()

    def test_header_guard_allows_renames_merges_and_ambiguous_or_preexisting_patterns(self):
        first = "class Alpha:\n    def load(self): return 1\n"
        header = "class Beta:\n"
        old_body = '    "unique beta"\n    def load(self): return 2\n'
        before = first + header + old_body
        for original, proposed in (
            (before, first + "class Renamed:\n" + old_body),
            (before, first + old_body.replace("def load(", "def fetch(")),
            (before, first + old_body.replace("unique beta", "other text")),
            (before, first + old_body.replace('    "unique beta"\n', "")),
            (before, first),
            (before, first + old_body + "Beta = Alpha\n"),
            (before + "class Copy:\n" + old_body, first + old_body),
            (before, first + old_body + "class Copy:\n" + old_body),
            (before, first + old_body.replace("def load", "@classmethod\n    def load")),
            (first + old_body + header + old_body, first + old_body),
            (before, "from other import *\n" + first + old_body),
        ):
            with self.subTest(proposed=proposed):
                self.approve.reset_mock()
                self.approve.return_value = False
                self.path.write_bytes(original.encode())
                result = self.tools().edit_file("main.py", original, proposed)
                self.assertNotIn("edit_failure", result)
                self.assertFalse(result["approved"])
                self.approve.assert_called_once()
                self.assertEqual(self.path.read_bytes(), original.encode())

    def test_orphaned_class_is_repaired_before_approval_across_protocols(self):
        original = 'class Existing:\n    "existing-doc"\n    def status(self): return 0\n'
        added = ['class New:', '    "new-doc"', '    def status(self): return 1']
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.path.write_bytes(original.encode())
                self.approve.reset_mock()
                captured, ids = [], []

                def replace_header(payload):
                    ids.append(next(row["read_id"] for row in values(payload) if "content" in row and "read_id" in row))
                    edit = entry("main.py", ids[0], 1, 1, added)
                    return answer(protocol, stream, calls=[("replace", "edit_lines", edit)])

                def insert_instead(payload):
                    self.approve.assert_not_called()
                    self.assertEqual(self.path.read_bytes(), original.encode())
                    self.assertTrue(any(row.get("issue") == "orphaned_class_body" for row in values(payload)))
                    edit = entry("main.py", ids[0], 1, 0, added)
                    return answer(protocol, stream, calls=[("insert", "edit_lines", edit)])

                replies = [answer(protocol, stream, calls=[("read", "read_file", {"path": "main.py"})]),
                           replace_header, insert_instead, answer(protocol, stream, "Done")]
                with backend(protocol, replies, captured, stream=stream) as url:
                    cfg = replace(self.config, wire_api=protocol, stream=stream, base_url=url, proxy="direct", max_steps=4)
                    with closing(Tools(cfg, self.approve)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Add New")
                self.assertTrue(done)
                self.assertFalse(tool_result(history, "replace")["changed"])
                self.assertTrue(tool_result(history, "insert")["changed"])
                self.approve.assert_called_once()
                self.assertEqual(self.path.read_bytes(), ("\n".join(added) + "\n" + original).encode())

    def test_class_header_loss_is_parseable_but_breaks_existing_subclass(self):
        tools = self.tools()
        identity = tools.read_file("main.py")["read_id"]
        row = tools.edit_lines(**entry("main.py", identity, 3, 4, []))
        self.assertFalse(row["changed"])
        self.assertEqual(row["edit_failure"], {"reason": "python_binding", "binding": "class", "source": "read_id",
                                               "before_line": 4, "line": 6})
        self.assertNotIn("PrivateBase", json.dumps(row))
        self.assertNotIn("PublicError", json.dumps(row))
        self.assertEqual(self.path.read_bytes(), SOURCE.encode())
        self.assertFalse(tools.history.state["records"])
        self.assertIsNone(tools.history.state["pending"])
        self.approve.assert_not_called()
        changed = tools.edit_lines(**entry("main.py", identity, 4, 3, ["# Keep the base class"]))
        self.assertTrue(changed["changed"])
        self.approve.assert_called_once()

    def test_runtime_use_of_a_removed_import_function_or_assignment(self):
        for kind, prefix in [
            ("import", "from .support import service as send\n"),
            ("import", "import service as send\n"),
            ("function", "def send():\n    pass\n"),
            ("function", "async def send():\n    pass\n"),
            ("value", "send = lambda: 1\n"),
        ]:
            with self.subTest(kind=kind, prefix=prefix):
                source = prefix + "\ndef run():\n    return send()\n"
                self.path.write_bytes(source.encode())
                tools = self.tools(syntax_guard=True)
                row = tools.edit_file("main.py", prefix, "")
                self.assertEqual(row["edit_failure"]["binding"], kind)
                self.assertEqual(row["edit_failure"]["line"], 3)
                self.assertEqual(self.path.read_bytes(), source.encode())
                self.assertNotIn("send", json.dumps(row))
        self.approve.assert_not_called()

    def test_valid_refactors_and_inconclusive_uses_still_require_approval(self):
        cases = [
            ("from package import send\n", "def call(): return send()\n", "def call(): return new()\n"),
            ("from package import send\n", "def call(): return send()\n", "def call():\n    from package import send\n    return send()\n"),
            ("from package import send\n", "def call(): return send()\n", "def call(send): return send()\n"),
            ("from package import send\n", "def call(): return send()\n", "from package import *\ndef call(): return send()\n"),
            ("from package import send\n", "def call(x: send): pass\n", "def call(x: send): pass\n"),
            ("from package import send\n", "if TYPE_CHECKING:\n    x = send()\n", "if TYPE_CHECKING:\n    x = send()\n"),
            ("class Gone: pass\n", "class Child(Gone): pass\n", "class New: pass\nclass Child(New): pass\n"),
            ("def send(): return 1\n", "x = 1\n", "x = 1\n"),
            ("send = lambda: 1\n", "y = send()\n", "send = lambda: 2\ny = send()\n"),
            ("from .errors import Missing as Missing\n", "OTHER = 1\n", "OTHER = 1\n"),
            ("class Unused: pass\n", "x = already_missing()\n", "x = already_missing()\n"),
            ("from package import send\n", "def call(): return send()\n", "def call(): return service()\n"),
        ]
        for prefix, rest, after in cases:
            with self.subTest(after=after):
                self.approve.reset_mock()
                self.approve.return_value = False
                before = prefix + rest
                self.path.write_bytes(before.encode())
                row = self.tools().edit_file("main.py", before, after)
                self.assertFalse(row["approved"])
                self.assertNotIn("edit_failure", row)
                self.assertEqual(self.path.read_bytes(), before.encode())
                self.approve.assert_called_once()

    def test_neither_disabled_read_nor_tiny_output_discloses_source(self):
        tools = self.tools(disabled_tools=("read_file",))
        result = tools.edit_file("main.py", "class PrivateBase(Exception):\r\n", "")
        self.assertEqual(result["edit_failure"], {"reason": "python_binding"})
        self.assertNotIn("class", result["error"])
        self.assertNotIn("line", result["error"])
        small = self.tools(max_output=256)
        identity = small.read_file("main.py", limit=1)["read_id"]
        result = small.execute("patch_files", {"files": [entry("main.py", identity, 4, 4, [])]})
        self.assertEqual(result["stopped_file"], 1)
        self.assertIn("old L4", result["detail"])
        self.assertLessEqual(len(json.dumps(result).encode()), 256)
        self.approve.assert_not_called()

    def test_old_binding_policy_and_parse_only_policy_still_allow_intentional_changes(self):
        for syntax in (True, False):
            self.approve.reset_mock()
            self.approve.return_value = False
            row = self.tools(syntax_guard=syntax, python_binding_guard=False).edit_file(
                "main.py", "class PrivateBase(Exception):\r\n", "")
            self.assertFalse(row["approved"])
            self.approve.assert_called_once()

    def test_preflight_checks_combined_target_and_still_needs_explicit_approval(self):
        tools = self.tools()
        identity = tools.read_file("main.py")["read_id"]
        calls = [("edit_lines", entry("main.py", identity, 4, 4, []), None),
                 ("edit_lines", entry("main.py", identity, 8, 8, ["class PublicError(Exception):"]), None)]
        with tools.edit_batch(calls, model_action=False) as blocked:
            self.assertIsNone(blocked)
            rows = [tools.execute(name, args) for name, args, _ in calls]
        self.assertTrue(rows[-1]["changed"])
        self.approve.assert_called_once()

    def test_cancellation_during_reference_analysis_blocks_all_writes(self):
        with patch("sprig_agent.python_imports.References.collect", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.tools().edit_file("main.py", "class PrivateBase(Exception):\r\n", "")
        self.approve.assert_not_called()
        self.assertEqual(self.path.read_bytes(), SOURCE.encode())

    def test_protocols_preflight_then_revise_one_target_without_replaying_approval(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.path.write_bytes(SOURCE.encode())
                (self.root / "other.py").write_bytes(b"flag = 0\n")
                self.approve.reset_mock()
                captured, events, files = [], [], []
                reads = [(f"r{i}", "read_file", {"path": name}) for i, name in enumerate(("other.py", "main.py"))]

                def propose(payload):
                    ids = {row["path"]: row["read_id"] for row in values(payload)
                           if "content" in row and "read_id" in row}
                    files.extend([entry("other.py", ids["other.py"], 1, 1, ["flag = 1"]),
                                  entry("main.py", ids["main.py"], 4, 4, [])])
                    return answer(protocol, stream, calls=[("bad", "patch_files", {"files": files})])

                def repair(payload):
                    self.approve.assert_not_called()
                    self.assertIsNotNone(retry_id(payload))
                    self.assertTrue(any(row.get("reason") == "python_binding" for row in values(payload)))
                    fix = entry("main.py", files[1]["read_id"], 4, 3, ["# preserve"])
                    return answer(protocol, stream, calls=[
                        ("fix", "patch_files", {"retry_batch": retry_id(payload), "files": [fix]})])

                replies = [answer(protocol, stream, calls=reads), propose, repair, answer(protocol, stream, text="done")]
                with backend(protocol, replies, captured, stream=stream) as url:
                    cfg = replace(self.config, wire_api=protocol, stream=stream, proxy="direct", base_url=url,
                                  max_context_bytes=32768, max_steps=4)
                    with closing(Tools(cfg, self.approve)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, events.append).run("Add a note and toggle")
                self.assertTrue(done)
                self.assertEqual(tool_result(history, "bad")["changed_files"], 0)
                self.assertEqual(tool_result(history, "fix")["changed_files"], 2)
                self.assertTrue(any("Python binding guard" in e for e in events))
                self.assertEqual(self.approve.call_count, 2)
                self.assertEqual(self.path.read_bytes(), SOURCE.replace("class Private", "# preserve\r\nclass Private").encode())


class BindingGuardSettings(unittest.TestCase):
    setUp = settings.SettingsTests.setUp
    write = settings.SettingsTests.write
    resolve = settings.SettingsTests.resolve
    invoke = settings.SettingsTests.invoke

    def test_trusted_setting_profile_and_preset_have_consistent_binding(self):
        self.write('[agent]\npython_binding_guard = true\n[profiles.allow.agent]\npython_binding_guard = false\n')
        settings = load_settings(self.path)
        cfg, _ = self.resolve(settings, model="x")
        self.assertTrue(cfg.python_binding_guard)
        self.assertTrue(cfg.binding()["python_binding_guard"])
        loose, _ = self.resolve(settings, model="x", profile="allow")
        self.assertFalse(loose.python_binding_guard)
        self.assertNotIn("python_binding_guard", loose.binding())
        with self.assertRaisesRegex(ValueError, "python_binding_guard"):
            replace(cfg, python_binding_guard=1)
        project = self.write('[agent]\npython_binding_guard = false\n', self.parent / "project.toml")
        with self.assertRaisesRegex(ValueError, "python_binding_guard"):
            self.resolve(settings.with_project(project), model="x")

    def test_cli_can_select_the_guard_independently_or_override_the_preset(self):
        self.write('provider="local"\n[providers.local]\nmodel="fake"\nbase_url="http://127.0.0.1:8331/v1"\n')
        for flags, enabled in (([], False), (["--preset", "coding"], True), (["--python-binding-guard"], True),
                               (["--preset", "coding", "--no-python-binding-guard"], False)):
            code, stdout, _ = self.invoke(["--config", str(self.path), "--show-config", *flags])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(stdout)["agent"]["python_binding_guard"], enabled)
