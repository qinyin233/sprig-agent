"""Only newly unresolved runtime names should reach the approved edit review."""

import ast
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.python_api import EditReview, summary
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend
from tests.test_tui import ScriptedProvider, call, response


def review(before, after, check=lambda: None):
    comparison = EditReview(check, creating=before is None)
    if before is not None:
        comparison.observe(ast.parse(before))
    comparison.observe(ast.parse(after))
    return comparison.report


def unresolved(report):
    return [item for item in (report or {}).get("changes", []) if item["change"] == "unresolved"]


ORIGINAL = ("def _normalize(secret_input):\n    return secret_input.strip()\n\n"
            "def render(item):\n    return _normalize(item)\n")
PARTIAL = ORIGINAL.replace("_normalize(secret_input)", "_display(label)")
REPAIRED = PARTIAL.replace("secret_input.strip", "label.strip").replace("_normalize(item)", "_display(item)")


class ReferenceTests(unittest.TestCase):
    def test_partial_private_rename_identifies_the_lost_parameter_and_call_without_names(self):
        result = review(ORIGINAL, PARTIAL)
        self.assertEqual(unresolved(result), [
            {"kind": "name", "line": 2, "column": 12, "change": "unresolved", "risks": ["possible_name_error"]},
            {"kind": "call", "line": 5, "column": 12, "change": "unresolved", "risks": ["possible_name_error"]},
        ])
        for name in ("_normalize", "secret_input", "_display", "label", "strip", "item"):
            self.assertNotIn(name, json.dumps(result) + summary(result))
        self.assertIsNone(review(PARTIAL, REPAIRED))
        self.assertIsNone(review(ORIGINAL, REPAIRED))

    def test_new_unbound_helpers_only_once_and_other_scope_bindings_do_not_hide_them(self):
        before = "def one(): return _missing()\ndef two(): return 0\n"
        after = ("def one():\n    _new = 3\n    return _missing()\n"
                 "def two(): return _new() + _new()\n")
        problem, = unresolved(review(before, after))
        self.assertEqual((problem["kind"], problem["line"]), ("call", 4))
        self.assertEqual(unresolved(review(before, "\n" + before)), [])

    def test_closures_defaults_comprehensions_annotations_builtins_and_patterns(self):
        after = """
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    dependency()
class C:
    def method(self, x: OptionalThing) -> More:
        def inner(): return x
        return __class__, inner(), len(__file__)
def f(sequence):
    match sequence:
        case [x, *rest]: return [(lambda y: y)(i) for i in rest if x]
    try:
        import collections.abc
    except ImportError as error:
        print(error)
    return later(sequence), globals().get("other")
def later(value):
    return value
"""
        self.assertFalse(unresolved(review(None, after)))
        for expression in ("def f(x=gone): pass", "def f(): return [gone for gone in gone]",
                           "class C:\n    gone = 1\n    def method(self): return gone"):
            with self.subTest(expression=expression):
                self.assertEqual(len(unresolved(review("", expression))), 1)

    def test_no_guess_for_star_import_unsuccessful_parse_or_unbounded_work(self):
        self.assertFalse(unresolved(review("", "from x import *\nhelper()")))
        self.assertFalse(unresolved(review("from x import *", "helper()")))
        with patch("sprig_agent.python_imports.MAX_NODES", 4):
            result = review("def f(a): return a", "def f(b): return a")
        self.assertFalse(unresolved(result))
        self.assertIn("named_parameter_lost", result["changes"][0]["risks"])

    def test_local_walrus_and_global_directives_cannot_hide_another_scopes_regression(self):
        after = ("def collect(rows):\n    values = [(found := item) for item in rows]\n    return found\n"
                 "def assign():\n    global found\n    found = 12\n"
                 "def render():\n    return found\n")
        result = review("from settings import found\n" + after, after)
        self.assertEqual(result["changes"], [{"kind": "import", "change": "removed", "before_line": 1,
                                              "line": 8, "risks": ["still_referenced"]}])

    def test_unicode_column_is_one_based_utf8_and_no_source_is_evaluated(self):
        text = "value = '你' + missing_target()\n"
        with patch("builtins.eval", side_effect=AssertionError("source was evaluated")):
            issue, = unresolved(review("", text))
        self.assertEqual(issue["column"], len("value = '你' + ".encode()) + 1)
        self.assertNotIn("missing_target", repr(issue))

    def test_binding_analysis_respects_cancellation_and_report_caps(self):
        before = "def f(): return 1\n"
        after = "def f(): return " + "+".join(f"helper_{i}()" for i in range(40))
        report = review(before, after)
        self.assertEqual((len(report["changes"]), report["omitted"]), (3, 37))
        check = Mock(side_effect=[None] * 8 + [KeyboardInterrupt])
        with self.assertRaises(KeyboardInterrupt):
            review(before, after, check)

    def test_removed_import_keeps_existing_repair_metadata_without_a_duplicate(self):
        after = "def f(): return service.get()\n"
        result = review("import service\n" + after, after)
        self.assertEqual(result["changes"], [{"kind": "import", "change": "removed", "before_line": 1,
                                              "line": 1, "risks": ["still_referenced"]}])


class AgentReferenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.file = self.root / "module.py"
        self.file.write_bytes(ORIGINAL.encode())
        self.config = Config(self.root, "offline", max_steps=2, max_context_bytes=16384)
        self.edit = {"path": "module.py", "old": ORIGINAL, "new": PARTIAL}

    def test_review_is_an_ephemeral_observation_after_a_successful_write_only(self):
        for accept, disabled, visible in ((True, (), True), (False, (), False), (True, ("read_file",), False)):
            with self.subTest(accept=accept, disabled=disabled):
                self.file.write_bytes(ORIGINAL.encode())
                config = replace(self.config, disabled_tools=disabled)
                provider = ScriptedProvider([call("e", "edit_file", self.edit), response()])
                emitted = []
                with closing(Tools(config, lambda _: accept)) as tools:
                    history, done = Agent(config, provider, tools, emitted.append).run("Refactor")
                self.assertTrue(done)
                self.assertNotIn("python_api_review", repr(history))
                self.assertEqual("possible_name_error" in repr(provider.calls[1]), visible)
                self.assertEqual("unresolved" in repr(emitted), visible)
                self.assertEqual(self.file.read_bytes(), (PARTIAL if accept else ORIGINAL).encode())

    def test_http_repair_uses_current_observations_across_three_protocols(self):
        for protocol in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(protocol=protocol, stream=stream):
                    self.file.write_bytes(ORIGINAL.encode())
                    approvals, captured = [], []

                    def repair(payload):
                        note, = [item["python_api_review"] for item in values(payload) if "python_api_review" in item]
                        self.assertEqual([row["line"] for row in unresolved(note)], [2, 5])
                        return answer(protocol, stream, calls=[("r", "edit_file", {
                            "path": "module.py", "old": PARTIAL, "new": REPAIRED})])

                    replies = [answer(protocol, stream, calls=[("e", "edit_file", self.edit)]),
                               repair, answer(protocol, stream, text="Done")]
                    with backend(protocol, replies, captured, stream=stream) as url:
                        cfg = replace(self.config, base_url=url, proxy="direct", wire_api=protocol, stream=stream, max_steps=3)
                        with closing(Tools(cfg, lambda request: approvals.append(request) or True)) as tools:
                            history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Change the helper")
                    self.assertTrue(done)
                    self.assertEqual((len(approvals), len(captured)), (2, 3))
                    self.assertTrue(all(message["bytes"] <= cfg.max_context_bytes for message in captured))
                    self.assertNotIn("python_api_review", repr(history))
                    self.assertNotIn("possible_name_error", repr(captured[2]["body"]))
                    self.assertEqual(self.file.read_bytes(), REPAIRED.encode())
