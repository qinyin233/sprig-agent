"""Bounded declaration and caller reads before a cross-file edit."""

from contextlib import closing
from dataclasses import replace
import hashlib
from itertools import product
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.map_selection import encoded_size
from sprig_agent.provider import Provider
from sprig_agent.tools import Tools
from sprig_agent.tui import ApprovalScreen
from tests import test_tui as ui
from tests.test_call_sites import SOURCES
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import offered, tool_result
from tests.test_native_protocols import backend


QUERY = {"query": "load", "include_calls": True, "include_source": True}
SOURCES_BEFORE = {"library.py": b"def load(*, name):\n    return name\n",
                  "client.py": b"from library import load\nvalue = load(\n    name='ok',\n)\n"}
PATCHES = {"library.py": "@@\n-def load(*, name):\n-    return name\n+def load(*, label):\n+    return label\n",
           "client.py": "@@\n-    name='ok',\n+    label='ok',\n"}


def seed(root):
    for path, data in SOURCES_BEFORE.items():
        (root / path).write_bytes(data)


def edits(result):
    versions = {row["path"]: row["read_id"] for row in result["files"]}
    return [{"path": path, "read_id": versions[path], "patch": diff} for path, diff in PATCHES.items()]


def replies(protocol, stream):
    def edit(payload):
        result = next(row for row in values(payload) if row.get("calls_are_syntactic") is True)
        return answer(protocol, stream, calls=[("edit", "patch_files", {"files": edits(result)})])

    return [answer(protocol, stream, calls=[("find", "project_map", QUERY)]), edit]


class CallWindowTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.config = Config(self.root, "fixture", max_output=6000)
        self.tools = Tools(replace(self.config, read_only=True), self.fail)
        self.addCleanup(self.tools.close)

    def lookup(self, **overrides):
        return self.tools.execute("project_map", {**QUERY, **overrides})

    def test_multiline_calls_use_full_physical_lines_in_all_languages_and_preserve_plain_map(self):
        for language, (path, source, _, start) in SOURCES.items():
            with self.subTest(language=language):
                prefix, suffix = source.split("target", 1)
                source = "\ufeff" + prefix + "load" + suffix.replace("()", "(\r\n  123\r)", 1)
                data = source.encode()
                (self.root / path).write_bytes(data)
                plain = self.lookup(path=path, include_source=False)["files"][0]
                self.assertNotIn("content", plain)
                self.assertNotIn("end_line", plain["symbols"][0])
                result = self.lookup(path=path)
                row, = result["files"]
                self.assertFalse(result["source_limited"])
                self.assertEqual(row["symbols"][0]["end_line"], start + 2)
                self.assertEqual(row["ranges"], [[start, start + 2]])
                self.assertIn(f"{start + 1}:   123\r{start + 2}: )", row["content"])
                self.assertEqual(row["sha256"], hashlib.sha256(data).hexdigest())
                self.assertEqual(self.tools.read_versions.resolve(row["read_id"], (path,)), row["sha256"])
                self.assertEqual(self.lookup(path=path, include_source=False)["files"][0], plain)

    def test_one_version_combines_decorators_recursive_nested_and_disjoint_calls(self):
        path = self.root / "library.py"
        path.write_bytes(b"@decorator\ndef load(n):\n return load(n - 1)\n# omit\nload(\n load(0)\n)\n# omit\nload(1); load(2)")
        result = self.lookup()
        row, = result["files"]
        self.assertTrue(row["symbol_complete"])
        self.assertFalse(result["source_limited"])
        self.assertEqual(row["ranges"], [[1, 3], [5, 7], [9, 9]])
        self.assertNotIn("omit", row["content"])
        self.assertEqual(row["content"].count("6: "), 1)
        self.assertEqual(len(self.tools.read_versions.snapshot()), 1)
        self.assertEqual(self.lookup(include_calls=False)["files"][0]["ranges"], [[1, 3]])

    def test_ambiguity_and_fuzzy_matches_never_select_a_declaration_or_authorize_a_write(self):
        (self.root / "load.py").write_bytes(b"class A:\n def load(self): pass\nclass B:\n def load(self): pass\nA().load()\n")
        (self.root / "loader.py").write_bytes(b"def loader(): print('unrelated')\n")
        result = self.lookup()
        self.assertTrue(result["source_limited"])
        self.assertEqual(len(result["files"]), 2)
        self.assertFalse(any("read_id" in row or "content" in row for row in result["files"]))
        self.assertEqual(self.tools.read_versions.snapshot(), ())

    def test_huge_first_call_and_long_multiline_call_leave_room_for_a_short_later_call(self):
        data = ("load('" + "测" * 3000 + "')\nload(\n" + "  1,\n" * 32 + ")\nload('small')\n").encode()
        path = self.root / "client.py"
        path.write_bytes(data)
        result = self.lookup()
        self.assertTrue(result["source_limited"])
        row, = result["files"]
        self.assertEqual(row["content"], "36: load('small')\n")
        self.assertEqual(row["ranges"], [[36, 36]])
        self.assertEqual(row["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(len(self.tools.read_versions.snapshot()), 1)
        self.assertNotIn("small", repr(self.tools.index.entries))

    def test_overflow_respects_exact_wire_and_output_limits_and_never_issues_hidden_ids(self):
        for i in range(10):
            (self.root / f"client{i}.py").write_bytes(("load('中文')\n# gap\n" * 11).encode())
        for cap, wire in ((256, 256), (1000, 700), (6000, 1600), (32768, 16000)):
            with self.subTest(cap=cap, wire=wire), self.tools.limit_page("project_map", wire):
                self.tools.config = replace(self.config, max_output=cap)
                self.tools.read_versions.clear()
                result = self.lookup()
                self.assertTrue(result["source_limited"] and result["truncated"])
                self.assertLessEqual(encoded_size(result), cap)
                self.assertLessEqual(self.tools._result_wire_size(result), wire)
                visible = {row["read_id"] for row in result["files"] if "read_id" in row}
                self.assertEqual(visible, set(dict(self.tools.read_versions.snapshot())))
                if cap == 32768:
                    self.assertEqual(len(visible), 4)
                    self.assertEqual(result["files"][0]["ranges"], [[n, n] for n in range(1, 16, 2)])

    def test_recheck_file_version_privacy_and_cancellation_before_returning_content(self):
        path = self.root / "client.py"
        original = self.tools._read_validated

        def change(path, **kwargs):
            (self.root / path).write_bytes(b"load('replacement')\n")
            return original(path, **kwargs)

        def exclude(*args, **kwargs):
            result = render(*args, **kwargs)
            (self.root / ".sprigignore").write_bytes(b"client.py\n")
            return result

        path.write_bytes(b"load('first')\n")
        with patch.object(self.tools, "_read_validated", side_effect=change):
            result = self.lookup()
        self.assertTrue(result["source_limited"])
        self.assertNotIn("content", result["files"][0])
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        render = self.tools._render_ranges
        with patch.object(self.tools, "_render_ranges", side_effect=exclude):
            self.assertEqual(self.lookup()["files"], [])
        self.assertEqual(self.tools.read_versions.snapshot(), ())

        event = threading.Event()
        self.tools.cancel_event = event
        (self.root / "another.py").write_bytes(b"load('example')\n")

        def cancel(*args, **kwargs):
            event.set()
            return render(*args, **kwargs)

        with patch.object(self.tools, "_render_ranges", side_effect=cancel):
            with self.assertRaises(KeyboardInterrupt):
                self.lookup()
        self.assertEqual(self.tools.read_versions.snapshot(), ())

    def test_unrelated_secret_on_another_line_blocks_the_entire_caller(self):
        credential = "fixture-credential-for-private-caller"
        self.tools.config = replace(self.config, api_key=credential)
        (self.root / "client.py").write_bytes(b"load('private')\n# " + credential.encode())
        self.assertEqual(self.lookup()["files"], [])
        self.assertFalse(self.tools.index.entries)
        self.assertEqual(self.tools.read_versions.snapshot(), ())

    def test_external_change_after_map_rejects_both_edits_before_first_approval(self):
        seed(self.root)
        with closing(Tools(self.config, self.fail)) as tools:
            files = edits(tools.execute("project_map", QUERY))
            (self.root / "client.py").write_bytes(SOURCES_BEFORE["client.py"] + b"# change elsewhere\n")
            result = tools.execute("patch_files", {"files": files})
        self.assertEqual((result["changed_files"], result["stopped_file"]), (0, 2))
        self.assertEqual((self.root / "library.py").read_bytes(), SOURCES_BEFORE["library.py"])

    def test_one_lookup_one_patch_and_fixed_acceptance_across_protocols(self):
        check = (sys.executable, "-I", "-B", "-c",
                 "import sys; sys.path.insert(0,'.'); import client; assert client.value == 'ok'")
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            seed(self.root)
            captured, approvals = [], []
            with self.subTest(protocol=protocol, stream=stream), backend(
                    protocol, replies(protocol, stream), captured, stream=stream) as url:
                config = replace(self.config, wire_api=protocol, base_url=url, proxy="direct", checks=(check,),
                                 max_steps=2, max_context_bytes=16384, stream=stream)
                with closing(Tools(config, lambda prompt: approvals.append(prompt.split()[0]) or True)) as tools:
                    agent = Agent(config, Provider(config), tools, lambda _: None)
                    history, done = agent.run("Rename load keyword name to label everywhere.")
                self.assertTrue(done)
                self.assertEqual(len(captured), 2)
                self.assertTrue(all(request["bytes"] <= 16384 for request in captured))
                self.assertNotIn("patch_files", offered(captured[0]["body"]))
                self.assertIn("patch_files", offered(captured[1]["body"]))
                result = tool_result(history, "find")
                self.assertEqual(result["files"][1]["content"], "2: value = load(\n3:     name='ok',\n4: )\n")
                self.assertEqual(tool_result(history, "edit")["changed_files"], 2)
                self.assertEqual(approvals, ["WRITE", "WRITE", "RUN"])
                self.assertEqual(history[-2]["sprig_check"], "acceptance")
                check_id = history[-2]["tool_calls"][0]["id"]
                self.assertEqual(tool_result(history, check_id)["returncode"], 0)
                for path, data in SOURCES_BEFORE.items():
                    self.assertEqual((self.root / path).read_bytes(), data.replace(b"name", b"label"))


class CallWindowTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    click = ui.TuiTests.click
    send_text = ui.TuiTests.send_text

    async def test_enter_then_decline_caller_write_in_the_terminal(self):
        seed(self.root)
        protocol, captured = "messages", []
        script = [*replies(protocol, True), answer(protocol, True, text="Caller unchanged")]
        with backend(protocol, script, captured, stream=True) as url:
            self.config = replace(self.config, base_url=url, proxy="direct", wire_api=protocol, stream=True)
            app = self.app(Provider(self.config))
            async with app.run_test(size=(80, 24)) as pilot:
                await self.send_text(pilot, "Rename the load keyword")
                for name in SOURCES_BEFORE:
                    await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen) and name in app.screen.description)
                    if name == "library.py":
                        await self.click(pilot, "#approve")
                    else:
                        await pilot.press("escape")
                await self.until(pilot, lambda: not app.busy)
                result = tool_result(app.messages, "edit")
                self.assertEqual((result["changed_files"], result["stopped_file"]), (1, 2))
                self.assertFalse(result["approved"])
        self.assertEqual((self.root / "client.py").read_bytes(), SOURCES_BEFORE["client.py"])
