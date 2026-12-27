"""Source-free review of new Python format hazards without executing templates."""
import ast
from contextlib import closing
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.python_api import EditReview, approval_warning, summary
from sprig_agent.python_formats import format_issues
from sprig_agent.tools import Tools
from tests.test_requirement_edits import edit
from tests import test_tui as fixture


def compare(original, changed):
    review = EditReview(lambda: None, creating=False)
    for text in (original, changed):
        review.observe(ast.parse(text))
    return review.report


class FormattingReviewTests(unittest.TestCase):
    def test_new_definite_errors_have_lines_but_no_source_names_or_values(self):
        for template, kind in (
                ("'{sensitive_key}'.format(private=1)", "missing_format_argument"),
                ("'{0.secret} {1}'.format('private')", "missing_format_argument"),
                ("'{1[private]}'.format('private')", "missing_format_argument"),
                ("'{0:>{1}}'.format(42)", "missing_format_argument"),
                ("'{} {:{}}'.format(1, 2)", "missing_format_argument"),
                ("'{} {0}'.format('private')", "invalid_format_template"),
                ("'broken {'.format()", "invalid_format_template"),
                ("'{0!q}'.format('private')", "invalid_format_template")):
            with self.subTest(template=template):
                report = compare("value = 0", "value = (\n    " + template + "\n)")
                change, = report["changes"]
                self.assertEqual(change["line"], 2)
                self.assertEqual(change["change"], kind)
                output = json.dumps(report) + summary(report) + approval_warning(report)
                for sensitive in ("sensitive_key", "private", "secret", "broken"):
                    self.assertNotIn(sensitive, output)

    def test_generated_column_specification_reuses_a_value_as_a_width(self):
        old = "def render(labels):\n    return str(labels)"
        body = ("def render(labels):\n"
                "    columns = ' | '.join(f'{{{i}:>{{{i}}}}}' for i in range(len(labels)))\n"
                "    return columns.format(*labels)\n")
        report = compare(old, body)
        change, = report["changes"]
        self.assertEqual((change["change"], change["line"], change["use_line"]), ("format_field_reused", 2, 3))
        self.assertIn("width", approval_warning(report))
        self.assertIn("width", report["review"])
        self.assertNotIn("labels", repr(report))
        self.assertIsNone(compare(body, "\n" + body))
        fixed = ("def render(labels):\n"
                 "    columns = ' | '.join(f'{{{i}:>12}}' for i in range(len(labels)))\n"
                 "    return columns.format(*labels)\n")
        self.assertIsNone(compare(old, fixed))

    def test_generated_format_arguments_are_symbolic_and_line_numbered(self):
        bodies = (("table = ' | '.join('{{{}:<{{{}}}}}'.format(i, i) for i in range(2))\n"
                   "show(table.format(*items).strip())"),
                  ("line = ' '.join(['{{{0}:>{{{0}}}}}'.format(n) for n in columns])\n"
                   "rendered = line.format(*items)"),
                  ("row = '{{{k}:<{{{k}}}}}'.format(k=index)\n"
                   "value = row.format(*texts)"))
        with patch('string.Formatter.vformat', side_effect=AssertionError("never format")):
            for body in bodies:
                with self.subTest(body=body):
                    prefix = "show = print; items = columns = texts = (); index = 0\n"
                    report = compare(prefix, prefix + body)
                    entry, = report['changes']
                    self.assertEqual((entry['change'], entry['line'], entry['use_line']),
                                     ('format_field_reused', 2, 3))
                    self.assertNotIn('index', repr(report))
                    self.assertIsNone(compare(prefix + body, prefix + '\n' + body))

    def test_nested_template_only_when_the_second_use_is_provable(self):
        for inner in ("'{{{}:<{}}}'.format(i, width)", "'{{{0}:<{{{1}}}}}'.format(i, j)",
                      "'{{{}:>12}}'.format(i)", "'{{{}:<{{{}}}}}'.format(i, compute())",
                      "'{{{}:<{{{}}}}}'.format(*values)", "'{{{k}:<{{{k}}}}}'.format(**kw)"):
            with self.subTest(inner=inner):
                body = f"row = ' '.join({inner} for i in indexes)\nshow(row.format(*values))"
                self.assertEqual(format_issues(ast.parse(body), lambda: None), {})
        body = "row = '{{{}:<{{{}}}}}'.format(i, i)\nshow(other.format(*texts))"
        self.assertEqual(format_issues(ast.parse(body), lambda: None), {})

    def test_unknown_inputs_escapes_and_valid_templates_are_left_alone(self):
        for expression in ("'{{key}}'.format()", "'{a} {0}'.format(2, a=1)", "'{} {:{}}'.format(1, 2, 3)",
                           "'{0!r} {1!s} {2!a}'.format(*items)", "'{missing}'.format(**options)",
                           "'{0:>{1}}'.format('value', 3)", "'{0:>{0}}'.format(4)", "'{0[0]}'.format([42])",
                           "'{a.attr}'.format(a=holder)", "unknown.format()", "f'{1+2}'.format()",
                           "foo = f'{{{name}:>{{{name}}}}}'", "'{0:999999999999}'.format('a')"):
            with self.subTest(expression=expression):
                self.assertEqual(format_issues(ast.parse(expression), lambda: None), {})

    def test_regressions_only_even_with_moved_lines_and_duplicate_sites(self):
        old = "print('{missing}'.format())\n"
        self.assertIsNone(compare(old, "\n" + old))
        change, = compare(old, old * 2)["changes"]
        self.assertEqual(change["line"], 2)
        self.assertIsNone(compare(old, "print('{missing}'.format(missing=1))"))

    def test_parallel_template_style_is_a_source_free_observation_never_a_correct_answer(self):
        old = 'label = _("Cannot open folder: \'{key}\'.").format(key=3)\n'
        after = old + 'other = f"Cannot open document \'{42!r}\'."\n'
        report = compare(old, after)
        item = next(row for row in report["changes"] if row["kind"] == "format")
        self.assertEqual(item, {"kind": "format", "change": "parallel_punctuation", "line": 1, "use_line": 2})
        self.assertIn("punctuation", report["review"])
        self.assertIn("punctuation", approval_warning(report))
        for private in ("Cannot", "folder", "document", "value", "key"):
            self.assertNotIn(private, repr(report) + approval_warning(report))
        self.assertIsNone(compare(after, "\n" + after))
        self.assertIsNone(compare(after, after.replace("folder:", "folder")))

    def test_different_messages_and_multiple_fields_are_not_parallel_template_evidence(self):
        first = "msg = 'Unable to open path: {name}.'\n"
        for alternative in ("Unable to open folder: {title}.", "Failed to open text {title}.",
                            "Unable to save folder {title}.", "Unable to open folder {title} {details}.",
                            "Unable to open folder {title}!", "Unable to open folder {{title}}.",
                            "Unable to open folder {title}.\nTrace", "Unable to open folder {title:>{w}}."):
            with self.subTest(alternative=alternative):
                self.assertIsNone(compare(first, first + "second = " + repr(alternative)))
        self.assertIsNone(compare("", "a = 'open: {name}'\nb = 'open {label}'"))

    def test_only_one_mark_may_differ_and_whitespace_alone_does_not_count(self):
        old = "label = 'Cannot find directory: {name}.'\n"
        for gap in (":  ", ".!", "?! ", "/  ", "  "):
            with self.subTest(gap=gap):
                self.assertIsNone(compare(old, old + "extra = 'Cannot find file" + gap + "{name}.'"))
        changed = compare(old, old + "extra = 'Cannot find file, {name}.'")
        self.assertEqual(changed["changes"][0]["change"], "parallel_punctuation")

    def test_no_comparison_if_either_file_exceeds_the_pattern_or_pair_budget(self):
        pair = "a = 'Cannot open path: {name}.'\nb = 'Cannot open file {name}.'\n"
        extra = pair + "c = 'Cannot open link, {name}.'"
        for module in ("python_formats", "python_messages"):
            with patch(f"sprig_agent.{module}.MAX_MESSAGES", 2):
                self.assertIsNone(compare(extra, pair))
                self.assertIsNone(compare(pair, extra))
        dense = "\n".join(f"a = 'Cannot open path{mark} {{name}}.'" for mark in ":,.-!?")
        with patch("sprig_agent.python_messages.MAX_MESSAGES", 7):
            self.assertIsNone(format_issues(ast.parse(dense), lambda: None))
            self.assertIsNone(compare(dense, pair))

    def test_caps_cancel_and_refuse_to_evaluate_any_expressions(self):
        def stop():
            raise KeyboardInterrupt

        with patch('string.Formatter.vformat', side_effect=AssertionError("never format")):
            issues = format_issues(ast.parse("'{0:99999999}'.format(1)"), lambda: None)
            self.assertEqual(issues, {})
        with self.assertRaises(KeyboardInterrupt):
            format_issues(ast.parse("'{}'.format(value)"), stop)
        with patch('sprig_agent.python_formats.MAX_CALLS', 1):
            self.assertIsNone(format_issues(ast.parse("'{}'.format()\n'{}'.format()"), lambda: None))
        for literal in ('x' * 4097 + '{', '{0}' * 200 + '{1}', '{' + '9' * 500 + '}'):
            self.assertFalse(format_issues(ast.parse(f"{literal!r}.format(1)"), lambda: None))

    def test_approval_warning_is_local_and_only_a_matching_write_reaches_the_model(self):
        with tempfile.TemporaryDirectory() as directory:
            for approved in (True, False):
                root = Path(directory).resolve()
                (root / "render.py").write_bytes(b"value = 1\n")
                provider = fixture.ScriptedProvider([edit("edit", "render.py", "value = 1",
                                                         "value = '{private}'.format(other=1)"), fixture.response()])
                prompts, output = [], []
                config = Config(root, "fixture", syntax_guard=True)
                with closing(Tools(config, lambda message: prompts.append(message) or approved)) as tools:
                    history, _ = Agent(config, provider, tools, output.append).run("Change the report")
                self.assertIn("missing format argument", prompts[0])
                self.assertNotIn("missing_format_argument", json.dumps(history))
                self.assertEqual("missing_format_argument" in json.dumps(provider.calls), approved)
                self.assertEqual(any("[Python API review]" in item for item in output), approved)

    def test_failed_check_repair_on_real_http_preserves_fresh_approvals(self):
        from sprig_agent.provider import Provider
        from tests.test_glob_protocols import answer
        from tests.test_multi_patch import offered
        from tests.test_native_protocols import backend

        initial = "def title(keys):\n    return ''\nassert title(['abc']) == '  abc'\n"
        broken = ("    template = ' '.join(f'{{{i}:>{{{i}}}}}' for i in range(len(keys)))\n"
                  "    return template.format(*keys)")
        fixed = "    return ' '.join(key.rjust(5) for key in keys)"
        for api in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                calls, approvals = [], []
                steps = [answer(api, stream, calls=[("read", "read_file", {"path": "card.py"})])]
                for identity, old, new in (("edit", "    return ''", broken), ("fix", broken, fixed)):
                    steps.append(answer(api, stream, calls=[(identity, "edit_file", {
                        "path": "card.py", "old": old, "new": new})]))
                with self.subTest(api=api, stream=stream), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp).resolve()
                    (root / "card.py").write_bytes(initial.encode())
                    with backend(api, steps, calls, stream=stream) as url:
                        cfg = Config(root, "fixture", base_url=url, wire_api=api, stream=stream, proxy="direct",
                                     checks=((sys.executable, "-I", "-B", "card.py"),), check_before_task=True,
                                     check_after_edit=True, max_steps=3, max_context_bytes=32768, syntax_guard=True)
                        with closing(Tools(cfg, lambda prompt: approvals.append(prompt.split()[0]) or True)) as tools:
                            history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Fix the title")
                    self.assertIn("format_field_reused", repr(calls[-1]["body"]))
                    self.assertEqual(offered(calls[-1]["body"]), {"edit_lines", "edit_file"})
                    self.assertTrue(done)
                    self.assertEqual(approvals, ["RUN", "WRITE", "RUN", "WRITE", "RUN"])
                    self.assertNotIn("python_api_review", json.dumps(history))
