"""Valid Python can still put a new declaration inside a docstring."""

import ast
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.python_api import _doc_headers, summary
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend
from tests.test_python_bindings import review


BASE = '''class Packet:
    def __init__(self, payload):
        """Keep the original value.
        """
        self.payload = payload
'''
METHOD = "    def _restore_private(self):\n        return self.payload\n"
ACCIDENT = BASE.replace('        """\n', '\n' + METHOD + '        """\n')
FIXED = BASE + '\n' + METHOD


def embedded(result):
    return [item for item in (result or {}).get("changes", []) if item["change"] == "inside_docstring"]


class DocstringTests(unittest.TestCase):
    def test_a_new_sibling_in_a_method_docstring_is_text_and_disappears_after_correction(self):
        for ending in ("\n", "\r\n", "\r"):
            with self.subTest(ending=repr(ending)):
                result = review(BASE, ACCIDENT.replace("\n", ending))
                self.assertEqual(embedded(result), [{"kind": "function", "change": "inside_docstring",
                                                     "line": 5, "risks": ["not_a_definition"]}])
                self.assertIn("L5 function header inside a docstring", summary(result))
                self.assertIn("closing quotes", result["review"])
                for secret in ("_restore_private", "__init__", "Packet", "payload", "Keep the original"):
                    self.assertNotIn(secret, json.dumps(result) + summary(result))
                self.assertIsNone(review(ACCIDENT, FIXED))

    def test_top_level_class_and_async_headers_inside_function_and_class_docs(self):
        for scope in ("class Owner", "def run()", "async def _run()"):
            before = scope + ':\n    """Existing.\n    """\n    pass\n'
            after = before.replace('    """\n', 'class Hidden:\n    pass\nasync def 恢复(x):\n    return x\n    """\n')
            with self.subTest(scope=scope):
                rows = embedded(review(before, after))
                self.assertEqual([(r["kind"], r["line"]) for r in rows], [("class", 3), ("function", 5)])

    def test_unchanged_shifted_examples_new_scopes_and_new_files_are_quiet(self):
        self.assertIsNone(review(ACCIDENT, "\n\n" + ACCIDENT))
        self.assertEqual(embedded(review(None, ACCIDENT)), [])
        self.assertEqual(embedded(review("", ACCIDENT)), [])
        self.assertEqual(embedded(review(BASE, BASE + ACCIDENT.replace("Packet", "Other"))), [])
        self.assertEqual(embedded(review('"""Notes."""', '"""Notes.\ndef f():\n    pass\n"""')), [])

    def test_examples_fences_string_data_and_incomplete_or_escaped_headers_are_quiet(self):
        samples = ("    " + METHOD.replace("\n", "\n    "), "    >>> " + METHOD.lstrip(),
                   "        ```python\n" + METHOD + "        ```\n",
                   "        Example::\n\n" + METHOD, "    def text_only():\n    more prose\n",
                   '    def injected():\\n        pass\n', "\tdef odd():\n\t\tpass\n")
        for index, sample in enumerate(samples):
            with self.subTest(index=index):
                self.assertIsNone(review(BASE, ACCIDENT.replace(METHOD, sample)))
        self.assertIsNone(review(BASE, BASE + '        value = """\n' + METHOD + '        """\n'))

    def test_review_keeps_its_cap_and_does_not_lose_signature_checks_on_large_docs(self):
        many = "".join(METHOD.replace("private", f"private_{i}") for i in range(8))
        result = review(BASE, ACCIDENT.replace(METHOD, many))
        self.assertEqual(([item["line"] for item in embedded(result)], result["omitted"]), ([5, 7, 9], 5))
        with patch("sprig_agent.python_api.MAX_DOCSTRING_CHARS", 12):
            result = review(BASE, ACCIDENT.replace("self, payload", "self, payload, extra"))
        self.assertEqual(embedded(result), [])
        self.assertIn("old_call_rejected", result["changes"][0]["risks"])

    def test_a_long_string_scan_can_be_cancelled_and_ambiguous_scopes_are_skipped(self):
        long_doc = ACCIDENT.replace(METHOD, "\n" * 500 + METHOD)
        node = ast.parse(long_doc).body[0].body[0]
        with self.assertRaises(KeyboardInterrupt):
            _doc_headers(node, Mock(side_effect=KeyboardInterrupt))
        self.assertEqual(embedded(review(BASE, ACCIDENT + BASE[BASE.index("    def "):])), [])
        self.assertEqual(embedded(review(BASE, ACCIDENT.replace(METHOD, METHOD.replace("\n", "\\n")))), [])

    def test_protocols_show_one_advisory_after_writing_and_require_a_fresh_approval(self):
        for protocol in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(protocol=protocol, stream=stream), tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "packet.py"
                    path.write_bytes(BASE.encode())
                    approvals, captured, terminal = [], [], []

                    def edit(key, old, new):
                        args = {"path": path.name, "old": old, "new": new}
                        return answer(protocol, stream, calls=[(key, "edit_file", args)])

                    def repair(payload):
                        result, = [row for row in values(payload) if "python_api_review" in row]
                        self.assertEqual(result["syntax"]["after"]["status"], "parsed")
                        self.assertEqual(embedded(result["python_api_review"])[0]["line"], 5)
                        return edit("correct", ACCIDENT, FIXED)

                    replies = [edit("insert", BASE, ACCIDENT), repair, answer(protocol, stream, text="Finished")]
                    with backend(protocol, replies, captured, stream=stream) as url:
                        cfg = Config(Path(tmp), "offline", max_steps=3, max_context_bytes=16384, syntax_guard=True,
                                     base_url=url, proxy="direct", wire_api=protocol, stream=stream)
                        with closing(Tools(cfg, lambda request: approvals.append(request) or True)) as tools:
                            history, done = Agent(cfg, Provider(cfg), tools, terminal.append).run("Add a method")
                    self.assertTrue(done)
                    self.assertEqual((len(approvals), len(captured)), (2, 3))
                    self.assertIn("L5 function header inside a docstring", repr(terminal))
                    self.assertNotIn("inside_docstring", repr(history) + repr(captured[2]["body"]))
                    self.assertTrue(all(message["bytes"] <= cfg.max_context_bytes for message in captured))
                    self.assertEqual(path.read_bytes(), FIXED.encode())
