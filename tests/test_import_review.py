"""Static Python import checks never execute an import or assume a public API."""
import ast
from contextlib import closing
from itertools import product
from pathlib import Path
import tempfile
import unittest

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.python_api import EditReview, approval_warning, repair_clue, summary
from sprig_agent.python_imports import MAX_IMPORTS
from sprig_agent.python_repair import repair_edits
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend
from tests.test_python_formats import compare


PREFIX = '"""Package."""\n'
FIRST = "from .hidden import PrivateOld as PrivateOld\n"
SECOND = "from .hidden import PrivateSecond as PrivateSecond\n"
THIRD = "from .hidden import PrivateThird as PrivateThird\n"
BEFORE = PREFIX + FIRST + SECOND
AFTER = PREFIX + THIRD + SECOND + SECOND


class ImportReviewTests(unittest.TestCase):
    def test_removed_explicit_public_reexport_and_duplicate_are_separate(self):
        warning = compare(BEFORE, AFTER)
        old, duplicate = warning["changes"]
        self.assertEqual((old["kind"], old["change"], old["before_line"]), ("import", "reexport_removed", 2))
        self.assertEqual((duplicate["change"], duplicate["line"], duplicate["other_line"]),
                         ("duplicate_import", 4, 3))
        self.assertTrue(all(repair_clue(row) for row in warning["changes"]))
        for rendered in (summary(warning), approval_warning(warning)):
            self.assertIn("re-export", rendered)
            self.assertIn("duplicate", rendered)
        self.assertNotIn("Private", repr(warning) + summary(warning) + approval_warning(warning))
        self.assertNotIn("hidden", repr(warning))
        self.assertEqual(repair_edits(BEFORE, AFTER, warning),
                         [{"start_line": 2, "end_line": 1, "lines": [FIRST.rstrip()]}])

    def test_new_duplicates_use_complete_import_identity_and_only_consecutive_blocks(self):
        for first, second in (("import pack.mod", "import pack.mod"),
                              ("from .lib import value as alias", "from .lib import value as alias"),
                              ("from .lib import value", "from .lib import value as value"),
                              ("from . import value", "from . import value")):
            report = compare(first, first + "\n" + second)
            self.assertEqual(report["changes"][0]["change"], "duplicate_import")
            self.assertNotIn("/repair", summary(report))
            self.assertEqual(repair_edits(first, first + "\n" + second, report), [])
        for body in ("from .a import Item\nfrom ..a import Item", "from . import Item\nimport Item",
                     "from p import a as one, a as two", "import package.one\nimport package.two",
                     "import p\nx = 1\nimport p", "if True:\n    import x\nelse:\n    import x"):
            self.assertIsNone(compare("", body))
        self.assertIsNone(compare(AFTER, "\n" + AFTER))
        self.assertIsNone(compare(AFTER, AFTER.replace(SECOND + SECOND, SECOND)))

    def test_only_an_explicit_export_without_another_binding_may_be_repaired(self):
        for after in ("from other import PrivateOld", "PrivateOld = 1", "def PrivateOld(): pass",
                      "class PrivateOld: pass", "try:\n    import pkg as PrivateOld\nexcept Exception:\n    pass",
                      "from other import *", "def __getattr__(name): pass"):
            warning = compare(FIRST, after)
            self.assertNotIn("reexport_removed", repr(warning))
        for old in ("from private import alias as _local", "import sys", "from .lib import value",
                    "from . import _name as _name", "from other import value as name"):
            self.assertIsNone(compare(old, ""))
        uses = compare(FIRST + "v = PrivateOld", "v = PrivateOld")
        self.assertEqual([item["change"] for item in uses["changes"]], ["removed"])
        self.assertEqual(compare("import json as json", "")["changes"][0]["change"], "reexport_removed")
        self.assertIsNone(compare("", "import sys\n" * (MAX_IMPORTS + 1)))

    def test_bounded_lazy_exports_are_checked_individually_without_executing_them(self):
        lazy = ('def __getattr__(name: str):\n    import warnings\n'
                '    if name == "Other":\n        return explode()\n'
                '    if name == "__version__":\n        return "1"\n    raise AttributeError(name)\n')
        report = compare(FIRST + lazy, lazy)
        self.assertEqual(report["changes"][0]["change"], "reexport_removed")
        self.assertTrue(repair_edits(FIRST + lazy, lazy, report))
        for uncertain in (lazy.replace("Other", "PrivateOld"), lazy.replace('== "Other"', 'in table'),
                          lazy.replace("raise AttributeError(name)", "return registry[name]"),
                          lazy.replace("import warnings", "import warnings as name"),
                          "@dynamic\n" + lazy, "from another import __getattr__\n", lazy * 2):
            self.assertNotIn("reexport_removed", repr(compare(FIRST + uncertain, uncertain)))

    def test_documented_limits_and_ambiguous_insertions_are_respected(self):
        source = "from .hidden import PrivateOld as PrivateOld, value\n"
        self.assertEqual(repair_edits(source, SECOND, compare(source, SECOND)), [])
        self.assertEqual(repair_edits(BEFORE, SECOND, compare(BEFORE, SECOND)), [])
        self.assertEqual(repair_edits(FIRST + THIRD, "", compare(FIRST + THIRD, "")), [])
        review = EditReview(lambda: None, creating=True)
        review.observe(ast.parse(SECOND * 8))
        self.assertEqual(len(review.report["changes"]), 3)
        self.assertEqual(review.report["omitted"], 4)

    def test_checked_warning_reaches_the_model_once_and_never_repairs_without_approval(self):
        for api, stream in product(("messages", "responses", "chat_completions"), (True, False)):
            with self.subTest(protocol=api, stream=stream), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp).resolve() / "__init__.py"
                path.write_bytes(BEFORE.encode())
                requests, approvals = [], []
                wrong = answer(api, stream, calls=[("edit", "edit_file", {"path": path.name,
                                "old": FIRST, "new": THIRD + SECOND})])

                def next_action(body):
                    review, = [o["python_api_review"] for o in values(body) if "python_api_review" in o]
                    self.assertEqual([c["change"] for c in review["changes"]],
                                     ["reexport_removed", "duplicate_import"])
                    return answer(api, stream, text="Review needed")

                with backend(api, [wrong, next_action], requests, stream=stream) as url:
                    cfg = Config(path.parent, "fixture", wire_api=api, stream=stream, base_url=url,
                                 proxy="direct", syntax_guard=True, max_steps=3, max_context_bytes=32768)
                    with closing(Tools(cfg, lambda q: approvals.append(q) or len(approvals) != 2)) as tools:
                        history, _ = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Expose the new error")
                        self.assertIn("re-export", approvals[0])
                        self.assertIn("duplicate", approvals[0])
                        self.assertFalse(tools.change_action("repair")["approved"])
                        self.assertEqual(path.read_bytes(), AFTER.encode())
                        self.assertTrue(tools.change_action("repair")["changed"])
                        self.assertEqual(path.read_bytes(), (PREFIX + FIRST + THIRD + SECOND * 2).encode())
                        self.assertTrue(tools.change_action("undo")["changed"])
                        self.assertEqual(path.read_bytes(), AFTER.encode())
                self.assertEqual(validate_history(history), history)
                self.assertNotIn("python_api_review", repr(history))
                self.assertEqual(len(requests), 2)
                self.assertEqual(len(approvals), 4)
