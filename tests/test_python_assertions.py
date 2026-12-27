"""Review newly vacuous assertions without running candidate code."""

import ast
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import warnings

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.python_api import EditReview, summary
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests import test_tui as ui
from tests.test_tui import ScriptedProvider, call, response


def compare(before, after):
    review = EditReview(lambda: None, creating=before is None)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        if before is not None:
            review.observe(ast.parse(before))
        review.observe(ast.parse(after))
    return review.report


class AssertionTests(unittest.TestCase):
    def test_inserted_checks_which_cannot_fail_normally(self):
        for condition in ("True", "1", "'nonempty'", "(value, 'explanation')", "value or True",
                          "get_result() if False else True", "True if value else not False",
                          "[value]", "{'result': value}", "not (False and value)"):
            with self.subTest(condition=condition):
                report = compare("value = 1\n", "value = 1\nassert " + condition + "\n")
                self.assertEqual(report["changes"][0], {"kind": "assertion", "line": 2, "change": "always_truthy"})
                self.assertIn("assertion cannot fail", summary(report))
                self.assertNotIn("explanation", repr(report))

    def test_effective_conditions_false_checks_and_existing_assertions_are_left_alone(self):
        for condition in ("False", "False, 'unreachable'", "cond", "cond and True", "cond or False",
                          "cond if True else True", "cond if ready else True", "not cond", "(*args,)",
                          "{}", "{**opts}", "[]", "None", "expected == actual", "obj.check()"):
            with self.subTest(condition=condition):
                self.assertNotIn("always_truthy", repr(compare("pass\n", "assert " + condition + "\n")))
        self.assertIsNone(compare("assert True\n", "\n\nassert True  # shifted\n"))
        self.assertIsNone(compare("assert True\n", "assert ( True )\n"))
        self.assertIsNone(compare("assert True\n", "pass\n"))

    def test_old_failure_replaced_with_placeholder_only_flags_emptied_tests(self):
        prefix = "class Example:\n    def test_read(self):\n"
        before = prefix + "        assert self.load()\n"
        for body in ("pass", "return", "...", "'docstring'\n        return None"):
            with self.subTest(body=body):
                result = compare(before, prefix + "        " + body + "\n")
                self.assertEqual(result["changes"][0], {"kind": "test", "change": "empty_test",
                                                        "before_line": 2, "line": 2})
                self.assertNotIn("test_read", repr(result))
        for body in ("self.assertTrue(self.load())", "check_result()", "raise AssertionError", "return self.load()"):
            result = compare(before, prefix + "        " + body + "\n")
            self.assertNotIn("empty_test", repr(result))
        self.assertIsNone(compare("def f():\n    assert 1 == 1\n", "def f():\n    pass\n"))

    def test_new_file_and_review_capacity(self):
        source = "assert True\nassert 42\nassert 'confidential'\nassert (1, 2)\n"
        report = compare(None, source)
        self.assertEqual([row["line"] for row in report["changes"]], [1, 2, 3])
        self.assertEqual(report["omitted"], 1)
        self.assertNotIn("confidential", json.dumps(report))
        with patch("sprig_agent.python_assertions.MAX_ASSERTIONS", 1):
            self.assertIsNone(compare("pass\n", source))

    def test_preflight_warning_does_not_authorize_edit_or_replace_original_diff(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            path = root / "test_changes.py"
            before = "def test_value():\n    assert 2 + 2 == 4\n"
            after = before + "    assert side_effect() if False else True\n"
            for mode in ("approve", "deny", "changed", "disabled", "post", "readonly"):
                with self.subTest(mode=mode):
                    path.write_bytes(before.encode())
                    prompts, emitted = [], []
                    cfg = Config(root, "local", max_steps=2, syntax_guard=mode != "post", read_only=mode == "readonly",
                                 disabled_tools=("read_file",) if mode == "disabled" else ())
                    proposal = call("update", "edit_file", {"path": path.name, "old": before, "new": after})
                    provider = ScriptedProvider([proposal, response()])

                    def approve(prompt):
                        prompts.append(prompt)
                        if mode == "changed":
                            path.write_bytes(b"# other edit\n")
                        return mode != "deny"

                    with closing(Tools(cfg, approve)) as tools:
                        history, _ = Agent(cfg, provider, tools, emitted.append).run("Update test")
                    self.assertEqual(validate_history(history), history)
                    self.assertNotIn("always_truthy", repr(history))
                    self.assertEqual(len(prompts), int(mode != "readonly"))
                    if prompts:
                        self.assertIn("+    assert side_effect()", prompts[0])
                        self.assertEqual("assertion cannot fail" in prompts[0], mode not in ("post", "disabled"))
                        self.assertNotIn("side_effect", prompts[0].split("--- ")[0])
                    shown = mode in ("approve", "post")
                    self.assertEqual("always_truthy" in repr(provider.calls), shown)
                    self.assertEqual(any("assertion cannot fail" in line for line in emitted), shown)
                    expected = {"changed": "# other edit\n", "deny": before, "readonly": before}.get(mode, after)
                    self.assertEqual(path.read_text(encoding="utf-8"), expected)

    def test_comparison_is_bounded_and_cancellation_propagates(self):
        def cancel():
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            EditReview(cancel, creating=True).observe(ast.parse("assert True\n" * 300))
        source = "assert " + "not " * 16 + "True\n"
        self.assertIsNone(compare(None, source))
        with patch("sprig_agent.python_assertions.MAX_NODES", 2):
            self.assertIsNone(compare("pass\n", "assert True\n"))
        self.assertIsNone(compare("def test_x(): assert False\n",
                                  "def test_x(): pass\ndef test_x(): pass\n"))


class ApprovalTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    send_text = ui.TuiTests.send_text

    async def test_warning_is_in_the_enter_submission_dialog_and_escape_keeps_the_file_intact(self):
        self.config = replace(self.config, syntax_guard=True)
        path = self.root / "test_checks.py"
        before = "def test_result():\n    assert 2 + 2 == 4\n"
        path.write_bytes(before.encode())
        provider = ScriptedProvider([call("edit", "edit_file", {
            "path": path.name, "old": before, "new": "def test_result():\n    pass\n"}), response()])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            await self.send_text(pilot, "Simplify test")
            await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
            shown = app.screen.query_one("#approval-detail").text
            self.assertIn("test body now empty", shown)
            self.assertLess(shown.index("test body now empty"), shown.index("--- "))
            self.assertIn("-    assert 2 + 2 == 4", shown)
            self.assertIn("+    pass", shown)
            self.assertEqual(path.read_bytes(), before.encode())
            await pilot.press("escape")
            await self.until(pilot, lambda: not app.busy)
        self.assertEqual(path.read_bytes(), before.encode())
        self.assertNotIn("empty_test", repr(provider.calls))
