"""A passing serialization check can hide a deleted parent initializer."""

import ast
from contextlib import closing
from pathlib import Path
import tempfile
import unittest

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.python_api import EditReview, approval_warning, summary
from sprig_agent.python_repair import repair_edits
from sprig_agent.tools import Tools
from tests.test_tui import ScriptedProvider, call, response


HEAD = ("class DecodeError(TransportError, codec.Failure):\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        codec.Failure.__init__(self, *args)\n")
CALL = "        TransportError.__init__(self, *self.args, **kwargs)\n"
TAIL = "\n    def encode(self):\n        return self.args\n"
NEW = HEAD + TAIL.replace("return self.args", "return (self.message, self.position)")
ORIGINAL = HEAD + CALL + TAIL


def review(before, after):
    change = EditReview(lambda: None, creating=False)
    change.observe(ast.parse(before))
    change.observe(ast.parse(after))
    return change.report


def warnings(report):
    return [item for item in (report or {}).get("changes", ()) if item["change"] == "base_init_removed"]


class BaseInitTests(unittest.TestCase):
    def test_multiple_inheritance_one_parent_removed_reports_no_identifiers(self):
        result = review(ORIGINAL, NEW)
        self.assertEqual(warnings(result), [{"kind": "constructor", "before_line": 4, "line": 2,
                                             "change": "base_init_removed", "risks": ["possible_missing_base_state"]}])
        self.assertIn("base initializer", summary(result))
        self.assertIn("old L4", approval_warning(result))
        self.assertNotIn("/repair", approval_warning(result))
        self.assertIn("/repair", summary(result))
        for identity in ("DecodeError", "TransportError", "codec", "message"):
            self.assertNotIn(identity, repr(result) + summary(result))
        self.assertEqual(repair_edits(ORIGINAL, NEW, result),
                         [{"start_line": 4, "end_line": 3, "lines": [CALL.rstrip()]}])

    def test_explicit_base_super_and_positional_only_receiver(self):
        prefix = "class Child(lib.Parent):\n    def __init__(obj, /, value):\n"
        for target in ("super().__init__(value)", "super(Child, obj).__init__(value)", "lib.Parent.__init__(obj, value)"):
            with self.subTest(target=target):
                before = prefix + "        " + target + "\n        obj.value = value\n"
                after = prefix + "        obj.value = value\n"
                self.assertEqual(warnings(review(before, after))[0]["before_line"], 3)
                self.assertEqual(warnings(review(before, before.replace("value)", "value )"))), [])

    def test_changed_dispatch_and_unrecognized_initializers_do_not_offer_restore(self):
        for other in ("super().__init__(*args)", "TransportError.__init__(self, **kwargs)",
                      "if kwargs:\n            TransportError.__init__(self, **kwargs)",
                      "helper.__init__(self)", "fn = TransportError.__init__",
                      "def later():\n            TransportError.__init__(self)",
                      "super(Other, self).__init__()"):
            with self.subTest(other=other):
                self.assertFalse(warnings(review(ORIGINAL, HEAD + "        " + other + "\n" + TAIL)))
        for after in (NEW.replace("codec.Failure):", "Parent):"),
                      NEW.replace("TransportError, ", ""), NEW.replace("DecodeError", "Other"),
                      NEW.replace("__init__(self, *args, **kwargs)", "__init__(obj, *args)")):
            self.assertFalse(warnings(review(ORIGINAL, after)))

    def test_direct_calls_only_and_bounded_analysis(self):
        for source in (ORIGINAL.replace("TransportError, ", "dynamic(), "),
                       ORIGINAL.replace("TransportError, ", ""),
                       ORIGINAL.replace("TransportError.__init__(self", "TransportError.__init__(other"),
                       ORIGINAL.replace(CALL, CALL + CALL),
                       ORIGINAL.replace("    def __init__", "    @wrap\n    def __init__"),
                       ORIGINAL.replace(CALL, "        if args:\n    " + CALL),
                       ORIGINAL.replace(CALL, "        x = 0\n" * 3000 + CALL)):
            with self.subTest(length=len(source)):
                after = source.replace(CALL, "        pass\n")
                self.assertFalse(warnings(review(source, after)))

    def test_multiline_ambiguous_or_shifted_changes_do_not_reinsert(self):
        for before, after in (
            (ORIGINAL.replace(CALL, "        TransportError.__init__(\n            self, *args)\n"), NEW),
            (ORIGINAL.replace(CALL, CALL.rstrip() + "  # conditional\n"), NEW),
            (ORIGINAL, "# shifted\n" + NEW),
            (ORIGINAL, NEW.replace("\n\n", "\n        self.updated = True\n\n")),
        ):
            with self.subTest(input_length=len(before)):
                result = review(before, after)
                self.assertTrue(warnings(result))
                self.assertFalse(repair_edits(before, after, result))

    def test_approval_decline_stale_file_and_visible_review_are_distinct(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name).resolve() / "decoder.py"
            for mode in ("reject", "approve", "disabled", "stale", "unobserved"):
                with self.subTest(mode=mode):
                    path.write_bytes(ORIGINAL.encode())
                    prompts = []
                    def confirm(description):
                        prompts.append(description)
                        if mode == "stale":
                            path.write_bytes(b"# unrelated change\n")
                        return mode != "reject"

                    cfg = Config(path.parent, "local", syntax_guard=mode != "unobserved", max_steps=2,
                                 disabled_tools=("read_file",) if mode == "disabled" else ())
                    provider = ScriptedProvider([call("e1", "edit_file", {
                        "path": path.name, "old": ORIGINAL, "new": NEW}), response()])
                    with closing(Tools(cfg, confirm)) as tools:
                        agent = Agent(cfg, provider, tools, lambda _: None)
                        messages, _ = agent.run("Update encoding")
                    self.assertEqual(len(prompts), 1)
                    self.assertIn("-" + CALL.rstrip(), prompts[0])
                    self.assertEqual("base initializer" in prompts[0].split("--- ")[0],
                                     mode not in ("disabled", "unobserved"))
                    self.assertNotIn("base_init_removed", repr(messages))
                    self.assertEqual("base_init_removed" in repr(provider.calls), mode in ("approve", "unobserved"))
                    wanted = {"reject": ORIGINAL, "stale": "# unrelated change\n"}.get(mode, NEW)
                    self.assertEqual(path.read_bytes(), wanted.encode())

    def test_local_restore_needs_another_approval_preserves_other_work_and_is_undoable(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name).resolve() / "decoder.py"
            old = ORIGINAL.replace("\n", "\r\n")
            new = NEW.replace("\n", "\r\n")
            path.write_bytes(old.encode())
            prompts = []
            with closing(Tools(Config(path.parent, "local", syntax_guard=True),
                               lambda prompt: prompts.append(prompt) or len(prompts) != 2)) as tools:
                self.assertTrue(tools.execute("edit_file", {"path": path.name, "old": old, "new": new})["changed"])
                self.assertFalse(tools.change_action("repair")["approved"])
                self.assertEqual(path.read_bytes(), new.encode())
                self.assertTrue(tools.change_action("repair")["changed"])
                self.assertEqual(len(prompts), 3)
                self.assertIn("+" + CALL.rstrip(), prompts[-1])
                self.assertEqual(path.read_bytes(), new.replace("\r\n\r\n", "\r\n" + CALL.rstrip() + "\r\n\r\n").encode())
                self.assertTrue(tools.change_action("undo")["changed"])
                self.assertEqual(path.read_bytes(), new.encode())
