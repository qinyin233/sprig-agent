"""Fresh, private and bounded syntactic call locations in all indexed languages."""

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.index import MAX_CACHE_BYTES, MAX_CACHE_ENTRIES, SymbolIndex
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.syntax import IndexUnavailable
from sprig_agent.tools import Tools
from tests.test_edit_checks import DONE, response
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend
from tests.test_planning import replies


SOURCES = {
    "python": ("sample.py", "class Service:\n def caller(self):\n  client.target()\n", "Service.caller", 3),
    "javascript": ("sample.js", "class Service { caller(){ client.target() } }", "Service.caller", 1),
    "typescript": ("sample.ts", "class Service { caller(x: T){ x.target<string>() } }", "Service.caller", 1),
    "tsx": ("sample.tsx", "function App(){ return <div>{client.target()}</div> }", "App", 1),
    "rust": ("sample.rs", "impl Service { fn caller(&self) { self.target(); } }", "Service.caller", 1),
    "go": ("sample.go", "package sample\nfunc caller(){ client.target() }", "caller", 2),
    "c": ("sample.c", "void caller(){ client->target(); }", "caller", 1),
    "cpp": ("sample.cpp", "void caller(){ library::target<T>(); }", "caller", 1),
    "java": ("Sample.java", "class Service { void caller(){ client.target(); } }", "Service.caller", 1),
}


class CallSiteParserTests(unittest.TestCase):
    def setUp(self):
        self.index = SymbolIndex()
        self.addCleanup(self.index.clear)

    def test_all_nine_languages_report_real_call_and_enclosing_declaration(self):
        for language, (_, text, enclosing, line) in SOURCES.items():
            with self.subTest(language=language):
                result = self.index.call_sites(text, language)
                self.assertFalse(result["unresolved"])
                self.assertEqual(len(result["calls"]), 1)
                call = result["calls"][0]
                self.assertEqual((call["name"], call["enclosing"], call["line"]), ("target", enclosing, line))
                self.assertGreater(call["column"], 0)
                self.assertEqual(call["kind"], "call")
                self.assertNotIn("_byte", call)

    def test_same_line_different_methods_and_module_calls_have_correct_enclosures(self):
        text = "class X { a(){target()} b(){target()} } target()"
        calls = self.index.call_sites(text, "javascript")["calls"]
        self.assertEqual([item["enclosing"] for item in calls], ["X.a", "X.b", ""])
        self.assertEqual(len({item["column"] for item in calls}), 3)

    def test_python_nested_async_and_module_enclosures_are_syntactic(self):
        text = "target()\nclass X:\n async def a(self):\n  def inner():\n   target()\n  target()\ntarget()\n"
        calls = self.index.call_sites(text, "python")["calls"]
        self.assertEqual([item["enclosing"] for item in calls], ["", "X.a.inner", "X.a", ""])

    def test_comments_and_plain_strings_are_excluded_but_interpolations_are_not(self):
        for language, text in (
            ("python", "# target()\ns='target()'\nf'{target()}'\n"),
            ("javascript", "// target()\nconst s='target()'; `value: ${target()}`;"),
            ("java", 'class X { String s="target()"; void run(){ /*target()*/ target(); } }'),
        ):
            with self.subTest(language=language):
                calls = self.index.call_sites(text, language)["calls"]
                self.assertEqual([item["name"] for item in calls], ["target"])

    def test_generics_constructors_and_rust_raw_names_keep_name_candidates(self):
        examples = [
            ("javascript", "new Worker(); target()", ["Worker", "target"]),
            ("typescript", "target<T>(); new Worker<T>()", ["target", "Worker"]),
            ("rust", "fn main(){ ns::target::<T>(); r#type(); }", ["target", "type"]),
            ("cpp", "void f(){ ns::target<T>(); new ns::Worker<T>(); }", ["target", "Worker"]),
            ("java", "class X { void f(){ target(); new Worker<String>(); } }", ["target", "Worker"]),
        ]
        for language, text, names in examples:
            with self.subTest(language=language):
                result = self.index.call_sites(text, language)
                self.assertEqual([item["name"] for item in result["calls"]], names)
                self.assertFalse(result["unresolved"])

    def test_dynamic_receivers_and_subscript_calls_are_never_claimed_resolved(self):
        cases = [
            ("python", "factory().target()\nfunctions[0]()\n", ["factory", "target"]),
            ("javascript", "factory().target(); functions[0]();", ["factory", "target"]),
            ("go", "package a\nfunc f(){ target[T](); }", ["target"]),
        ]
        for language, text, names in cases:
            with self.subTest(language=language):
                result = self.index.call_sites(text, language)
                self.assertTrue(result["unresolved"])
                # Nested call expressions can start at the same source byte;
                # their ordering does not describe runtime evaluation order.
                self.assertCountEqual([item["name"] for item in result["calls"]], names)
                self.assertTrue(any(item.get("receiver_unresolved") for item in result["calls"]))

    def test_bom_crlf_cr_unicode_and_utf8_byte_columns(self):
        for language, text in (("python", "\ufeff# 中\r\ndef caller():\r \"中\"; target()\r"),
                               ("javascript", '\ufeff// 中\r\nfunction caller(){\r "中"; target();\r}\r')):
            result = self.index.call_sites(text, language)
            call = result["calls"][0]
            self.assertEqual(call["line"], 3)
            self.assertEqual(call["enclosing"], "caller")
            self.assertEqual(call["column"], len(' "中"; '.encode()) + 1)

    def test_cache_is_content_keyed_detached_and_separate_from_declarations(self):
        text = "def caller():\n target()\n"
        symbols = self.index.symbols(text, "python")
        first = self.index.call_sites(text, "python")
        first["calls"][0]["name"] = "mutated"
        self.assertEqual(self.index.call_sites(text, "python")["calls"][0]["name"], "target")
        self.assertEqual(self.index.symbols(text, "python"), symbols)
        self.assertEqual(self.index.call_sites(text.replace("target", "changed"), "python")["calls"][0]["name"], "changed")
        self.assertEqual(len(self.index.entries), 3)

    def test_cancelled_traversal_and_resource_limits_do_not_poison_cache(self):
        for language, text in (("python", "target(); target()"), ("javascript", "target(); target()")):
            with self.subTest(language=language):
                self.index.clear()
                with patch("sprig_agent.call_sites.MAX_SYMBOLS", 1), self.assertRaises(IndexUnavailable):
                    self.index.call_sites(text, language)
                self.assertFalse(self.index.entries)
                self.assertEqual(len(self.index.call_sites(text, language)["calls"]), 2)
                self.index.clear()
                checks = []
                def cancel():
                    checks.append(True)
                    if len(checks) == 5:
                        raise KeyboardInterrupt
                with self.assertRaises(KeyboardInterrupt):
                    self.index.call_sites(text, language, cancel)
                self.assertFalse(self.index.entries)

    def test_traversal_name_and_target_depth_bounds_are_explicit(self):
        for language in ("python", "javascript"):
            with self.subTest(language=language):
                self.index.clear()
                with patch("sprig_agent.call_sites.MAX_NODES", 1), self.assertRaises(IndexUnavailable):
                    self.index.call_sites("target()", language)
                self.assertFalse(self.index.entries)
                with patch("sprig_agent.call_sites.MAX_NAME_BYTES", 3), self.assertRaises(IndexUnavailable):
                    self.index.call_sites("target()", language)
                self.assertFalse(self.index.entries)
                with self.assertRaises(IndexUnavailable):
                    self.index.call_sites(".".join(["part"] * 70) + "()", language)
                self.assertFalse(self.index.entries)

    def test_malformed_sources_are_flagged_and_can_be_replaced(self):
        for language in ("python", "javascript"):
            self.assertIsNone(self.index.call_sites("def broken( {", language))
            self.assertEqual(self.index.call_sites("target()", language)["calls"][0]["name"], "target")

    def test_cache_entry_and_byte_caps_include_call_metadata(self):
        for number in range(MAX_CACHE_ENTRIES + 20):
            self.index.call_sites(f"def caller_{number}():\n target()\n", "python")
        self.assertLessEqual(len(self.index.entries), MAX_CACHE_ENTRIES)
        self.assertLessEqual(self.index.bytes, MAX_CACHE_BYTES)

    def test_complete_sweep_prunes_only_the_requested_parse_format(self):
        old = "def caller():\n target()\n"
        symbols = self.index.symbols(old, "python")
        spans = self.index.symbols(old, "python", spans=True)
        self.index.call_sites(old, "python")
        with self.index.scan(modes=(b"\0calls\0",)):
            self.index.call_sites("different()", "python")
        self.assertEqual(len(self.index.entries), 3)
        from sprig_agent import index
        with patch.object(index.ast, "parse", wraps=index.ast.parse) as parsed:
            self.assertEqual(self.index.symbols(old, "python"), symbols)
            self.assertEqual(self.index.symbols(old, "python", spans=True), spans)
        self.assertEqual(parsed.call_count, 0)


class CallSiteToolTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name)
        self.root = self.parent / "workspace"
        self.root.mkdir()
        self.config = Config(self.root, "offline", read_only=True, max_output=4096)
        self.tools = Tools(self.config, lambda prompt: self.fail("call lookup requested approval"))
        self.addCleanup(self.tools.close)

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))

    def lookup(self, **arguments):
        return self.tools.execute("project_map", {"query": "target", "include_calls": True, **arguments})

    def test_aliased_call_edit_rechecks_the_import_and_never_uses_a_location_as_approval(self):
        config = replace(self.config, read_only=False)
        path = "client.py"
        source = "from library import target as apply\nresult = apply(3)\n"
        self.write(path, source)
        approvals = []
        with closing(Tools(config, lambda p: approvals.append(p) or False)) as tools:
            row, = tools.project_map(query="target", include_calls=True, include_source=True)["files"]
            edits = [{"start_line": 2, "end_line": 2, "lines": ["result = apply(4)"]}]
            self.assertFalse(tools.edit_lines(path, row["read_id"], edits)["approved"])
            self.assertEqual((self.root / path).read_bytes(), source.encode())
            self.write(path, source.replace("library", "another"))
            stale = tools.edit_lines(path, row["read_id"], edits)
            self.assertEqual(stale["edit_failure"]["reason"], "stale_revision")
        self.assertEqual(len(approvals), 1)
        self.assertEqual((self.root / path).read_bytes(), source.replace("library", "another").encode())

    def test_map_charges_a_long_call_path_once_and_releases_empty_files_after_eviction(self):
        self.tools.config = replace(self.config, max_output=2048)
        path = "long_dir_" + "中" * 40 + "/client.py"
        self.write(path, "from .lib import target as local\n" + "local(0)\n" * 8)
        file, = self.lookup(include_source=True)["files"]
        self.assertEqual(len(file["symbols"]), 8)
        for index in range(5):
            self.write(f"z_{index}.py", "def target(): pass\n" * 8)
        result = self.lookup(include_source=True)
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 2048)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["files"][0]["path"], "z_0.py")
        self.assertNotIn(path, {file["path"] for file in result["files"]})

    def test_additional_call_lines_navigate_past_source_cap_without_granting_more_reads(self):
        self.tools.config = replace(self.config, max_output=16000)
        for n in range(10):
            self.write(f"c{n}.py", "from .lib import target as apply\napply(1)\n# hidden here\napply(2)\n")
        self.write(".sprigignore", "c9.py\n")
        result = self.lookup(include_source=True)
        self.assertTrue(result["truncated"])
        self.assertTrue(result["source_limited"])
        self.assertEqual(result["matched_files"], 9)
        self.assertEqual(len(result["files"]), 8)
        self.assertEqual(result["other_call_lines"], [{"path": "c8.py", "lines": [2, 4]}])
        self.assertNotIn("c9", json.dumps(result["other_call_lines"]))
        self.assertNotIn("hidden here", json.dumps(result))
        self.assertLessEqual(len(self.tools.read_versions.snapshot()), 4)
        self.assertNotIn("c8.py", repr(self.tools.read_versions.snapshot()))
        additional, = self.lookup(path="c8.py", include_source=True)["files"]
        self.assertEqual(additional["ranges"], [[1, 1], [2, 2], [4, 4]])
        self.assertIn("read_id", additional)
        for limit in (560, 1040, 3600):
            with self.subTest(limit=limit), self.tools.limit_page("project_map", limit):
                result = self.lookup(include_source=True)
                self.assertLessEqual(self.tools._result_wire_size(result), limit)
                self.assertNotIn("c9.py", json.dumps(result))
                for extra in result.get("other_call_lines", []):
                    self.assertEqual(set(extra), {"path", "lines"})

    def test_large_alias_import_never_displaces_a_caller_and_a_changed_binding_is_reparsed(self):
        self.write("client.py", "from lib import (\n" + " # omitted\n" * 40 + " target as apply,\n)\napply(1)\n")
        result = self.lookup(include_source=True)
        file, = result["files"]
        self.assertTrue(result["source_limited"])
        self.assertEqual(file["ranges"], [[44, 44]])
        self.assertIn("apply(1)", file["content"])
        self.assertNotIn("omitted", file["content"])
        self.write("client.py", "from lib import other as apply\napply(2)\n")
        self.assertEqual(self.lookup(include_source=True)["files"], [])
        self.assertTrue(self.lookup(query="other", include_source=True)["files"])

    def test_python_aliases_do_not_cross_shadowing_in_other_functions_or_closures(self):
        self.write("client.py", "from library import target as _\n"
                   "def local(x):\n _, y = x\n return _(y)\n"
                   "def uses(x):\n return _(x)\n"
                   "def holds(_):\n def nested(): return _(3)\n return nested()\n"
                   "def unbound():\n x = _(0)\n _ = 1\n return x\n"
                   "class Client:\n def drop(self, _): return _()\n def show(self): return _('ok')\n"
                   "actual = _(5)\n")
        report = self.lookup(include_source=True)
        file, = report["files"]
        self.assertEqual([item["line"] for item in file["symbols"]], [6, 16, 17])
        self.assertEqual(file["ranges"], [[1, 1], [6, 6], [16, 16], [17, 17]])
        self.assertNotIn("return _(y)", file["content"])
        self.assertNotIn("return _(3)", file["content"])
        self.assertNotIn("x = _(0)", file["content"])
        self.write("client.py", "from library import target as _\n"
                   "def switch():\n global _\n _ = other\n"
                   "def may_call_other(): return _(1)\n")
        self.assertEqual(self.lookup(include_source=True)["files"], [])

    def test_combined_lookup_finds_direct_aliases_and_their_import_without_resolving_other_files(self):
        examples = {
            "py": "from .lib import (\r\n target as apply,\r\n)\r\n\r\ndef f():\r\n return apply(\r\n  4)\r\n",
            "js": "import {\n target as apply,\n} from './lib';\n\nfunction f(){\n return apply?.(\n 4) }\n",
            "ts": "import {\n target as apply,\n} from './lib';\n\nfunction f(){\n return apply<number>(\n 4) }\n",
            "tsx": "import {\n target as apply,\n} from './lib';\n\nfunction F(){\n return <b>{apply(\n 4)}</b> }\n",
        }
        for suffix, source in examples.items():
            path = "client." + suffix
            self.write(path, source)
            with self.subTest(suffix=suffix):
                result = self.lookup(path=path, include_source=True, query="Target")
                self.assertFalse(result["truncated"])
                self.assertFalse(result["source_limited"])
                self.assertTrue(result["calls_are_syntactic"])
                file, = result["files"]
                call, = file["symbols"]
                self.assertEqual(call["kind"], "call")
                self.assertEqual((call["name"], call["imported_name"]), ("apply", "target"))
                self.assertEqual((call["import_line"], call["import_end_line"]), (1, 3))
                self.assertEqual((call["line"], call["end_line"]), (6, 7))
                self.assertEqual(file["ranges"], [[1, 3], [6, 7]])
                self.assertIn("target as apply", file["content"])
                self.assertIn("6:", file["content"])
                self.assertNotIn("5:", file["content"])
                self.assertIn("read_id", file)
                self.assertEqual(self.lookup(path=path)["files"], [])
                local = self.lookup(path=path, query="apply")["files"][0]["symbols"][0]
                self.assertEqual(local["line"], 6)
                self.assertNotIn("imported_name", local)
                self.assertNotIn("import_line", local)
                self.assertNotIn("./lib", repr(self.tools.index.entries))

    def test_aliases_require_simple_calls_and_unambiguous_bindings(self):
        examples = {
            "py": ("from .lib import target as apply\n", (
                "def f(apply): return apply(3)", "apply = other\napply(1)", "from package import *\napply(1)",
                "del apply\napply(0)", "def apply(): pass\napply()", "from x import apply\napply()",
                "obj.apply(3)\napply.run(0)", "f = apply\nf()", "result = 'apply()'", "apply[0]()")),
            "ts": ("import { target as apply } from './lib';\n", (
                "function f(apply: any){ return apply(3) }", "try {} catch(apply) {apply(1)}",
                "apply = other; apply()", "const f = ({x: apply}) => apply()", "class apply {}; apply()",
                "obj.apply(); apply.foo()", "const f = apply; f()", "const text = 'apply()'")),
        }
        for suffix, (header, cases) in examples.items():
            for body in cases:
                with self.subTest(suffix=suffix, body=body):
                    path = "user." + suffix
                    self.write(path, header + body)
                    self.assertEqual(self.lookup(path=path, include_source=True)["files"], [])

    def test_one_map_supplies_editable_declaration_and_call_locations_on_each_protocol(self):
        for protocol in ("chat_completions", "messages", "responses"):
            with self.subTest(protocol=protocol):
                self.write("library.py", "def target():\n return 'broken'\n")
                self.write("client.py", "from library import target\ndef caller():\n return target()\n")
                captured, approvals = [], []

                def edit_using_map(body):
                    result = next(row for row in values(body) if row.get("calls_are_syntactic") is True)
                    library = next(row for row in result["files"] if row["path"] == "library.py")
                    self.assertTrue(library["symbol_complete"])
                    self.assertIn("2:  return 'broken'", library["content"])
                    self.assertTrue(any(symbol.get("enclosing") == "caller"
                                        for row in result["files"] for symbol in row["symbols"]))
                    return answer(protocol, False, calls=[("edit", "edit_lines", {
                        "path": "library.py", "read_id": library["read_id"],
                        "edits": [{"start_line": 2, "end_line": 2, "new": " return 'fixed'\n"}]})])

                first = answer(protocol, False, calls=[("map", "project_map", {
                    "query": "target", "include_calls": True, "include_source": True})])
                with backend(protocol, [first, edit_using_map, answer(protocol, False, text="Done")], captured) as url:
                    config = replace(self.config, read_only=False, base_url=url, wire_api=protocol, proxy="direct",
                                     max_steps=3, max_context_bytes=16384,
                                     checks=((sys.executable, "-I", "-B", "-c", "import sys; sys.path.insert(0,'.'); from client import caller; assert caller()=='fixed'"),))
                    with closing(Tools(config, lambda prompt: approvals.append(prompt) or True)) as tools:
                        history, complete = Agent(config, Provider(config), tools, lambda _: None).run("Repair target")
                self.assertTrue(complete)
                self.assertEqual(len(captured), 3)
                self.assertTrue(all(request["bytes"] <= config.max_context_bytes for request in captured))
                self.assertEqual(len(approvals), 2)
                self.assertTrue(history[-1]["tool_call_id"].startswith("sprig-check-"))

    def test_source_preview_checks_fresh_bytes_and_preserves_location_under_small_budget(self):
        self.write("library.py", "def target():\n return 'first'\n")
        original = self.tools._read_validated

        def changed(path, **options):
            self.write(path, "def target():\n return 'changed during lookup'\n")
            return original(path, **options)

        with patch.object(self.tools, "_read_validated", side_effect=changed):
            result = self.lookup(include_source=True)
        self.assertEqual(result["files"][0]["symbols"][0]["name"], "target")
        self.assertTrue(result["source_limited"])
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        self.assertNotIn("changed during lookup", json.dumps(result))

        self.write("library.py", "def target():\n return 'private fixture'\n")
        with self.tools.limit_page("project_map", 450):
            result = self.lookup(include_source=True)
        self.assertEqual(result["files"][0]["path"], "library.py")
        self.assertTrue(result["source_limited"])
        self.assertEqual(self.tools.read_versions.snapshot(), ())

    def test_source_preview_requires_read_permission_and_exact_unambiguous_name(self):
        self.write("library.py", "class A:\n def target(self): return 1\nclass B:\n def target(self): return 2\n")
        result = self.lookup(include_source=True)
        self.assertTrue(result["source_limited"])
        self.assertEqual([row["name"] for row in result["files"][0]["symbols"]], ["A.target", "B.target"])
        self.assertNotIn("read_id", result["files"][0])

        result = self.lookup(query="A.target", include_calls=False, include_source=True)
        self.assertEqual(result["files"][0]["ranges"], [[2, 2]])
        self.assertIn("return 1", result["files"][0]["content"])
        self.assertFalse(result["source_limited"])

        self.tools.config = replace(self.config, disabled_tools=("read_file",))
        with patch.object(self.tools, "_directory") as directory:
            self.assertIn("disabled", self.lookup(include_source=True)["error"])
            directory.assert_not_called()

    def test_source_preview_caps_whole_lines_and_omits_files_with_configured_secrets(self):
        key = "disposable-configured-credential"
        self.tools.config = replace(self.config, api_key=key)
        self.write("private.py", "def target(): return 1\n# " + key)
        self.write("public.py", "@decorate\ndef target():\n" + " value = 1\n" * 40 + " return value\n")
        result = self.lookup(include_source=True)
        self.assertTrue(result["source_limited"])
        self.assertEqual([row["path"] for row in result["files"]], ["public.py"])
        row = result["files"][0]
        self.assertEqual(row["ranges"], [[1, 32]])
        self.assertEqual(row["symbol_end_line"], 43)
        self.assertTrue(row["range_complete"])
        self.assertFalse(row["symbol_complete"])
        self.assertNotIn("return value", row["content"])
        self.assertNotIn(key, repr(self.tools.index.entries))

    def test_cross_file_definition_and_call_sites_are_one_bounded_readonly_result(self):
        self.write("library.py", "def target():\n return 1\n")
        self.write("client.py", "from library import target\ndef caller():\n return target()\n")
        result = self.lookup()
        self.assertTrue(result["calls_are_syntactic"])
        self.assertFalse(result["truncated"])
        symbols = [item for file in result["files"] for item in file["symbols"]]
        self.assertEqual([item["kind"] for item in symbols], ["function", "call"])
        self.assertEqual(symbols[1]["enclosing"], "caller")
        self.assertNotIn("return 1", json.dumps(result))
        self.assertNotIn("sha256", json.dumps(result))
        self.assertNotIn("read_id", json.dumps(result))
        self.assertEqual(self.tools.history.state["records"], [])

    def test_default_declaration_map_and_explicit_false_keep_original_shape(self):
        self.write("module.py", "def target():\n target()\n")
        original = self.tools.execute("project_map", {"query": "target"})
        self.assertEqual(original, self.lookup(include_calls=False))
        self.assertEqual(original["files"][0]["symbols"], [{"name": "target", "line": 1, "kind": "function"}])

    def test_interleaved_default_and_call_maps_reuse_both_parse_formats(self):
        self.write("module.py", "def target():\n target()\n")
        self.lookup()
        from sprig_agent import index
        with patch.object(index.ast, "parse", wraps=index.ast.parse) as parsed:
            self.tools.execute("project_map", {"query": "target"})
            self.lookup()
            self.tools.execute("project_map", {"query": "target"})
            self.lookup()
        self.assertEqual(parsed.call_count, 0)
        self.assertLessEqual(self.tools.index.bytes, MAX_CACHE_BYTES)

    def test_exact_definition_survives_many_calls_at_minimum_output_budget(self):
        self.tools.config = replace(self.config, max_output=256)
        self.write("a.py", "def caller():\n" + " target()\n" * 100)
        self.write("z.py", "def target(): pass\n")
        result = self.lookup()
        self.assertTrue(result["truncated"])
        self.assertEqual(result["files"][0]["path"], "z.py")
        self.assertEqual(result["files"][0]["symbols"][0]["kind"], "function")
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 256)

    def test_candidates_match_exact_call_name_without_import_alias_inference(self):
        self.write("client.py", "from lib import target as renamed\nrenamed()\ntargeted()\ntarget()\nother.target()\n")
        result = self.lookup()
        calls = [item for file in result["files"] for item in file["symbols"] if item["kind"] == "call"]
        self.assertEqual([item["line"] for item in calls], [4, 5])
        self.assertTrue(result["calls_are_syntactic"])

    def test_dollar_identifiers_supported_by_javascript_and_java_are_queryable(self):
        self.write("client.js", "function $target(){}; function caller(){ $target() }")
        result = self.lookup(query="$target")
        symbols = [item for file in result["files"] for item in file["symbols"]]
        self.assertEqual([item["kind"] for item in symbols], ["function", "call"])
        self.assertEqual(symbols[1]["enclosing"], "caller")

    def test_unknown_call_targets_make_empty_result_incomplete(self):
        self.write("client.py", "functions[0]()\n")
        result = self.lookup()
        self.assertEqual(result["files"], [])
        self.assertTrue(result["truncated"])

    def test_invalid_binary_and_oversized_files_do_not_create_false_absence(self):
        for raw in (b"target()\x00", b"target()\xff", b"#" * (512 * 1024 + 1)):
            (self.root / "client.py").write_bytes(raw)
            result = self.lookup()
            self.assertTrue(result["truncated"])
            self.assertEqual(result["files"], [])

    def test_nested_paths_fresh_sources_privacy_and_configured_credentials(self):
        self.write("public/client.py", "def caller():\n target()\n")
        self.write("hidden/client.py", "target()\n")
        self.write(".sprigignore", "hidden/\n")
        self.assertEqual([file["path"] for file in self.lookup()["files"]], ["public/client.py"])
        self.write("public/client.py", "def caller():\n changed()\n")
        self.assertEqual(self.lookup()["files"], [])
        self.write("public/client.py", "target()\n")
        self.write(".sprigignore", "public/\nhidden/\n")
        self.assertEqual(self.lookup()["files"], [])
        (self.root / ".sprigignore").unlink()
        key = "configured-private-credential"
        self.tools.config = replace(self.config, api_key=key)
        self.tools.index.clear()
        self.write("public/client.py", "target()\n# " + key)
        self.write("hidden/client.py", "# no source here\n")
        result = self.lookup()
        self.assertTrue(result["truncated"])
        self.assertNotIn(key, json.dumps(result) + repr(self.tools.index.entries))
        self.assertFalse(any(key in entry[0] for entry in self.tools.index.entries.values()))

    def test_invalid_flags_or_non_simple_queries_fail_before_directory_access(self):
        for arguments in ({"include_calls": "true"}, {"include_calls": 1}, {"query": ""}, {"query": "Service.target"},
                          {"query": "src/client.py"}, {"query": "a|b"}):
            with self.subTest(arguments=arguments), patch.object(self.tools, "_directory") as directory:
                self.assertIn("error", self.lookup(**arguments))
                directory.assert_not_called()

    def test_disabled_and_closed_root_guards_apply_to_call_lookup(self):
        self.tools.config = replace(self.config, disabled_tools=("project_map",))
        self.assertIn("disabled", self.lookup()["error"])
        self.tools.config = self.config
        self.tools.close()
        self.assertIn("error", self.lookup())

    def test_loopback_call_lookup_to_fresh_read_edit_and_independent_check(self):
        self.write("library.py", "def target():\n return 'broken'\n")
        self.write("client.py", "from library import target\ndef caller():\n return target()\n")
        captured, prompts = [], []
        def call(identity, name, arguments):
            return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}
        def read_after_map(payload):
            result = json.loads(payload["messages"][-1]["content"])
            self.assertTrue(result["calls_are_syntactic"])
            self.assertTrue(any(item.get("enclosing") == "caller" for file in result["files"] for item in file["symbols"]))
            return response(call("read", "read_file", {"path": "library.py", "symbol": "target"}))
        def edit_after_read(payload):
            result = json.loads(payload["messages"][-1]["content"])
            self.assertTrue(result["symbol_complete"])
            return response(call("edit", "edit_lines", {"path": "library.py", "read_id": result["read_id"],
                "edits": [{"start_line": 2, "end_line": 2, "new": " return 'fixed'\n"}]}))
        first = response(call("map", "project_map", {"query": "target", "include_calls": True}))
        with replies([first, read_after_map, edit_after_read, DONE], captured) as url:
            config = replace(self.config, read_only=False, base_url=url, proxy="direct", max_steps=4, max_context_bytes=16384,
                             checks=((sys.executable, "-I", "-B", "-c", "import sys; sys.path.insert(0,'.'); from client import caller; assert caller()=='fixed'"),))
            with closing(Tools(config, lambda prompt: prompts.append(prompt) or True)) as tools:
                history, complete = Agent(config, Provider(config), tools, lambda message: None).run("Repair the target")
        self.assertTrue(complete)
        self.assertEqual(validate_history(history), history)
        self.assertEqual(len(captured), 4)
        self.assertTrue(all(size <= 16384 for _, size in captured))
        self.assertEqual(len(prompts), 2)  # The source write and final check each need approval.
        self.assertTrue(history[-1]["tool_call_id"].startswith("sprig-check-"))


if __name__ == "__main__":
    unittest.main()
