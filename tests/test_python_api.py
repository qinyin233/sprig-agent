"""Python interface changes remain advisory, scoped and source-free."""
import ast
from contextlib import closing
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context, request_size
from sprig_agent.provider import Provider
from sprig_agent.python_api import annotate, compare, declarations
from sprig_agent.tools import Tools
from tests import test_tui as ui
from tests.test_glob_protocols import answer, values
from tests.test_named_reads import call
from tests.test_native_protocols import backend
from tests.test_tui import ScriptedProvider, response


KEY = "python_api_review"
MARKER = "[Python API review]"
PROTOCOLS = ("chat_completions", "messages", "responses")


def delta(before, after):
    def check():
        pass
    return compare(declarations(ast.parse(before), check), declarations(ast.parse(after), check), check)


class SignatureTests(unittest.TestCase):
    def test_old_binding_witness_and_keyword_risks_are_source_free(self):
        old = 'def sensitive_name(key, *, token="private"): pass'
        new = 'async def sensitive_name(key, /, *, renamed="private"): pass'
        result = delta(old, new)
        item, = result["changes"]
        self.assertEqual(item["change"], "signature_changed")
        self.assertIn("named_parameter_lost", item["risks"])
        self.assertIn("async_changed", item["risks"])
        self.assertIn("old_call_rejected", item["risks"])
        self.assertEqual(item["rejected_old_call"], {"positional": 0, "keywords": 1})
        for text in ("sensitive_name", "token", "private", "renamed"):
            self.assertNotIn(text, json.dumps(result))

    def test_binding_examples_cover_defaults_positional_only_and_keyword_only(self):
        for old, new, args, kwargs in (
            ("a=1", "a", 0, 0),
            ("x, /, *, y", "x, /, *, z", 1, 1),
            ("x, y=2", "x", 2, 0),
            ("x, *, y=1", "x", 1, 1),
            ("x, y", "x, *, y", 2, 0),
        ):
            with self.subTest(before=old, after=new):
                item, = delta(f"def f({old}): pass", f"def f({new}): pass")["changes"]
                self.assertEqual(item["rejected_old_call"], {"positional": args, "keywords": kwargs})
        item, = delta("def f(first, second, *rest, **extra): pass", "def f(second, first): pass")["changes"]
        self.assertEqual(item["risks"], ["positional_index_changed", "varargs_removed", "kwargs_removed"])
        item, = delta("def f(x, **options): pass", "def f(y=None, **options): pass")["changes"]
        self.assertEqual(item["risks"], ["named_parameter_lost"])

    def test_added_constructor_and_method_ignore_receivers_and_line_moves(self):
        original = "class Public:\n    def keep(self, x): pass\n    @classmethod\n    def old(cls): pass"
        updated = ("class Public:\n    def __init__(self, parameter): pass\n    def keep(this, x): return 42\n"
                   "    @staticmethod\n    def old(): pass")
        result = delta(original, updated)
        method, constructor = result["changes"]
        self.assertEqual(method["risks"], ["binding_changed"])
        self.assertEqual((method["before_line"], method["line"]), (4, 5))
        self.assertEqual(constructor, {"kind": "constructor", "line": 2, "change": "added"})
        self.assertIn("direct calls", result["review"])

    def test_keyword_sharing_a_positional_only_name_never_fills_that_slot(self):
        old = "def f(*, x): pass"
        for params, rejected in (("x=1, /, **kw", False), ("x=1, /", True), ("x, /, **kw", True),
                                 ("x=1, /, *args, **kw", False), ("x, y=1, /, **kw", True)):
            with self.subTest(params=params):
                item, = delta(old, f"def f({params}): pass")["changes"]
                self.assertIn("named_parameter_lost", item["risks"])
                self.assertEqual("rejected_old_call" in item, rejected)
                self.assertEqual("old_call_rejected" in item["risks"], rejected)

    def test_bound_receiver_conflict_depends_on_the_positional_only_marker(self):
        old = "class A:\n    def method(self, *, value): pass"
        for params, rejected in (("value, **kw", True), ("value, /, **kw", False)):
            with self.subTest(params=params):
                item, = delta(old, f"class A:\n    def method({params}): pass")["changes"]
                self.assertEqual("rejected_old_call" in item, rejected)

    def test_body_annotations_private_duplicates_and_dynamic_decorators(self):
        for old, new in (
            ("def f(x: str='a'): pass", "\n\ndef f(x: int=1) -> None: return"),
            ("def _helper(x): pass", "class _Hidden:\n    def run(self): pass"),
            ("def f(a): pass\ndef f(b): pass", "def f(): pass"),
            ("class C:\n    def m(x, x): pass", "class C:\n    def m(x): pass"),
            ("def f(*, x, y): pass", "def f(*, y, x): pass"),
            ("def f(x): pass", "@wrap\ndef f(y): pass"),
            ("class A:\n    @property\n    def name(self): pass", "class A: pass"),
            ("def f(): pass", "def f():\n    def local(x): pass"),
        ):
            with self.subTest(before=old):
                self.assertIsNone(delta(old, new))
        item, = delta("def f(x): pass", "def f(x, y=None): pass")["changes"]
        self.assertNotIn("risks", item)

    def test_bounded_and_cancellable_with_removal_prioritized(self):
        old = "def a(): pass\ndef b(): pass\ndef c(): pass\ndef d(): pass"
        new = old.replace("()", "(x=1)").rsplit("\n", 1)[0]
        report = delta(old, new)
        self.assertEqual(report["changes"][0], {"kind": "function", "before_line": 4, "change": "removed"})
        self.assertEqual((len(report["changes"]), report["omitted"]), (3, 1))
        with patch("sprig_agent.python_api.MAX_DECLARATIONS", 1):
            self.assertIsNone(delta(old, new))
        with patch("sprig_agent.python_api.MAX_PARAMETERS", 0):
            self.assertIsNone(delta("def f(x): pass", "def f(): pass"))
        with self.assertRaises(KeyboardInterrupt):
            declarations(ast.parse(old), Mock(side_effect=KeyboardInterrupt))
        with self.assertRaises(KeyboardInterrupt):
            compare({}, declarations(ast.parse(old), lambda: None), Mock(side_effect=KeyboardInterrupt))

    def test_value_return_can_disappear_into_a_final_assignment_or_call(self):
        for end in ("result = run(data)", "run(data)", "await run(data)", "pass"):
            with self.subTest(end=end):
                review = delta("async def work(data): return data", "async def work(data): " + end)
                self.assertEqual(review["changes"][0]["change"], "final_return_removed")

    def test_no_return_warning_for_equivalent_exits_or_unknown_control_flow(self):
        for old, new in (
            ("return", "pass"), ("return None", "pass"),
            ("return value", "return value or fallback"),
            ("return value", "raise ValueError()"),
            ("return value", "if value: return value\n    else: raise ValueError"),
            ("return value", "if True: return value"),
            ("return value", "while True: pass"),
            ("return value", "try: return value\n    finally: close()"),
            ("return value", "yield value"),
            ("return value", "sys.exit(1)"),
            ("return value", "..."),
        ):
            with self.subTest(old=old, new=new):
                prefix = "def get(value):\n    "
                self.assertIsNone(delta(prefix + old, prefix + new))

    def test_receipts_require_an_exact_completed_file_and_digest(self):
        evidence = [("lib.py", "abc", {"changes": []})]
        receipt = {"approved": True, "changed": True, "path": "lib.py", "sha256": "abc"}
        self.assertIn(KEY, annotate(receipt, evidence))
        self.assertNotIn(KEY, receipt)
        for changes in ({"approved": False}, {"changed": False}, {"sha256": "def"},
                        {"path": "other.py"}, {"partial": True}, {"outcome": "uncertain"},
                        {"error": "later failure"}, {"cancelled": True}):
            self.assertIsNone(annotate({**receipt, **changes}, evidence))


class ApiReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.module = self.root / "lib.py"
        self.old = "def load(name): return name\n"
        self.new = "def load(label): return label\n"
        self.module.write_bytes(self.old.encode())
        self.config = Config(self.root, "fixture", proxy="direct", max_steps=4)
        self.args = {"path": self.module.name, "old": self.old, "new": self.new}

    def test_new_repeated_call_pair_reports_both_spans_without_source(self):
        header = "def show(items):\n"
        original = '    print("internal marker")\n    print("separator".upper())\n'
        variant = '    print( "internal marker" )  # first banner\n    print(\n        "separator".upper()\n    )\n'
        loop = "    for item in items:\n        print(item)\n"
        self.module.write_bytes((header + original + loop).encode())
        provider = ScriptedProvider([call("edit", "edit_file", {
            "path": "lib.py", "old": original, "new": variant + loop + original}), response()])
        terminal = []
        with closing(Tools(self.config, lambda _: True)) as tools:
            history, _ = Agent(self.config, provider, tools, terminal.append).run("Update the report")
        self.assertEqual(self.module.read_bytes(), (header + variant + loop + original + loop).encode())
        receipt = json.loads(provider.calls[1][-1]["content"])
        self.assertEqual(receipt["syntax"]["after"]["status"], "parsed")
        repeated, = receipt[KEY]["changes"]
        self.assertEqual(repeated, {"kind": "call_pair", "change": "repeated_calls", "line": 2, "end_line": 5,
                                    "other_line": 8, "other_end_line": 9})
        notice = next(line for line in terminal if line.startswith(MARKER))
        self.assertIn("L2-5", notice)
        self.assertIn("L8-9", notice)
        for text in ("items", "show", "print", "marker", "separator", "first banner"):
            self.assertNotIn(text, notice + json.dumps(receipt[KEY]))
        self.assertNotIn(KEY, json.dumps(history))

    def test_preexisting_repetition_distinct_branches_and_single_calls_are_ignored(self):
        from sprig_agent.python_api import EditReview

        pair = '    print("heading")\n    print("body")\n'
        header = "def emit(item):\n"
        old = header + pair
        for before, after in (
                (old + pair, old + "    # other edit\n" + pair),
                (old, old + '    print("heading")\n'),
                (old, old + '    print("heading")\n    print("other")\n'),
                (old, "def emit(item):\n    if item:\n        print('heading')\n        print('body')\n"
                      "    else:\n        print('heading')\n        print('body')\n"),
                (old, old + "    if item:\n        print('heading')\n        print('body')\n"),
                (old, old + "    pass\n" * 65 + pair),
                (old, old + '    """print("heading")\n    print("body")"""\n')):
            with self.subTest(body=after):
                review = EditReview(lambda: None, creating=False)
                review.observe(ast.parse(before))
                review.observe(ast.parse(after))
                self.assertIsNone(review.report)

    def test_large_call_list_falls_back_to_other_reviews(self):
        from sprig_agent.python_api import EditReview

        body = "".join(f"    print({i})\n" for i in range(1600))
        review = EditReview(lambda: None, creating=False)
        review.observe(ast.parse("def f(one):\n" + body))
        review.observe(ast.parse("def f(two):\n" + body + "    print(1)\n    print(2)\n"))
        self.assertEqual([row["change"] for row in review.report["changes"]], ["signature_changed"])

    def test_deleted_import_points_to_surviving_load_without_disclosing_names(self):
        first = "from private_backend import Halt as PrivateStop\n"
        body = "def stop():\n    raise PrivateStop(0)\n"
        self.module.write_bytes((first + body).encode())
        provider = ScriptedProvider([call("edit", "edit_file", {
            "path": "lib.py", "old": first, "new": ""}), response()])
        output = []
        with closing(Tools(self.config, lambda _: True)) as tools:
            history, _ = Agent(self.config, provider, tools, output.append).run("Change the imports")
        self.assertEqual(self.module.read_bytes(), body.encode())
        receipt = json.loads(provider.calls[1][-1]["content"])
        self.assertEqual(receipt["syntax"]["after"]["status"], "parsed")
        self.assertEqual(receipt[KEY]["changes"], [
            {"kind": "import", "change": "removed", "before_line": 1,
             "line": 2, "risks": ["still_referenced"]}])
        terminal, = [line for line in output if MARKER in line]
        self.assertIn("L2 uses import removed from old L1", terminal)
        for name in ("private_backend", "PrivateStop", "Halt"):
            self.assertNotIn(name, terminal + json.dumps(receipt[KEY]))
        self.assertNotIn(KEY, json.dumps(history))

    def test_oversized_reference_walk_does_not_hide_independent_signature_risk(self):
        header = "import helper\ndef load(name): return helper.load(name)\n"
        changed = "def load(label): return helper.load(label)\n"
        large = "\n" * 6 + "data = [" + "0," * 100_001 + "]\n"
        self.module.write_bytes((header + large).encode())
        provider = ScriptedProvider([call("edit", "edit_file", {
            "path": "lib.py", "old": header, "new": changed}), response()])
        with closing(Tools(self.config, lambda _: True)) as tools:
            Agent(self.config, provider, tools, lambda _: None).run("Change the signature")
        receipt = json.loads(provider.calls[1][-1]["content"])
        self.assertTrue(receipt["changed"])
        change, = receipt[KEY]["changes"]
        self.assertIn("named_parameter_lost", change["risks"])

    def test_removed_import_has_to_leave_a_runtime_reference_without_another_binding(self):
        for old, replacement, body in (
            ("import local as value", "", "def f(value): return value()"),
            ("import local as value", "", "def f():\n    value = object()\n    return value"),
            ("from io import open", "", "def f(): return open('example')"),
            ("from app import Halt", "from other import Halt", "def f(): raise Halt()"),
            ("from app import Halt", "from other import *", "def f(): raise Halt()"),
            ("from app import Halt", "class Halt(Exception): pass", "def f(): raise Halt()"),
            ("from app import Halt", "def Halt(): pass", "def f(): return Halt()"),
            ("import pkg.sub", "import pkg.other", "def f(): return pkg.other"),
            ("import pkg.sub", "", "def f():\n    import pkg.sub\n    return pkg.sub"),
            ("import pkg", "", "def f(): return [pkg for pkg in range(5)]"),
            ("import pkg", "", "def f(): return (lambda pkg: pkg)(1)"),
            ("import pkg", "", "def f():\n    try: pass\n    except ValueError as pkg: return pkg"),
            ("import pkg", "", "def f(x):\n    match x:\n        case [pkg]: return pkg"),
            ("from app import Name", "", "def f(a: Name) -> Name: return a"),
            ("import api", "", "if TYPE_CHECKING:\n    marker = api.Spec"),
            ("import api", "", "def f(): return 'api.Spec'"),
        ):
            with self.subTest(body=body, replacement=replacement):
                self.module.write_bytes((old + "\n\n" + body + "\n").encode())
                provider = ScriptedProvider([call("edit", "edit_file", {
                    "path": "lib.py", "old": old + "\n\n", "new": replacement + "\n"}), response()])
                with closing(Tools(self.config, lambda _: True)) as tools:
                    Agent(self.config, provider, tools, lambda _: None).run("Change imports")
                receipt = json.loads(provider.calls[1][-1]["content"])
                self.assertTrue(receipt["changed"])
                self.assertFalse(any(item["kind"] == "import"
                                     for item in receipt.get(KEY, {}).get("changes", [])))

    def test_unrelated_local_bindings_do_not_hide_a_missing_module_import(self):
        first = "import backend.transport as client\n"
        body = ("def helper(client): return client\n"
                "def nested():\n"
                "    client = object()\n"
                "    def wrapped(): return client\n"
                "    return wrapped\n"
                "class Service:\n"
                "    def send(self): return client.send()\n")
        self.module.write_bytes((first + body).encode())
        provider = ScriptedProvider([call("edit", "edit_file", {
            "path": "lib.py", "old": first, "new": ""}), response()])
        with closing(Tools(self.config, lambda _: True)) as tools:
            Agent(self.config, provider, tools, lambda _: None).run("Refactor")
        receipt = json.loads(provider.calls[1][-1]["content"])
        self.assertEqual(receipt[KEY]["changes"], [
            {"kind": "import", "before_line": 1, "line": 7,
             "change": "removed", "risks": ["still_referenced"]}])

    def test_surviving_import_uses_in_defaults_and_iterables_are_evaluated_outside(self):
        first = "from pkg import fallback\n"
        for body in ("def get(fallback=fallback): return fallback\n",
                     "items = [fallback for fallback in fallback]\n"):
            with self.subTest(body=body):
                self.module.write_bytes((first + body).encode())
                provider = ScriptedProvider([call("edit", "edit_file", {
                    "path": "lib.py", "old": first, "new": ""}), response()])
                with closing(Tools(self.config, lambda _: True)) as tools:
                    Agent(self.config, provider, tools, lambda _: None).run("Change imports")
                receipt = json.loads(provider.calls[1][-1]["content"])
                self.assertEqual(receipt[KEY]["changes"][0]["line"], 1)

    def test_removed_final_return_points_to_end_of_function_after_guard_change(self):
        old = ("class Router:\n"
               "    def resolve(self, request):\n"
               "        if not request: raise ValueError\n"
               "        return request, self\n")
        new = ("class Router:\n"
               "    def resolve(self, request):\n"
               "        if not request:\n"
               "            options = self.choices()\n"
               "            raise ValueError(options)\n")
        self.module.write_bytes(old.encode())
        provider = ScriptedProvider([call("edit", "edit_file", {
            "path": "lib.py", "old": old, "new": new}), response()])
        output = []
        with closing(Tools(self.config, lambda _: True)) as tools:
            history, _ = Agent(self.config, provider, tools, output.append).run("Improve the error")
        receipt = json.loads(provider.calls[1][-1]["content"])
        self.assertEqual(receipt[KEY]["changes"], [
            {"kind": "method", "change": "final_return_removed", "before_line": 4,
             "line": 5, "risks": ["possible_implicit_none"]}])
        terminal, = [line for line in output if MARKER in line]
        self.assertIn("L5 method may fall through (old return L4)", terminal)
        self.assertNotIn(KEY, json.dumps(history))

    def test_last_round_receives_both_regressions_even_with_many_removed_declarations(self):
        first = "from builtins import LookupError as Missing\n"
        retired = "def a(): pass\ndef b(): pass\ndef c(): pass\n"
        body = "def resolve(value):\n    if not value: raise Missing()\n"
        last = "    return value\n"
        old = first + retired + body + last
        check = (sys.executable, "-I", "-B", "-c",
                 "import runpy\nf = runpy.run_path('lib.py')['resolve']\n"
                 "assert f(5) == 5\ntry: f(0)\nexcept LookupError: pass\nelse: raise AssertionError")
        for protocol in PROTOCOLS:
            for stream in (False, True):
                self.module.write_bytes(old.encode())
                captured, approvals = [], []

                def repair(payload):
                    edited = next((row for row in values(payload) if KEY in row), {})
                    changes = edited.get(KEY, {}).get("changes", [])
                    if (not any(c.get("risks") == ["still_referenced"] for c in changes)
                            or not any(c["change"] == "final_return_removed" for c in changes)):
                        return answer(protocol, stream, text="Missing diagnostic")
                    return answer(protocol, stream, calls=[("repair", "edit_lines", {
                        "path": "lib.py", "read_id": edited["read_id"], "edits": [
                            {"start_line": 1, "end_line": 0, "new": first},
                            {"start_line": 3, "end_line": 2, "new": last}]})])

                replies = [answer(protocol, stream, calls=[("clean", "edit_file", {
                    "path": "lib.py", "old": old, "new": body})]), repair]
                with self.subTest(protocol=protocol, stream=stream), backend(
                        protocol, replies, captured, stream=stream) as url:
                    cfg = replace(self.config, wire_api=protocol, stream=stream, base_url=url,
                                  max_steps=2, compact_context=True, checks=(check,), check_after_edit=True)
                    with closing(Tools(cfg, lambda text: approvals.append(text) or True)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Remove unused definitions")
                    sent = list(values(captured[1]["body"]))
                    self.assertTrue(any(row.get("returncode") == 1 for row in sent))
                    note, = [row[KEY] for row in sent if KEY in row]
                    self.assertEqual((len(note["changes"]), note["omitted"]), (3, 2))
                    self.assertIn("final_return_removed", [c["change"] for c in note["changes"]])
                    self.assertTrue(done)
                    self.assertEqual((len(captured), len(approvals)), (2, 4))
                    self.assertEqual(self.module.read_bytes(), (first + body + last).encode())
                    self.assertNotIn(KEY, json.dumps(history))

    def test_three_protocols_direct_keyword_repair_after_passing_fixed_check(self):
        for protocol in PROTOCOLS:
            for stream in (False, True):
                captured, approvals, output, saved = [], [], [], []
                self.module.write_bytes(self.old.encode())
                fixed = "def load(name, *, strict=False): return name\n"

                def repair(payload):
                    edit = next(row for row in values(payload) if KEY in row)
                    self.assertIn("named_parameter_lost", edit[KEY]["changes"][0]["risks"])
                    self.assertTrue(any(row.get("returncode") == 0 for row in values(payload)))
                    return answer(protocol, stream, calls=[("repair", "edit_lines", {
                        "path": "lib.py", "read_id": edit["read_id"],
                        "edits": [{"start_line": 1, "end_line": 1, "new": fixed}]})])

                replies = [answer(protocol, stream, calls=[("change", "edit_file", self.args)]), repair,
                           answer(protocol, stream, text="Done")]
                with self.subTest(protocol=protocol, stream=stream), backend(protocol, replies, captured, stream=stream) as url:
                    check = (sys.executable, "-I", "-B", "-c",
                             "from pathlib import Path; compile(Path('lib.py').read_bytes(),'lib.py','exec')")
                    config = replace(self.config, wire_api=protocol, stream=stream, base_url=url,
                                     checks=(check,), check_after_edit=True)
                    with closing(Tools(config, lambda text: approvals.append(text) or True)) as tools:
                        agent = Agent(config, Provider(config), tools, output.append,
                                      checkpoint=lambda rows: saved.append(json.dumps(rows)))
                        history, done = agent.run("Add strict mode while preserving existing keyword calls")
                    self.assertTrue(done)
                    self.assertEqual(self.module.read_bytes(), fixed.encode())
                    self.assertEqual(len(approvals), 5)
                    self.assertEqual(len(captured), 3)
                    self.assertEqual(sum(MARKER in line for line in output), 2)
                    # Reversing the rename is a second signature change. The previous
                    # note must be gone even though this edit has the same risk label.
                    last, = [row for row in values(captured[-1]["body"]) if KEY in row]
                    self.assertEqual(last["sha256"], hashlib.sha256(fixed.encode()).hexdigest())
                    self.assertNotIn(KEY, json.dumps([history, saved]))
                    self.assertEqual(agent._api_reviews, {})

    def test_multi_patch_matches_only_written_files_and_preserves_read_handles(self):
        paths = ("one.py", "two.py")
        for reject_last in (False, True):
            for name in paths:
                (self.root / name).write_bytes(self.old.encode())
            captured, output = [], []

            def propose(payload):
                ids = {row["path"]: row["read_id"] for row in values(payload)
                       if isinstance(row.get("read_id"), str) and row.get("path") in paths}
                files = [{"path": name, "read_id": ids[name], "patch": "@@\n-" + self.old + "+" + self.new}
                         for name in paths]
                return answer("responses", True, calls=[("both", "patch_files", {"files": files})])

            replies = [answer("responses", True, calls=[(str(i), "read_file", {"path": name})
                                                        for i, name in enumerate(paths)]), propose,
                       answer("responses", True, text="Reviewed")]
            approve = Mock(side_effect=[True, not reject_last])
            with self.subTest(reject=reject_last), backend("responses", replies, captured, stream=True) as url:
                config = replace(self.config, wire_api="responses", stream=True, base_url=url)
                with closing(Tools(config, approve)) as tools:
                    history, _ = Agent(config, Provider(config), tools, output.append).run("Update both definitions")
                result = next(row for row in values(captured[-1]["body"]) if "changed_files" in row)
                self.assertEqual(result["changed_files"], 1 if reject_last else 2)
                self.assertEqual(approve.call_count, 2)
                self.assertEqual(sum(MARKER in line for line in output), result["changed_files"])
                self.assertNotIn(KEY, json.dumps(history))
                for row in result["files"]:
                    if row["changed"]:
                        self.assertIn("read_id", row)
                        self.assertEqual(KEY in row, not reject_last)
                self.assertEqual((self.root / paths[1]).read_bytes(), (self.old if reject_last else self.new).encode())

    def test_new_constructor_uses_existing_parse_and_never_runs_defaults_or_retains_source(self):
        marker = self.root / "not-executed"
        code = ("class Problem(Exception):\r\n"
                f"    def __init__(self, private_key=open({str(marker)!r}, 'w')): pass\r\n")
        output = []
        provider = ScriptedProvider([call("edit", "edit_file", {**self.args, "new": self.old + code}), response()])
        with closing(Tools(self.config, lambda _: True)) as tools, patch("sprig_agent.syntax.ast.parse", wraps=ast.parse) as parse:
            history, _ = Agent(self.config, provider, tools, output.append).run("Add the exception")
            self.assertEqual(parse.call_count, 2)
            self.assertIsNone(tools._api_reviews)
        self.assertFalse(marker.exists())
        review = json.loads(provider.calls[1][-1]["content"])[KEY]
        self.assertEqual(review["changes"], [{"line": 3, "kind": "constructor", "change": "added"}])
        terminal, = [line for line in output if MARKER in line]
        for private in ("Problem", "private_key", marker.name):
            self.assertNotIn(private, terminal + json.dumps(review))
        self.assertNotIn(KEY, json.dumps(history))

    def test_no_hint_on_refusal_disabled_reading_invalid_syntax_or_inconclusive_analysis(self):
        for mode in ("rejected", "read-only", "disabled", "parse", "limit"):
            self.module.write_bytes(self.old.encode())
            cfg = replace(self.config, disabled_tools=("read_file",) if mode == "disabled" else (),
                          read_only=mode == "read-only")
            args = {**self.args, "new": "def broken(\n" if mode == "parse" else self.new}
            provider = ScriptedProvider([call("edit", "edit_file", args), response()])
            output = []
            approve = Mock(return_value=mode != "rejected")
            with self.subTest(mode=mode), closing(Tools(cfg, approve)) as tools:
                with patch("sprig_agent.python_api.declarations", wraps=declarations,
                           side_effect=MemoryError if mode == "limit" else None) as analyze:
                    history, _ = Agent(cfg, provider, tools, output.append).run("Edit the file")
                if mode in ("read-only", "rejected", "disabled"):
                    analyze.assert_not_called()
                self.assertNotIn(KEY, json.dumps([history, provider.calls]))
                self.assertFalse(any(MARKER in line for line in output))
                written = mode not in ("rejected", "read-only")
                self.assertEqual(self.module.read_bytes(), (args["new"] if written else self.old).encode())
                if mode == "limit":
                    self.assertEqual(json.loads(history[-2]["content"])["syntax"]["after"]["status"], "parsed")

    def test_cancellation_during_analysis_precedes_mutation(self):
        provider = ScriptedProvider([call("edit", "edit_file", self.args)])
        with closing(Tools(self.config, lambda _: True)) as tools:
            agent = Agent(self.config, provider, tools, lambda _: None)
            with patch("sprig_agent.python_api.compare", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                agent.run("Update the interface")
            self.assertEqual(self.module.read_bytes(), self.old.encode())
            self.assertIsNone(tools._api_reviews)
            self.assertFalse(agent._api_reviews)

    def test_external_change_during_comparison_prevents_write_and_feedback(self):
        def external(*args):
            self.module.write_bytes(b"external = True\n")
            return compare(*args)

        output = []
        provider = ScriptedProvider([call("edit", "edit_file", self.args), response()])
        with closing(Tools(self.config, lambda _: True)) as tools, \
                patch("sprig_agent.python_api.compare", side_effect=external):
            history, _ = Agent(self.config, provider, tools, output.append).run("Edit the function")
        self.assertIn("file changed during approval", json.loads(history[-2]["content"])["error"])
        self.assertEqual(self.module.read_bytes(), b"external = True\n")
        self.assertFalse(any(MARKER in line for line in output))
        self.assertNotIn(KEY, json.dumps(provider.calls))

    def test_terminal_batch_is_bounded_and_paths_are_escaped(self):
        output = []
        cfg = replace(self.config, max_output=256, api_key="fixture-secret")
        note = delta(self.old, self.new)
        with closing(Tools(cfg, lambda _: False)) as tools:
            agent = Agent(cfg, None, tools, output.append)
            agent._record_api_reviews("edit", {"partial": True}, "{}",
                                      [(f"fixture-secret\x1b{i}.py", str(i), note) for i in range(16)])
        self.assertTrue(output)
        self.assertLessEqual(sum(len(line.encode()) + 1 for line in output), cfg.max_output)
        self.assertIn("old call rejected", output[0])
        self.assertNotIn("fixture-secret", "".join(output))
        self.assertNotIn("\x1b", "".join(output))
        self.assertFalse(agent._api_reviews)

    def test_steering_clears_review_before_the_new_task(self):
        pending = []
        def approve(_):
            pending.append("Finish the review only")
            return True
        provider = ScriptedProvider([call("edit", "edit_file", self.args), response()])
        with closing(Tools(self.config, approve)) as tools:
            agent = Agent(self.config, provider, tools, lambda _: None,
                          receive_input=lambda: [pending.pop()] if pending else [])
            history, _ = agent.run("Edit this file")
        self.assertEqual(history[-2]["content"], "Finish the review only")
        self.assertNotIn(KEY, json.dumps(provider.calls))
        self.assertEqual(self.module.read_bytes(), self.new.encode())

    def test_budget_compaction_elision_and_redaction_never_lose_the_original_receipt(self):
        receipt = {"path": "lib.py", "approved": True, "changed": True, "sha256": "abc", "read_id": "keep"}
        text = json.dumps(receipt)
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "task"},
                   call("edit", "edit_file", self.args), {"role": "tool", "tool_call_id": "edit", "content": text}]
        for protocol in PROTOCOLS:
            for mode in ("room", "limit", "trigger", "output", "elided", "disabled"):
                config = replace(self.config, wire_api=protocol, compact_context=mode == "trigger",
                                 max_output=256 if mode == "output" else 16384, api_key="fixture-private")
                with self.subTest(protocol=protocol, mode=mode), closing(Tools(config, lambda _: False)) as tools:
                    agent = Agent(config, None, tools, lambda _: None)
                    before = request_size(config, history, agent.schemas)
                    if mode == "trigger":
                        agent.config = replace(config, context_trigger_ratio=(before + 1) / config.max_context_bytes)
                    rows, report = prepare_context(agent.config, history, agent.schemas, agent.compact_context)
                    if mode == "limit":
                        report["budget_bytes"] = before
                    if mode == "elided":
                        rows[-1]["content"] = '{"context_elided": true}'
                    note = {**delta(self.old, self.new), "review": "fixture-private"}
                    agent._record_api_reviews("edit", receipt, text, [("lib.py", "abc", note)])
                    agent._show_api_reviews(rows, report, [] if mode == "disabled" else agent.schemas)
                    result = json.loads(rows[-1]["content"])
                    self.assertEqual(KEY in result, mode == "room")
                    self.assertFalse(agent._api_reviews)
                    self.assertNotIn("fixture-private", rows[-1]["content"])
                    self.assertEqual(history[-1]["content"], text)
                    if mode != "elided":
                        self.assertEqual(result["read_id"], "keep")
                        self.assertEqual(report["after_bytes"], request_size(agent.config, rows, agent.schemas))


class ApiReviewTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    click = ui.TuiTests.click
    send_text = ui.TuiTests.send_text

    async def test_enter_repairs_a_dropped_return_without_spending_another_reply(self):
        original = "def get(value):\n    if not value: raise ValueError\n    return value\n"
        edited = original.removesuffix("    return value\n")
        path = self.root / "lib.py"
        path.write_bytes(original.encode())
        check = (sys.executable, "-I", "-B", "-c",
                 "import runpy; assert runpy.run_path('lib.py')['get'](5) == 5")
        self.config = replace(self.config, checks=(check,), max_steps=1)
        provider = ScriptedProvider([call("edit", "edit_file", {"path": path.name, "old": original, "new": edited})])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            await self.send_text(pilot, "Simplify get")
            for _ in range(2):
                await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
                previous = app.screen
                await self.click(pilot, "#approve")
                await self.until(pilot, lambda: app.screen is not previous)
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(app.last_status, 2)
            for choice in ("reject", "approve"):
                await self.send_text(pilot, "/repair")
                await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
                self.assertIn("+    return value", app.screen.description)
                await self.click(pilot, "#" + choice)
                await self.until(pilot, lambda: not app.busy)
                self.assertEqual(path.read_bytes(), (edited if choice == "reject" else original).encode())
                self.assertEqual(app.last_status, 2)
            self.assertIn("repair of", app.messages[-1]["content"])
            await self.send_text(pilot, "/verify")
            await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(app.last_status, 0)
            self.assertEqual(len(provider.calls), 1)

    async def test_return_warning_leaves_the_repair_as_a_separate_rejectable_diff(self):
        original = "def get(value):\n    if not value: raise ValueError\n    return value\n"
        proposal = original.replace("    return value\n", "")
        self.root.joinpath("lib.py").write_bytes(original.encode())
        provider = ScriptedProvider([
            call("edit", "edit_file", {"path": "lib.py", "old": original, "new": proposal}),
            call("repair", "edit_file", {"path": "lib.py", "old": proposal, "new": original}),
            response("Stopped")])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            await self.send_text(pilot, "Simplify get")
            await self.until(pilot, lambda: app.approval is not None)
            self.assertNotIn(MARKER, app.transcript)
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: app.approval is not None and "may fall through" in app.transcript)
            self.assertEqual(self.root.joinpath("lib.py").read_bytes(), proposal.encode())
            await self.click(pilot, "#reject")
            await self.until(pilot, lambda: not app.busy)
            self.assertEqual(self.root.joinpath("lib.py").read_bytes(), proposal.encode())
            self.assertNotIn(KEY, json.dumps(app.messages))

    async def test_enter_and_approval_surface_constructor_feedback_locally(self):
        code = "class Failure(Exception):\n    def __init__(self, *, code): pass\n"
        provider = ScriptedProvider([call("change", "edit_file", {"path": "lib.py", "old": "", "new": code}), response()])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            await self.send_text(pilot, "Create an exception")
            await self.until(pilot, lambda: app.approval is not None)
            self.assertFalse((self.root / "lib.py").exists())
            self.assertNotIn(MARKER, app.transcript)
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: not app.busy)
            self.assertIn(MARKER, app.transcript)
            self.assertIn("constructor", app.transcript)
            self.assertNotIn(KEY, json.dumps(app.messages))
            self.assertEqual((self.root / "lib.py").read_bytes(), code.encode())
