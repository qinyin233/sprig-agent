"""Use explicit Python call imports to break ambiguous task map ties."""

import ast
from collections import Counter
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sprig_agent.config import Config
from sprig_agent.index import SymbolIndex, _walk_calls
from sprig_agent.syntax import IndexUnavailable
from sprig_agent.tools import Tools
from tests.test_task_map import declarations


FUNCTION = "def parse_entry(data): return data\n"


class ImportedCallsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.tools = Tools(Config(self.root, "fixture", api_key="test-credential", read_only=True, max_output=512),
                           lambda _: self.fail("unexpected approval"))
        self.addCleanup(self.tools.close)
        for name in ("a_unused", "z_active"):
            self.write(f"src/ui/{name}.py", FUNCTION)

    def write(self, path, text):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(text.encode())
        return file

    def ordered(self, task="fix parse_entry", *, related=True):
        with self.tools.map_task(task, related_only=related):
            result = self.tools.project_map()
        self.assertIn("ranked_by", result)
        text = json.dumps(result, ensure_ascii=False)
        self.assertLessEqual(len(text.encode()), 512)
        self.assertNotIn("read_id", text)
        self.assertNotIn("private note", text + repr(self.tools.index.entries))
        return [path for path, name in declarations(result) if name == "parse_entry"]

    def test_alias_relative_module_and_source_roots_prefer_real_import(self):
        for code in ("from ui.z_active import parse_entry\nparse_entry(0)",
                     "from ui.z_active import parse_entry as parse\nparse('private note')",
                     "from .z_active import parse_entry as parse\nparse(None)",
                     "from . import z_active as delegate\ndelegate.parse_entry(None)",
                     "import ui.z_active as handler\nhandler.parse_entry(1)",
                     "import ui.z_active\nui.z_active.parse_entry(None)",
                     "from ui import z_active\nz_active.parse_entry(None)"):
            with self.subTest(code=code):
                self.write("src/ui/jobs.py", code)
                self.assertEqual(self.ordered(), ["src/ui/z_active.py", "src/ui/a_unused.py"])
                with patch("sprig_agent.index.ast.parse", side_effect=AssertionError("unexpected extra parse")):
                    self.assertEqual(self.ordered()[0], "src/ui/z_active.py")

    def test_task_anchor_propagates_along_one_bridge_and_cannot_override_qualified_choice(self):
        self.write("main.py", "from ui.loader import load_tasks\nload_tasks()\n")
        self.write("src/ui/loader.py", "from .z_active import parse_entry\ndef load_tasks(): return parse_entry(1)\n")
        self.write("other.py", "from ui.a_unused import parse_entry\nparse_entry(1)\n")
        self.write("extra.py", "from ui.a_unused import parse_entry\nparse_entry(2)\n")
        self.assertEqual(self.ordered()[0], "src/ui/a_unused.py")
        self.assertEqual(self.ordered("fix parse_entry from main.py")[0], "src/ui/z_active.py")
        self.assertEqual(self.ordered("fix parse_entry in load_tasks")[0], "src/ui/z_active.py")
        self.assertEqual(self.ordered("main.py needs a_unused.parse_entry")[0], "src/ui/a_unused.py")

    def test_shadowed_dynamic_unused_or_ambiguous_bindings_do_not_elect_a_callee(self):
        for body in ("def f(load): return load(1)", "load = custom\nload(1)", "obj.load(0)",
                     "def load(): pass\nload()", "from other import load\nload(1)", "print('load(1)')",
                     "if True:\n    from other import load\nload(1)", "from unknown import *\nload(1)",
                     "del load\nload(1)", "def f():\n    import x as load\n    load(2)"):
            with self.subTest(body=body):
                self.write("main.py", "from ui.z_active import parse_entry as load\n" + body)
                self.assertEqual(self.ordered()[0], "src/ui/a_unused.py")
        self.write("main.py", "from ui.z_active import parse_entry\nparse_entry(0)\n")
        self.write("ui/z_active.py", FUNCTION)
        self.assertEqual(self.ordered()[0], "src/ui/a_unused.py")

    def test_warm_renames_rebind_the_same_source_without_reusing_a_path_or_reading_ignored_files(self):
        runner = self.write("src/ui/run.py", "from .z_active import parse_entry as parse\nparse(7)\n")
        self.assertEqual(self.ordered()[0], "src/ui/z_active.py")
        with patch("sprig_agent.index.ast.parse", side_effect=AssertionError("reparse")):
            moved = runner.rename(self.root / "run.py")
            self.assertEqual(self.ordered()[0], "src/ui/a_unused.py")
            moved.rename(runner)
            self.assertEqual(self.ordered()[0], "src/ui/z_active.py")
        self.write(".sprigignore", "src/ui/run.py\n")
        self.assertEqual(self.ordered()[0], "src/ui/a_unused.py")
        self.write("other.py", "from ui.z_active import parse_entry\nparse_entry('test-credential')\n")
        self.assertEqual(self.ordered()[0], "src/ui/a_unused.py")
        self.assertNotIn("test-credential", repr(self.tools.index.entries))

    def test_explicit_query_and_unranked_map_keep_their_ordering(self):
        self.write("main.py", "from ui.z_active import parse_entry as load\nload(None)")
        plain = self.tools.project_map()
        self.assertFalse(plain["truncated"])
        self.assertNotIn("ranked_by", plain)
        with self.tools.map_task("fix parse_entry"):
            self.assertEqual(self.tools.project_map(), plain)
            exact = self.tools.project_map(query="parse_entry")
        self.assertNotIn("ranked_by", exact)
        self.assertEqual(declarations(exact)[0], ("src/ui/a_unused.py", "parse_entry"))
        self.write("fill.py", "def helper(): pass\n" * 40)
        self.assertEqual(self.ordered(related=False)[0], "src/ui/z_active.py")

    def test_ranking_is_independent_of_cache_admission_and_obeys_call_budget(self):
        self.write("main.py", "from ui.z_active import parse_entry as load\nload('private note')")
        with patch("sprig_agent.index.MAX_CACHE_BYTES", 1):
            self.assertEqual(self.ordered()[0], "src/ui/z_active.py")
            self.assertEqual(self.tools.index.bytes, 0)
        with patch("sprig_agent.task_map.MAX_CALL_FILES", 0):
            self.assertEqual(self.ordered()[0], "src/ui/a_unused.py")
        with patch("sprig_agent.index.ast.parse", wraps=ast.parse) as parse:
            self.tools.index.clear()
            self.assertEqual(self.ordered()[0], "src/ui/z_active.py")
            self.assertLessEqual(parse.call_count, 4)
            self.assertEqual(self.tools.index.bytes, sum(v.size for v in self.tools.index.entries.values()))

    def test_call_metadata_is_bounded_detached_and_does_not_contain_literal_text(self):
        index = SymbolIndex()
        source = "from .z_active import parse_entry as load\nload('private note')"
        results = []
        index.symbols(source, "python")
        self.assertEqual(index.call_names(source, "python", lambda: None, imports=results), ["load"])
        self.assertEqual(results, [(1, "z_active", "parse_entry")])
        self.assertNotIn("private note", repr(index.entries))
        results.clear()
        with patch("sprig_agent.index.ast.parse", side_effect=AssertionError("cache miss")):
            index.call_names(source, "python", lambda: None, imports=results)
        self.assertEqual(results, [(1, "z_active", "parse_entry")])
        for bound in ("MAX_IMPORTS", "MAX_CALL_LINKS", "MAX_LABEL"):
            with self.subTest(bound=bound), patch("sprig_agent.imported_calls." + bound, 0):
                results.clear()
                symbols, names = SymbolIndex().ranked_python(source, lambda: None, results)
                self.assertEqual((symbols, names, results), ([], ["load"], []))

    def test_package_imports_distinguish_top_level_functions_from_methods(self):
        self.write("src/ui/z_active.py", "class Client:\n    def parse_entry(self): pass\n")
        self.write("src/ui/z_provider/__init__.py", FUNCTION)
        self.write("src/ui/z_provider/loader.py", "from . import parse_entry\nparse_entry(1)")
        self.assertEqual(self.ordered()[0], "src/ui/z_provider/__init__.py")
        self.write("src/ui/z_provider/loader.py", "from ... import parse_entry\nparse_entry(1)")
        self.assertEqual(self.ordered()[0], "src/ui/a_unused.py")

    def test_one_file_has_only_one_vote_even_with_many_aliases(self):
        self.write("src/ui/main.py", "from .z_active import parse_entry as a, parse_entry as b\na(1)\nb(2)\nb(3)")
        self.write("src/ui/other.py", "from .a_unused import parse_entry as c\nc(1)")
        self.assertEqual(self.ordered()[0], "src/ui/a_unused.py")
        self.assertEqual(self.ordered("trace parse_entry through main.py")[0], "src/ui/z_active.py")

    def test_traversal_matches_python_ast_children_and_stops_at_bounds(self):
        source = ("import app as m\n@decorator(x=foo())\nasync def work(a: str = get()):\n"
                  "    return {**more(), 'value': [await m.f(n) for n in items() if ok(n)]}\n"
                  "match x:\n    case {'v': v, **other}: print(f'{v!r}')\n")
        tree = ast.parse(source)
        expected = Counter(map(id, ast.walk(tree)))
        self.assertEqual(Counter(map(id, _walk_calls(tree, lambda: None))), expected)
        with patch("sprig_agent.index.MAX_NODES", expected.total() - 1), self.assertRaises(IndexUnavailable):
            list(_walk_calls(tree, lambda: None))
        visits = []

        def cancel():
            if visits:
                raise KeyboardInterrupt
            visits.append(1)

        with self.assertRaises(KeyboardInterrupt):
            list(_walk_calls(ast.parse("f()\n" * 200), cancel))
