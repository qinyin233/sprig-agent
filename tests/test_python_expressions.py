"""Review newly introduced Python expressions without running or echoing them."""

import ast
from contextlib import closing
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.python_api import EditReview, approval_warning, summary
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_command_reads import probe
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import offered
from tests.test_native_protocols import backend


def review(before, after):
    change = EditReview(lambda: None, creating=before is None)
    if before is not None:
        change.observe(ast.parse(before))
    change.observe(ast.parse(after))
    return change.report


class ExpressionReviewTests(unittest.TestCase):
    def test_literal_noops_duplicate_branches_and_chained_assignment(self):
        for source, code, label in (
                ("'private'.replace('secret', 'secret')", "identity_replace", "same text"),
                ("f'{private()}'.replace('secret', 'secret')", "identity_replace", "same text"),
                ("private(7) if False else private(7)", "identical_branches", "identical branches"),
                ("result = private = private(7)", "overwrite_callable", "overwrites the called name"),
                ('private(help=\'"Sensitive data here\')', "help_quote", "unpaired quote")):
            with self.subTest(code=code):
                prefix = "private = print\n"
                report = review(prefix, prefix + source)
                item, = report["changes"]
                self.assertEqual(item, {"kind": "expression", "change": code, "line": 2})
                self.assertIn(label, approval_warning(report))
                self.assertIn("L2", summary(report))
                for hidden in ("secret", "private", "Sensitive"):
                    self.assertNotIn(hidden, json.dumps(report) + summary(report) + approval_warning(report))
                self.assertIsNone(review(prefix + source, "\n" + prefix + source))
                self.assertIsNone(review(prefix + source, prefix))

    def test_dynamic_receivers_counters_and_intentional_text_are_skipped(self):
        for source in ("obj.replace('old', 'old')", "'a'.replace('a', 'a', count())",
                       "'a'.replace('A', 'a')", "'a'.replace(left, left)", "'a'.replace(*args)",
                       "f() if ready else f()", "f() if False else f(1)", "f = f()",
                       "a = b = f()", "a = b = obj.b()", "f(help='\"quoted\" text')",
                       "f(help='Print \"')", "f(help='value is 2\"')", "f(help='\"')",
                       "f(help='Data \"here')", "f(description='\"Example data')"):
            with self.subTest(source=source):
                prefix = "obj = count = left = args = ready = f = print\n"
                report = review(prefix, prefix + source)
                self.assertFalse(report and any(x["kind"] == "expression" for x in report["changes"]))

    def test_only_extra_occurrences_are_reported_and_the_list_is_bounded(self):
        source = "'x'.replace('x', 'x')\n"
        report = review(source, source * 5)
        self.assertEqual([item["line"] for item in report["changes"]], [2, 3, 4])
        self.assertEqual(report["omitted"], 1)
        self.assertIn("identity_replace", repr(review(None, source)))

    def test_punctuation_and_suspicious_expressions_can_share_the_same_receipt(self):
        old = "one = f'Cannot load folder: {42!r}.'\n"
        additions = ("two = f'Cannot load file {42!r}.'\n"
                     "line = 'a'.replace('b', 'b')\n"
                     "print(line) if False else print(line)\n")
        report = review(old, old + additions)
        self.assertEqual([r["change"] for r in report["changes"]],
                         ["parallel_punctuation", "identity_replace", "identical_branches"])
        self.assertEqual(report["omitted"], 0)
        self.assertNotIn("Cannot load", repr(report))

    def test_budget_and_cancellation_do_not_turn_a_partial_scan_into_a_difference(self):
        from sprig_agent.python_expressions import expression_issues
        source = "print(3) if True else print(3)\n"
        for name in ("MAX_ISSUES", "MAX_NODES"):
            with patch("sprig_agent.python_expressions." + name, 1):
                self.assertIsNone(review(source * 3, source))
                self.assertIsNone(review("", source * 3))

        def stop():
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            expression_issues(ast.parse(source), stop)
        self.assertFalse(expression_issues(ast.parse("'a'.replace('a' * 2, 'a' * 2)"), lambda: None))

    def test_warnings_and_checks_allow_one_last_repair_after_a_new_approval(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                file = root / "display.py"
                file.write_bytes(b"value = 'before'\n")
                requests, prompts = [], []

                def call(name, tool, **args):
                    return answer(protocol, stream, calls=[(name, tool, {"path": file.name, **args})])

                def repair(payload):
                    self.assertNotIn("run", offered(payload))
                    data = next(row for row in values(payload) if "python_api_review" in row)
                    self.assertIn("identity_replace", repr(data["python_api_review"]))
                    self.assertNotIn("before", json.dumps(data["python_api_review"]))
                    return call("fix", "edit_file", old="'before'.replace('a','a')", new="'after'")

                replies = [call("read", "read_file"),
                           call("change", "edit_file", old="'before'", new="'before'.replace('a','a')"), repair]
                code = "from pathlib import Path; raise SystemExit('after' not in Path('display.py').read_text())"
                with backend(protocol, replies, requests, stream=stream) as url:
                    cfg = Config(root, "fixture", base_url=url, wire_api=protocol, stream=stream, proxy="direct",
                                 checks=(tuple(probe(code)["argv"]),), check_before_task=True, syntax_guard=True,
                                 check_after_edit=True, max_steps=3, max_context_bytes=32768)
                    with closing(Tools(cfg, lambda q: prompts.append(q) or True)) as tools:
                        history, _ = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Fix display")
                self.assertEqual(len(requests), 3)
                self.assertEqual(validate_history(history), history)
                self.assertNotIn("python_api_review", json.dumps(history))
                edits = [p for p in prompts if p.startswith("WRITE")]
                self.assertEqual(len(edits), 2)
                self.assertIn("same text", edits[0])
                self.assertNotIn("[Python review]", edits[1])
                self.assertEqual(len(prompts), 5)
                self.assertEqual(file.read_bytes(), b"value = 'after'\n")
