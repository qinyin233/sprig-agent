"""Offline discovery and explicit selection of fixed project checks."""

from contextlib import redirect_stdout, redirect_stderr
import asyncio
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent.check_setup import CHECK_PRESETS
from sprig_agent.cli import main
from sprig_agent.config import Config


class CheckSetupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def put(self, relative, content):
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def invoke(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"SPRIG_PROVIDER": ""}), redirect_stdout(output), redirect_stderr(errors):
            code = main(["--no-config", "--workdir", str(self.root), *args])
        return code, output.getvalue(), errors.getvalue()

    def test_offline_discovery_lists_fixed_recipes_without_exposing_manifest_commands(self):
        self.put("pyproject.toml", "[tool.pytest.ini_options]\ntestpaths=['tests']\n")
        self.put("uv.lock", "version = 1\n")
        self.put("package.json", '{"packageManager":"pnpm@9", "scripts":{"test":"private-project-command"}}')
        self.put("Cargo.toml", '[package]\nname="fixture"\n')
        self.put("Cargo.lock", "version = 4\n")
        self.put("go.mod", "module example.invalid/fixture\n")
        with patch("sprig_agent.cli.Provider", side_effect=AssertionError("offline output contacted model")), \
                patch("sprig_agent.tools.Tools.run", side_effect=AssertionError("discovery ran a check")):
            code, out, errors = self.invoke("--suggest-checks")
        self.assertEqual(code, 0, errors)
        self.assertNotIn("private-project-command", out)
        rows = {value["id"]: value for value in json.loads(out)["suggested"]}
        self.assertEqual(set(rows), {"uv-pytest", "pnpm-test", "cargo-test-locked", "go-test"})
        self.assertEqual(rows["uv-pytest"]["argv"], ["uv", "run", "--locked", "python", "-m", "pytest", "-q"])
        self.assertEqual(rows["pnpm-test"]["argv"], (["cmd.exe", "/d", "/c"] if os.name == "nt" else []) + ["pnpm", "test"])
        code, readonly, errors = self.invoke("--read-only", "--suggest-checks")
        self.assertEqual(code, 0, errors)
        self.assertFalse(json.loads(readonly)["can_select"])
        self.assertEqual(len(json.loads(readonly)["suggested"]), 4)
        code, disabled, errors = self.invoke("--disable-tool", "read_file", "--suggest-checks")
        self.assertEqual(code, 0, errors)
        self.assertFalse(json.loads(disabled)["can_select"])
        self.assertEqual(json.loads(disabled)["suggested"], [])

    def test_policy_and_invalid_manifests_do_not_produce_recipes(self):
        self.put("pyproject.toml", "[tool.pytest.ini_options]\n")
        self.put("uv.lock", "version = 1\n")
        self.put("package.json", '{"scripts":{"test":["not","a","script"]}}')
        self.put(".sprigignore", "pyproject.toml\n")
        self.put("go.mod", "no module declaration here\n")
        code, out, errors = self.invoke("--suggest-checks")
        self.assertEqual(code, 0, errors)
        self.assertEqual(json.loads(out)["suggested"], [])
        code, _, errors = self.invoke("--use-check", "uv-pytest", "--verify")
        self.assertEqual(code, 1)
        self.assertIn("uv-pytest", errors)

    def test_explicit_selection_uses_existing_fixed_check_approval(self):
        self.put("pyproject.toml", "[project]\nname='fixture'\n")
        self.put("uv.lock", "version = 1\n")
        self.put("tests/test_fixture.py", "import unittest\n")
        with patch("sprig_agent.cli.Provider", side_effect=AssertionError("verification contacted model")), \
                patch("sprig_agent.cli.approve", return_value=False) as approval:
            code, out, errors = self.invoke("--use-check", "uv-unittest", "--verify")
        self.assertEqual(code, 2, errors)
        self.assertIn('"verification": "blocked"', out)
        approval.assert_called_once()
        self.assertIn("unittest.defaultTestLoader.discover", approval.call_args.args[0])

    def test_unittest_recipe_requires_a_test_that_runs(self):
        runner = CHECK_PRESETS["uv-unittest"][-1]
        tests = self.put("tests/test_fixture.py", "")
        cases = [("", 1), ("    @unittest.skip('fixture')\n    def test_value(self): pass\n", 1),
                 ("    def test_value(self): self.assertEqual(1, 1)\n", 0)]
        for methods, expected in cases:
            with self.subTest(expected=expected, skipped="skip" in methods):
                tests.write_text("import unittest\nclass Fixture(unittest.TestCase):\n    pass\n" + methods,
                                 encoding="utf-8")
                result = subprocess.run((sys.executable, "-I", "-B", "-c", runner), cwd=self.root,
                                        capture_output=True, timeout=10)
                self.assertEqual(result.returncode, expected, result.stderr.decode(errors="replace"))


class CheckSetupTuiTests(unittest.IsolatedAsyncioTestCase):
    async def test_enter_opens_check_suggestions_without_executing_or_sending(self):
        from sprig_agent.tui import SprigApp
        from tests import test_tui
        from textual.widgets import TextArea

        asyncio.get_running_loop().set_debug(False)
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = parent / "workspace"
            root.mkdir()
            (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
            (root / "uv.lock").write_text("version = 1\n", encoding="utf-8")
            provider = Mock()
            provider.complete.side_effect = AssertionError("local discovery requested a model")
            app = SprigApp(Config(root, "fixture"), provider=provider, session_dir=parent / "sessions")
            try:
                with patch.object(app.tools, "run", side_effect=AssertionError("local discovery executed a check")):
                    async with app.run_test(size=(80, 24)) as pilot:
                        editor = app.query_one("#task", TextArea)
                        editor.load_text("/checks")
                        editor.focus()
                        await pilot.press("enter")
                        await test_tui.TuiTests.until(self, pilot, lambda: not app.busy and "uv-pytest" in app.transcript)
                        self.assertIsNone(app.messages)
                        self.assertEqual(app.config.checks, ())
                        provider.complete.assert_not_called()
            finally:
                app.close()
