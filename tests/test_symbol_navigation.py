"""Keep search, declaration reads and call locations consistent across scopes."""

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.index import SymbolIndex
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.syntax import IndexUnavailable
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


OVERLOADS = ("class Handler:\n"
             "    @overload\n"
             "    def parse(self, data: bytes): ...\n"
             "    @overload\n"
             "    def parse(self, data: str): ...\n"
             "    @trace\n"
             "    def parse(self, data):\n"
             "        if not data:\n"
             "            raise ValueError('empty')\n"
             "        return data\n")


class SymbolNavigationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / "handler.py"
        self.path.write_bytes(OVERLOADS.encode())
        self.cfg = Config(self.root, "fixture", proxy="direct")
        self.approve = Mock(return_value=False)
        self.tools = Tools(self.cfg, self.approve)
        self.addCleanup(self.tools.close)

    def test_nested_functions_classes_and_exception_branches_agree_with_call_sites(self):
        self.path.write_bytes(("\ufefftry:\r\n import optional\r\nexcept ImportError:\r\n"
                               " class 回退:\r  async def factory(self):\r"
                               "   if enabled:\n    @trace\n    def callback():\n     return target(1)\n"
                               "   return callback\n").encode())
        name = "回退.factory.callback"
        found = self.tools.grep("target")
        self.assertEqual(found["match_symbols"], [
            {"path": self.path.name, "symbol": name, "start_line": 7, "end_line": 9}])
        calls = self.tools.project_map(query="target", include_calls=True)
        self.assertEqual(calls["files"][0]["symbols"][0]["enclosing"], name)
        window = self.tools.project_map(query=name, include_source=True)["files"][0]
        source = self.tools.read_file(self.path.name, symbol=name)
        self.assertEqual(window["content"], source["content"])
        self.assertEqual(window["read_id"], found["match_reads"][0]["read_id"])
        self.assertEqual(source["read_id"], window["read_id"])
        self.assertEqual(source["content"], self.tools.read_file(self.path.name, symbol_line=9)["content"])
        self.assertTrue(source["symbol_complete"])
        self.assertNotIn("optional", source["content"])
        self.approve.assert_not_called()

    def test_declarations_in_blocks_keep_their_lexical_parents(self):
        text = ("def build():\n"
                "    try:\n        with lock:\n            class Inner:\n                def go(self): pass\n"
                "    except Exception:\n        def recover(): pass\n"
                "    else:\n        async def success(): pass\n"
                "    finally:\n        def clean(): pass\n"
                "    match item:\n        case _:\n            def selected(): pass\n"
                "    for x in data:\n        def local(): pass\n"
                "    else:\n        def done(): pass\n"
                "other = 'def hidden(): pass'\n")
        rows = self.tools.index.python(text)
        self.assertEqual([r["name"] for r in rows], [
            "build", "build.Inner", "build.Inner.go", "build.recover", "build.success",
            "build.clean", "build.selected", "build.local", "build.done"])
        for limit, size in (("MAX_NODES", 6), ("MAX_SYMBOLS", 2), ("MAX_NAME_BYTES", 9)):
            index = SymbolIndex()
            with self.subTest(limit=limit), patch("sprig_agent.index." + limit, size):
                with self.assertRaises(IndexUnavailable):
                    index.symbols(text, "python", spans=True)
                self.assertFalse(index.entries)

    def test_anchor_uses_definition_line_including_decorators_in_the_result(self):
        path, name = self.path.name, "Handler.parse"
        choices = self.tools.read_file(path, symbol=name)
        self.assertEqual([s["symbol_line"] for s in choices["symbol_locations"]], [3, 5, 7])
        self.assertNotIn("read_id", choices)
        row, = self.tools.grep("empty")["match_symbols"]
        self.assertEqual((row["symbol_line"], row["start_line"], row["end_line"]), (7, 6, 10))
        result = self.tools.read_file(path, symbol=name, symbol_line=row["symbol_line"])
        self.assertEqual(result["symbol_line"], 7)
        self.assertTrue(result["symbol_complete"])
        self.assertTrue(result["content"].startswith("6:     @trace\n"))
        self.assertNotIn("@overload", result["content"])
        self.assertEqual(self.tools.read_file(path, symbol=name, symbol_line=3)["end_line"], 3)
        self.assertNotIn("content", self.tools.read_file(path, symbol=name, symbol_line=6))
        self.path.write_bytes(b"class Handler:\n    def parse(self, data): return data\n")
        moved = self.tools.read_file(path, symbol=name, symbol_line=7)
        self.assertNotIn("content", moved)
        self.assertNotIn("read_id", moved)
        self.assertEqual(moved["symbol_locations"][0]["symbol_line"], 2)
        self.assertTrue(self.tools.read_file(path, symbol=name, symbol_line=2)["symbol_complete"])
        self.approve.assert_not_called()

    def test_ambiguous_names_on_one_line_never_silently_choose_a_method(self):
        path = self.root / "both.java"
        path.write_bytes(b"class Both { int f(int i) { return 1; } int f() { return 2; } }")
        result = self.tools.read_file(path.name, symbol="Both.f", symbol_line=1)
        self.assertIn("error", result)
        self.assertNotIn("read_id", result)
        self.assertFalse(self.tools.read_versions.snapshot())
        self.assertNotIn("match_symbols", self.tools.grep("return 2", path.name))

    def test_repeated_names_in_native_grammars_are_selected_by_location(self):
        ts = ("function load(x: string): string;\nfunction load(x: number): number;\n"
              "function load(x: string | number) { return x; }")
        samples = {
            "ts": (ts, "load", 3), "tsx": (ts, "load", 3),
            "js": ("function load() { return 1; }\nfunction load(x) { return x; }", "load", 2),
            "java": ("class Data {\n int load(){return 1;}\n int load(int x){return x;}\n}", "Data.load", 3),
            "cpp": ("int load(){return 1;}\nint load(int x){return x;}", "load", 2),
            "c": ("int load(int x);\nint load(int x){return x;}", "load", 2),
            "go": ("package p\nfunc load() int {return 1}\nfunc load(x int) int {return x}", "load", 3),
            "rs": ("#[cfg(test)]\nfn load() -> i32 {1}\n#[cfg(not(test))]\nfn load(x:i32) -> i32 {return x;}", "load", 4),
        }
        for suffix, (text, name, line) in samples.items():
            with self.subTest(suffix=suffix):
                path = "lib." + suffix
                (self.root / path).write_bytes(text.replace("\n", "\r\n").encode())
                self.assertIn("symbol_locations", self.tools.read_file(path, symbol=name))
                found = self.tools.grep("return x", path)
                hint, = found["match_symbols"]
                self.assertEqual((hint["symbol"], hint["symbol_line"]), (name, line))
                selected = self.tools.read_file(path, symbol=name, symbol_line=hint["symbol_line"])
                self.assertEqual(selected["read_id"], found["match_reads"][0]["read_id"])
                self.assertIn("return x", selected["content"])
                self.assertTrue(selected["symbol_complete"])

    def test_two_hints_for_separate_declarations_share_one_version(self):
        self.path.write_bytes(b"if debug:\n def fmt(): return 'target one'\nelse:\n def fmt(): return 'target two'\n")
        result = self.tools.grep("target")
        self.assertEqual([item["symbol_line"] for item in result["match_symbols"]], [2, 4])
        version, = result["match_reads"]
        self.assertEqual(len(self.tools.read_versions.snapshot()), 1)
        self.path.write_bytes(b"# changed\n" + self.path.read_bytes())
        self.assertNotIn("read_id", self.tools.read_file("handler.py", symbol="fmt", symbol_line=2))
        stale = self.tools.execute("edit_lines", {"path": "handler.py", "read_id": version["read_id"],
            "edits": [{"start_line": 2, "end_line": 2, "lines": ["broken"]}]})
        self.assertEqual(stale["edit_failure"]["reason"], "stale_revision")
        self.approve.assert_not_called()

    def test_location_errors_obey_the_wire_budget_and_check_late_exclusions(self):
        self.path.write_bytes(b"def f(): pass\n" * 15)
        with self.tools.limit_page("read_file", 350):
            result = self.tools.read_file(self.path.name, symbol="f")
        self.assertTrue(result["symbol_locations_truncated"])
        self.assertGreater(len(result["symbol_locations"]), 0)
        self.assertLessEqual(self.tools._result_wire_size(result), 350)
        parse = self.tools.index.symbols

        def exclude(*args, **kwargs):
            (self.root / ".sprigignore").write_bytes(b"handler.py\n")
            return parse(*args, **kwargs)

        with patch.object(self.tools.index, "symbols", side_effect=exclude):
            result = self.tools.execute("read_file", {"path": self.path.name, "symbol": "f", "symbol_line": 42})
        self.assertIn("excluded", result["error"])
        self.assertNotIn("symbol_locations", result)
        self.assertFalse(self.tools.read_versions.snapshot())

    def test_invalid_line_or_mode_fails_before_reading(self):
        cases = [{"symbol_line": n, "symbol": "parse"} for n in (None, False, True, 3.0, 0, -1, "7", 1000001)]
        cases.extend([{"symbol_line": 7, "limit": False}, {"image": True, "symbol_line": 7},
                      {"symbol_line": 7, "offset": 5}, {"symbol_line": 7, "cursor": "start"},
                      {"symbol": "parse", "symbol_line": 7, "ranges": [[1, 4]]}])
        with patch.object(self.tools, "_open_read", side_effect=AssertionError("unexpected read")):
            for args in cases:
                with self.subTest(args=args):
                    self.assertIn("error", self.tools.execute("read_file", {"path": self.path.name, **args}))

    def test_symbol_line_with_an_explicit_limit_keeps_the_target_line_inside_the_declaration(self):
        for line, limit, span in ((6, 1, (6, 6)), (7, 3, (6, 8)), (9, 3, (8, 10)), (10, 2, (9, 10)), (8, 5, (6, 10))):
            result = self.tools.read_file("handler.py", symbol_line=line, limit=limit)
            self.assertEqual((result["offset"], result["end_line"]), span)
            self.assertEqual(result["symbol_complete"], limit == 5)
            self.assertEqual(result["symbol_line"], line)
        named = self.tools.read_file("handler.py", symbol="Handler.parse", symbol_line=7, limit=1)
        self.assertEqual(named["content"], "7:     def parse(self, data):\n")
        self.assertFalse(named["symbol_complete"])

    def test_anchored_read_never_moves_past_target_under_early_and_late_byte_caps(self):
        self.path.write_bytes(b"def parse():\n" + b"    x = 123456789\n" * 899 + b"    return x\n")
        for limit in (1, 9, 200, 10000):
            with self.subTest(limit=limit), closing(Tools(replace(self.cfg, max_output=270), self.approve)) as tools:
                with tools.limit_page("read_file", 520):
                    page = tools.read_file(self.path.name, symbol_line=805, limit=limit)
                self.assertIn("805: ", page["content"])
                self.assertLessEqual(page["end_line"] - page["offset"] + 1, limit)
                self.assertFalse(page["symbol_complete"])
                self.assertLessEqual(tools._result_wire_size(page), 520)
        self.approve.assert_not_called()

    def test_all_protocols_preserve_one_line_and_whole_symbol_at_different_caps(self):
        for api in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                first = {"symbol": "Handler.parse", "symbol_line": 7, "path": self.path.name}
                calls = [("head", "read_file", {**first, "limit": 1}),
                         ("full", "read_file", {**first, "limit": 12})]
                captured = []

                replies = [answer(api, stream, calls=calls), answer(api, stream, text="Read the implementation")]
                with self.subTest(api=api, stream=stream), backend(api, replies, captured, stream=stream) as url:
                    cfg = replace(self.cfg, base_url=url, wire_api=api, stream=stream, max_steps=3, max_context_bytes=16384)
                    with closing(Tools(cfg, self.approve)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Read the method")
                    self.assertTrue(done)
                    self.assertEqual(len(captured), 2)
                    reads = [r for r in values(captured[-1]["body"]) if "symbol_complete" in r]
                    self.assertEqual([r["symbol_complete"] for r in reads], [False, True])
                    self.assertEqual(reads[0]["read_id"], reads[1]["read_id"])
                    self.assertEqual(reads[0]["content"], "7:     def parse(self, data):\n")
                    self.assertIn("10: ", reads[1]["content"])
                    self.assertTrue(all(r["bytes"] <= cfg.max_context_bytes for r in captured))
                    validate_history(history)
        self.approve.assert_not_called()

    def test_read_by_line_reaches_a_late_hit_with_no_advisory_hint(self):
        self.path.write_bytes(b"\n".join(f"def f{i}():\n    return 'match {i}'".encode() for i in range(30)))
        hits = self.tools.grep("match")
        self.assertLess(len(hits["match_symbols"]), len(hits["matches"]))
        target = hits["matches"][-1]
        self.assertFalse(any(item["end_line"] >= target["line"] for item in hits["match_symbols"]))
        selected = self.tools.read_file(target["path"], symbol_line=target["line"])
        self.assertEqual(selected["symbol"], "f29")
        self.assertTrue(selected["symbol_complete"])
        self.assertEqual(selected["read_id"], hits["match_reads"][0]["read_id"])

    def test_early_output_and_wire_caps_cannot_drop_target_or_expose_invisible_versions(self):
        self.path.write_bytes(b"def big():\n" + b"    value = 1\n" * 900 + b"    return value\n")
        for cap in (256, 16000):
            with self.subTest(cap=cap), closing(Tools(replace(self.cfg, max_output=cap), self.approve)) as tools:
                with tools.limit_page("read_file", 520), patch.object(tools, "_open_read", wraps=tools._open_read) as read:
                    selected = tools.read_file(self.path.name, symbol_line=875)
                self.assertEqual(read.call_count, 1)
                self.assertIn("875:     value = 1", selected["content"])
                self.assertEqual((selected["symbol_start_line"], selected["symbol_end_line"]), (1, 902))
                self.assertFalse(selected["symbol_complete"])
                self.assertLessEqual(tools._result_wire_size(selected), 520)
                self.assertEqual({selected["read_id"]}, set(dict(tools.read_versions.snapshot())))
        self.path.write_bytes(b"def big():\n    return '" + b"x" * 20000 + b"'\n")
        partial = self.tools.read_file(self.path.name, symbol_line=2)
        self.assertTrue(partial["line_truncated"])
        self.assertNotIn("read_id", partial)
        self.assertFalse(self.tools.read_versions.snapshot())

    def test_line_without_an_unambiguous_declaration_does_not_guess(self):
        for path, text, line in (("module.py", "import json\ndef go(): pass", 1),
                                 ("flat.js", "function a() {} function b() {}", 1),
                                 ("overlap.js", "function a(){\n} function b(){}", 2)):
            (self.root / path).write_bytes(text.encode())
            with self.subTest(path=path):
                result = self.tools.execute("read_file", {"path": path, "symbol_line": line})
                self.assertIn("offset/limit", result["error"])
                self.assertNotIn("read_id", result)
                self.assertNotIn("content", result)

    def test_cpp_qualified_name_inside_namespace_preserves_the_existing_spelling(self):
        path = self.root / "demo.cpp"
        path.write_bytes(b"namespace demo {\nvoid Handler::run(){\n return;\n}\n}\n")
        hint, = self.tools.grep("return", path.name)["match_symbols"]
        self.assertEqual(hint["symbol"], "Handler::run")
        self.assertEqual(self.tools.read_file(path.name, symbol_line=3)["symbol"], hint["symbol"])

    def test_follow_overload_from_grep_through_approved_edit_and_check_on_all_protocols(self):
        check = (sys.executable, "-I", "-B", "-c",
                 "from pathlib import Path; text=Path('handler.py').read_bytes(); "
                 "assert text.count(b'@overload')==2 and b'empty input' in text")
        for api in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                captured, approvals = [], []
                self.path.write_bytes(OVERLOADS.encode())

                def read(body):
                    search = next(v for v in values(body) if v.get("match_symbols"))
                    hint, = search["match_symbols"]
                    args = {key: hint[key] for key in ("path", "symbol", "symbol_line")}
                    hit, = search["matches"]
                    return answer(api, stream, calls=[("read", "read_file", args),
                        ("at", "read_file", {"path": hit["path"], "symbol_line": hit["line"]})])

                def edit(body):
                    source = next(v for v in values(body) if v.get("symbol_complete"))
                    return answer(api, stream, calls=[("edit", "edit_lines", {"path": source["path"],
                        "read_id": source["read_id"], "edits": [{"start_line": 9, "end_line": 9,
                        "lines": ["            raise ValueError('empty input')"]}]})])

                replies = [answer(api, stream, calls=[("find", "grep", {"pattern": "ValueError"})]), read, edit,
                           answer(api, stream, text="Updated")]
                with self.subTest(api=api, stream=stream), backend(api, replies, captured, stream=stream) as url:
                    cfg = replace(self.cfg, base_url=url, wire_api=api, stream=stream, max_steps=4,
                                  max_context_bytes=16384, checks=(check,))
                    with closing(Tools(cfg, lambda prompt: approvals.append(prompt) or True)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Clarify the error")
                    self.assertTrue(done)
                    validate_history(history)
                    search, source, at, change = [json.loads(item["content"]) for item in history
                                                  if item.get("tool_call_id") in ("find", "read", "at", "edit")]
                    self.assertEqual(source["symbol_line"], 7)
                    self.assertEqual(at["symbol_line"], 9)
                    self.assertEqual(at["content"], source["content"])
                    self.assertEqual(at["read_id"], source["read_id"])
                    self.assertEqual(source["read_id"], search["match_reads"][0]["read_id"])
                    self.assertTrue(source["symbol_complete"] and change["changed"])
                    self.assertEqual(self.path.read_bytes(), OVERLOADS.replace("empty", "empty input").encode())
                    self.assertEqual(len(approvals), 2)
                    self.assertTrue(any(m.get("sprig_check") == "acceptance" for m in history))
                    self.assertTrue(all(v["bytes"] <= cfg.max_context_bytes for v in captured))
