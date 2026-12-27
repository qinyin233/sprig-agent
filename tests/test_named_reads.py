"""Declaration reads use one validated snapshot and the normal edit protocol."""
from contextlib import closing
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.index import SymbolIndex
from sprig_agent.provider import Provider
from sprig_agent.search import normalize_read_ranges
from sprig_agent.session import validate_history
from sprig_agent.syntax import IndexUnavailable
from sprig_agent.tools import MAX_FILE, Tools
from tests.test_planning import replies


SOURCES = [
    ("source.py", "Service.run", "# before\nclass Service:\n    @staticmethod\n    def run():\n        return 'selected'\n\ndef other(): pass\n", 3, 5),
    ("source.js", "Service.run", "// before\nclass Service {\n  run() {\n    return 'selected';\n  }\n}\nfunction other() {}\n", 3, 5),
    ("source.ts", "Service.run", "// before\nclass Service {\n  run(): string {\n    return 'selected';\n  }\n}\nfunction other() {}\n", 3, 5),
    ("source.tsx", "View", "// before\nfunction View() {\n  return <div>selected</div>;\n}\nfunction Other() { return null; }\n", 2, 4),
    ("source.rs", "Service.run", 'struct Service;\nimpl Service {\n fn run(&self) -> &str {\n  "selected"\n }\n}\nfn other() {}\n', 3, 5),
    ("source.go", "Service.Run", 'package p\ntype Service struct{}\nfunc (s *Service) Run() string {\n return "selected"\n}\nfunc Other() {}\n', 3, 5),
    ("source.c", "run", '// before\nconst char *run(void) {\n return "selected";\n}\nint other(void) { return 0; }\n', 2, 4),
    ("source.cpp", "scope.Service.run", 'namespace scope {\nclass Service {\npublic:\n const char *run() {\n  return "selected";\n }\n};\n}\nvoid other() {}\n', 4, 6),
    ("source.java", "Service.run", 'class Service {\n String run() {\n  return "selected";\n }\n void other() {}\n}\n', 2, 4),
]


def call(identity, name, arguments):
    return {"role": "assistant", "content": None, "tool_calls": [{"id": identity, "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)}}]}


class NamedReadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name).resolve()
        self.root = self.parent / "workspace"
        self.root.mkdir()
        self.config = Config(self.root, "fixture", max_output=6000)
        self.approve = Mock(return_value=True)
        self.cancel = threading.Event()
        self.tools = Tools(self.config, self.approve, self.cancel)
        self.addCleanup(self.tools.close)

    def read(self, path="source.py", symbol="Service.run", **kwargs):
        return self.tools.execute("read_file", {"path": path, "symbol": symbol, **kwargs})

    def test_symbol_line_caps_and_absolute_continuations_across_all_languages(self):
        for name, symbol, text, first, last in SOURCES:
            with self.subTest(name=name):
                (self.root / name).write_bytes(text.encode())
                head = self.read(name, symbol, limit=1)
                self.assertNotIn("error", head)
                self.assertEqual((head["offset"], head["end_line"], head["next_offset"]), (first, first, first + 1))
                self.assertFalse(head["symbol_complete"])
                body = self.read(name, symbol, offset=head["next_offset"], limit=100, line_numbers=False)
                self.assertEqual(body["content"], "".join(text.splitlines(keepends=True)[first:last]))
                self.assertEqual(body["end_line"], last)
                self.assertFalse(body["symbol_complete"])
                self.assertEqual(body["read_id"], head["read_id"])
                full = self.read(name, symbol, limit=last - first + 1)
                self.assertTrue(full["symbol_complete"])
                self.assertEqual((full["offset"], full["end_line"]), (first, last))
        self.approve.assert_not_called()

    def test_out_of_bounds_symbol_page_is_not_an_ordinary_read_or_a_disambiguator(self):
        (self.root / "source.py").write_text(SOURCES[0][2], encoding="utf-8")
        for offset in (2, 6, 8, 1000000):
            result = self.read(offset=offset, limit=2)
            self.assertIn("outside", result["error"])
            self.assertNotIn("content", result)
            self.assertNotIn("read_id", result)
        (self.root / "source.py").write_bytes((SOURCES[0][2] * 2).encode())
        result = self.read(offset=3, limit=3)
        self.assertEqual(result["symbol_match_count"], 2)
        self.assertFalse(self.tools.read_versions.snapshot())

    def test_limited_symbol_measures_the_same_page_without_minting_a_read_id(self):
        path = self.root / "source.py"
        path.write_bytes(SOURCES[0][2].replace("\n", "\r\n").encode())
        args = {"path": path.name, "symbol": "Service.run", "limit": 2}
        size = self.tools.estimate_read_file(args, ahead=0)
        self.assertIsNotNone(size)
        self.assertFalse(self.tools.read_versions.snapshot())
        page = self.tools.execute("read_file", args)
        self.assertEqual(size, self.tools._result_wire_size(page))
        self.assertTrue(page["content"].endswith("\r\n"))
        path.write_bytes(path.read_bytes() + b"# changed\n")
        stale = self.tools.execute("edit_lines", {"path": path.name, "read_id": page["read_id"],
                                                  "edits": [{"start_line": 4, "end_line": 4, "lines": ["    def go():"]}]})
        self.assertIn("error", stale)
        self.approve.assert_not_called()

    def test_disjoint_ranges_use_one_validated_snapshot_for_approved_edits(self):
        raw = "\ufefffirst\r\n中🙂\rskip\nlast".encode()
        path = self.root / "source.txt"
        path.write_bytes(raw)
        arguments = {"path": path.name, "ranges": [[4, 4], [1, 2], [2, 2], [4, 4]]}
        with patch.object(self.tools, "_read_validated", wraps=self.tools._read_validated) as scan:
            result = self.tools.execute("read_file", arguments)
            scan.assert_called_once_with(path.name)
        explicit = self.tools.execute("read_file", {**arguments, "ranges": [[1, 2], [4, 4]], "line_numbers": True})
        self.assertEqual(explicit, result)
        self.assertEqual(result["content"], "1: \ufefffirst\r\n2: 中🙂\r4: last")
        self.assertEqual(result["ranges"], [[1, 2], [4, 4]])
        self.assertEqual(arguments["ranges"], [[4, 4], [1, 2], [2, 2], [4, 4]])
        self.assertEqual(normalize_read_ranges([[1, 1], [2, 2]]), [[1, 1], [2, 2]])
        self.assertEqual(normalize_read_ranges([[3000, 10000], [1, 9000]]), [[1, 10000]])
        self.assertTrue(result["range_complete"])
        self.assertEqual(result["sha256"], hashlib.sha256(raw).hexdigest())
        self.approve.assert_not_called()
        proposal = {"path": path.name, "read_id": result["read_id"],
                    "edits": [{"start_line": 4, "end_line": 4, "new": "updated"}]}
        path.write_bytes(raw.replace(b"skip", b"changed elsewhere"))
        self.assertIn("error", self.tools.execute("edit_lines", proposal))
        self.approve.assert_not_called()
        proposal["read_id"] = self.tools.execute("read_file", arguments)["read_id"]
        self.assertTrue(self.tools.execute("edit_lines", proposal)["changed"])
        self.approve.assert_called_once()
        self.assertEqual(path.read_bytes(), "\ufefffirst\r\n中🙂\rchanged elsewhere\nupdated".encode())

    def test_complete_line_pairs_match_explicit_ranges_without_conferring_write_rights(self):
        from sprig_agent.context import _complete_read

        path = self.root / "sample.txt"
        path.write_bytes("first\r\n中文\rthird\nend".encode())
        args = {"path": path.name, "start_line": 2, "end_line": 3}
        size = self.tools.estimate_read_file(args, ahead=1)
        self.assertIsInstance(size, int)
        read = self.tools.execute("read_file", args)
        self.assertEqual(read["content"], "2: 中文\r3: third\n")
        self.assertEqual(read["ranges"], [[2, 3]])
        self.assertTrue(read["read_id"].endswith("-1"))
        self.assertEqual(size, self.tools._result_wire_size(read))
        self.assertEqual(args, {"path": path.name, "start_line": 2, "end_line": 3})
        self.assertTrue(_complete_read(read, args))
        for extra in ({"start_line": 1}, {"offset": 1}, {"line_numbers": False}, {"ranges": [[2, 3]]}):
            self.assertFalse(_complete_read(read, {**args, **extra}))
        self.assertEqual(read, self.tools.execute("read_file", {"path": path.name, "ranges": [[2, 3]]}))
        beyond = {**args, "end_line": 8}
        self.assertNotIn("read_id", self.tools.execute("read_file", beyond))
        self.assertEqual(self.tools.execute("read_file", {**beyond, "clip_eof": True})["ranges"], [[2, 4]])
        path.write_bytes(b"modified\n")
        stale = {"path": path.name, "read_id": read["read_id"],
                 "edits": [{"start_line": 1, "end_line": 1, "new": "do not write"}]}
        self.assertIn("error", self.tools.execute("edit_lines", stale))
        self.approve.assert_not_called()

    def test_line_pairs_validate_the_entire_file_and_enforce_policy_before_issuing_a_version(self):
        path = self.root / "lines.txt"
        args = {"path": path.name, "start_line": 1, "end_line": 1}
        path.write_bytes(b"selected\nprivate\x00\n")
        self.assertIn("error", self.tools.execute("read_file", args))
        path.write_bytes(b"selected\n" + b"sk-" + b"y" * 32)
        self.assertIn("error", self.tools.execute("read_file", args))
        path.write_bytes(b"a" * 6500 + b"\n")
        self.assertIn("error", self.tools.execute("read_file", args))
        self.assertIn("error", self.tools.execute("read_file", {**args, "path": "../lines.txt"}))
        path.write_bytes(b"selected\n")
        with closing(Tools(replace(self.config, disabled_tools=("read_file",)), self.fail)) as blocked:
            self.assertIn("disabled", blocked.execute("read_file", args)["error"])
        self.assertTrue(self.tools.execute("read_file", args)["read_id"].endswith("-1"))
        self.cancel.set()
        with self.assertRaises(KeyboardInterrupt):
            self.tools.execute("read_file", args)
        self.approve.assert_not_called()

    def test_incomplete_conflicting_and_ambiguous_read_pairs_never_scan(self):
        args = {"path": "not-read.txt", "start_line": 1, "end_line": 2}
        with patch.object(self.tools, "_read_validated") as scan:
            for conflict in ({"offset": 1}, {"limit": None}, {"cursor": "start"}, {"ranges": [[1, 2]]},
                             {"symbol": "x"}, {"symbol_line": 1}, {"line_numbers": False}, {"image": False},
                             {"end_line": True}, {"start_line": 0}, {"end_line": 10001}, {"end_line": 1000001},
                             {"start_line": 3}, {"start_line": "1"}, {"other-private-field": 42}):
                with self.subTest(conflict=conflict):
                    result = self.tools.execute("read_file", {**args, **conflict})
                    self.assertIn("error", result)
                    self.assertNotIn("private", str(result))
                    self.assertIsNone(self.tools.estimate_read_file({**args, **conflict}, ahead=1))
            for key in ("start_line", "end_line"):
                self.assertIn("error", self.tools.execute("read_file", {"path": "not-read.txt", key: 1}))
            scan.assert_not_called()

    def test_range_read_rejects_invalid_selectors_privacy_and_incomplete_results(self):
        path = self.root / "source.txt"
        valid = {"path": path.name, "ranges": [[1, 1], [3, 3]]}
        with patch.object(self.tools, "_read_validated") as scan:
            for ranges in ([], None, [[True, 1]], [[2, 1]], [[0, 1]], [[1, 1.5]],
                           [[1, 10001]], [[1, 6250], [6250, 10001]], [[1, 1000001]], [[i, i] for i in range(1, 10)]):
                self.assertIn("error", self.tools.execute("read_file", {**valid, "ranges": ranges}))
            for extra in ({"image": True}, {"symbol": "x"}, {"cursor": "start"}, {"offset": 2},
                          {"limit": 3}, {"line_numbers": False}, {"path": ".env"}):
                self.assertIn("error", self.tools.execute("read_file", {**valid, **extra}))
            scan.assert_not_called()
        path.write_bytes(b"first\nsecond\n")
        rejected = self.tools.execute("read_file", {**valid, "ranges": [[1, 1], [2, 4], [7, 8]]})
        self.assertIn("end of the file", rejected["error"])
        self.assertEqual(rejected["total_lines"], 2)
        self.assertEqual(rejected["first_out_of_range"], [2, 4])
        self.assertEqual(rejected["retry_ranges"], [[1, 1], [2, 2]])
        self.assertTrue({"content", "sha256", "read_id"}.isdisjoint(rejected))
        smaller = {"error": rejected["error"], "total_lines": 2}
        with self.tools.limit_page("read_file", self.tools._result_wire_size(smaller)):
            self.assertEqual(self.tools.execute("read_file", valid), smaller)
        retry = self.tools.execute("read_file", {**valid, "ranges": rejected["retry_ranges"]})
        self.assertEqual(retry["content"], "1: first\n2: second\n")
        self.assertTrue(retry["read_id"].endswith("-1"))
        path.write_bytes(b"first\n" + b"sk-" + b"z" * 30 + b"\nthird\n")
        self.assertEqual(set(self.tools.execute("read_file", valid)), {"error"})
        secret = "fixture-private-value"
        path.write_bytes(f"first\n{secret}\nthird\n".encode())
        with closing(Tools(replace(self.config, api_key=secret), self.approve)) as tools:
            result = tools.execute("read_file", valid)
            self.assertTrue(result["range_complete"])
            self.assertNotIn("sha256", result)
            self.assertNotIn("read_id", result)
            self.assertNotIn(secret, json.dumps(result))
        path.write_bytes(b'"' * 100 + b"\nsecond\nthird\n")
        with closing(Tools(replace(self.config, max_output=256), self.approve)) as tools:
            self.assertEqual(set(tools.execute("read_file", valid)), {"error"})
            path.write_bytes(b"first\nsecond\nthird\n")
            result = tools.execute("read_file", valid)
            self.assertTrue(result["read_id"].endswith("-1"))
            self.assertLessEqual(len(json.dumps(result).encode()), 256)
        self.cancel.set()
        with self.assertRaises(KeyboardInterrupt):
            self.tools.execute("read_file", valid)
        self.approve.assert_not_called()

    def test_opt_in_range_read_keeps_complete_lines_at_eof(self):
        path = self.root / "source.txt"
        raw = "first\r\n中文\r\ngap\nbefore\r\nlast".encode()
        path.write_bytes(raw)
        arguments = {"path": path.name, "ranges": [[1, 2], [4, 9], [23, 27]], "clip_eof": True}
        with patch.object(self.tools, "_read_validated", wraps=self.tools._read_validated) as read:
            result = self.tools.execute("read_file", arguments)
        read.assert_called_once()
        self.assertEqual(result["ranges"], [[1, 2], [4, 5]])
        self.assertEqual(result["content"], "1: first\r\n2: 中文\r\n4: before\r\n5: last")
        self.assertTrue(result["range_complete"])
        self.assertTrue(result["eof_clipped"])
        self.assertEqual(result["total_lines"], 5)
        self.assertEqual(result["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertTrue(result["read_id"].endswith("-1"))
        self.assertIn("error", self.tools.execute("read_file", {**arguments, "ranges": [[6, 9]]}))
        self.assertIn("error", self.tools.execute("read_file", {**arguments, "clip_eof": 1}))
        self.assertIn("error", self.tools.execute("read_file", {"path": path.name, "clip_eof": True}))
        with self.tools.limit_page("read_file", self.tools._result_wire_size(result) - 1):
            clipped_out = self.tools.execute("read_file", arguments)
        self.assertIn("error", clipped_out)
        self.assertNotIn("content", clipped_out)
        self.approve.assert_not_called()

    def test_eof_clipped_window_supports_approved_edit_in_two_requests(self):
        from tests.test_glob_protocols import answer, values
        from tests.test_native_protocols import backend

        path = self.root / "source.py"
        check = (sys.executable, "-I", "-B", "-c",
                 "from pathlib import Path; assert Path('source.py').read_bytes().endswith(b'value = 4\\r\\n')")
        for protocol in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(protocol=protocol, stream=stream):
                    path.write_bytes(b"# first\r\n# gap\r\nvalue = 2\r\n")
                    self.approve.reset_mock()
                    calls = [("read", "read_file", {"path": path.name, "ranges": [[1, 1], [3, 12]], "clip_eof": True})]

                    def edit(data):
                        result = next((row for row in values(data) if row.get("eof_clipped") is True), {})
                        self.assertEqual(result.get("ranges"), [[1, 1], [3, 3]])
                        self.assertEqual(result["content"], "1: # first\r\n3: value = 2\r\n")
                        return answer(protocol, stream, calls=[("edit", "edit_lines", {
                            "path": path.name, "read_id": result["read_id"],
                            "edits": [{"start_line": 3, "end_line": 3, "lines": ["value = 4"]}],
                        })])

                    captured = []
                    with backend(protocol, [answer(protocol, stream, calls=calls), edit], captured, stream=stream) as url:
                        config = replace(self.config, base_url=url, proxy="direct", wire_api=protocol,
                                         stream=stream, max_steps=2, max_context_bytes=16384, checks=(check,))
                        with closing(Tools(config, self.approve)) as tools:
                            messages, complete = Agent(config, Provider(config), tools, lambda _: None).run("Set value to 4")
                    self.assertTrue(complete)
                    self.assertEqual(len(captured), 2)
                    self.assertEqual(self.approve.call_count, 2)
                    self.assertEqual(validate_history(messages), messages)
                    self.assertEqual(path.read_bytes(), b"# first\r\n# gap\r\nvalue = 4\r\n")

    def test_all_nine_languages_select_expected_physical_lines_and_revision(self):
        for path, name, source, start, end in SOURCES:
            with self.subTest(language=path):
                raw = source.encode()
                (self.root / path).write_bytes(raw)
                result = self.read(path, name)
                self.assertNotIn("error", result)
                self.assertEqual((result["symbol_start_line"], result["symbol_end_line"]), (start, end))
                lines = source.splitlines(keepends=True)
                self.assertEqual(result["content"], "".join(f"{number}: " + lines[number - 1] for number in range(start, end + 1)))
                self.assertTrue(result["symbol_complete"])
                self.assertTrue(result["truncated"], "file has more lines beyond the selected declaration")
                self.assertEqual(result["sha256"], hashlib.sha256(raw).hexdigest())
                self.assertIn("read_id", result)
                raw_result = self.read(path, name, line_numbers=False)
                self.assertEqual(raw_result["content"], "".join(lines[start - 1:end]))
                self.assertNotIn("line_numbers", raw_result)
        self.approve.assert_not_called()

    def test_python_bom_unicode_names_and_all_physical_line_endings(self):
        for ending in ("\n", "\r\n", "\r"):
            source = "\ufeffclass 服务:" + ending + "    def 处理(self):" + ending + "        return '中文🙂'" + ending
            raw = source.encode()
            (self.root / "source.py").write_bytes(raw)
            result = self.read(symbol="服务.处理", line_numbers=False)
            self.assertTrue(result["symbol_complete"], result)
            self.assertEqual(result["content"], ending.join(source.split(ending)[1:]))
            self.assertEqual(result["sha256"], hashlib.sha256(raw).hexdigest())

    def test_ambiguous_overloads_and_missing_symbols_never_choose_a_definition(self):
        source = "\n".join("def same(): return " + str(number) for number in range(30))
        (self.root / "source.py").write_text(source, encoding="utf-8")
        with closing(Tools(replace(self.config, max_output=256), self.approve)) as tools:
            result = tools.execute("read_file", {"path": "source.py", "symbol": "same"})
        self.assertEqual(result["symbol_match_count"], 30)
        self.assertTrue(result["symbol_locations_truncated"])
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()), 256)
        self.assertNotIn("read_id", result)
        self.assertNotIn("content", result)
        result = self.read(symbol="missing")
        self.assertEqual(result["symbol_match_count"], 0)
        self.assertNotIn("sha256", result)

    def test_wrong_qualification_only_suggests_bounded_public_declarations_in_the_same_file(self):
        secret = "fixture_private_symbol"
        source = f"class {secret}:\n    def run(self): pass\n" + "".join(
            f"class Handler{index}:\n    def run(self): pass\n" for index in range(12))
        path = self.root / "source.py"
        path.write_bytes(source.encode())
        (self.root / "unrelated.py").write_bytes(b"class Another:\n    def run(self): pass\n")
        with closing(Tools(replace(self.config, max_output=256, api_key=secret), self.approve)) as tools:
            result = tools.execute("read_file", {"path": "source.py", "symbol": "Wrong.Run"})
            suggestions = result["symbol_suggestions"]
            self.assertTrue(result["symbol_suggestions_truncated"])
            self.assertGreater(len(suggestions), 0)
            self.assertLessEqual(len(suggestions), 8)
            self.assertEqual(suggestions[0], {"name": "Handler0.run", "start_line": 4, "end_line": 4})
            self.assertEqual(result["symbol_match_count"], 0)
            self.assertFalse({"path", "content", "sha256", "read_id"} & result.keys())
            encoded = json.dumps(result, ensure_ascii=False)
            self.assertNotIn("Another", encoded)
            self.assertNotIn(secret, encoded)
            self.assertNotIn("[REDACTED]", encoded)
            self.assertLessEqual(len(encoded.encode()), 256)
        self.approve.assert_not_called()

    def test_output_cap_reports_incomplete_symbol_and_continues_with_normal_ranges(self):
        source = "class Service:\n    def run(self):\n" + "        value = '中🙂'\n" * 80 + "        return value\n"
        (self.root / "source.py").write_bytes(source.encode())
        with closing(Tools(replace(self.config, max_output=256), self.approve)) as tools:
            result = tools.execute("read_file", {"path": "source.py", "symbol": "Service.run"})
            self.assertFalse(result["symbol_complete"])
            self.assertLess(result["end_line"], result["symbol_end_line"])
            self.assertIn("read_id", result)
            self.assertEqual(result["next_offset"], result["end_line"] + 1)
            next_page = tools.execute("read_file", {"path": "source.py", "offset": result["next_offset"], "limit": 2})
            self.assertNotIn("error", next_page)
            self.assertIn("value =", next_page["content"])
        (self.root / "source.py").write_text("def long(value='" + "x" * 1000 + "'):\n    pass\n")
        with closing(Tools(replace(self.config, max_output=256), self.approve)) as tools:
            result = tools.execute("read_file", {"path": "source.py", "symbol": "long"})
        self.assertTrue(result["line_truncated"])
        self.assertFalse(result["symbol_complete"])
        self.assertNotIn("read_id", result)

    def test_parse_and_read_use_one_snapshot_and_stale_revision_cannot_be_edited(self):
        original = b"class Service:\n    def run(self):\n        return 'old'\n"
        changed = original.replace(b"old", b"new")
        path = self.root / "source.py"
        path.write_bytes(original)
        parse = self.tools.index.symbols
        def mutate(*args, **kwargs):
            result = parse(*args, **kwargs)
            path.write_bytes(changed)
            return result
        with patch.object(self.tools.index, "symbols", side_effect=mutate):
            result = self.read()
        self.assertIn("'old'", result["content"])
        self.assertEqual(result["sha256"], hashlib.sha256(original).hexdigest())
        edit = self.tools.execute("edit_lines", {"path": "source.py", "read_id": result["read_id"],
            "edits": [{"start_line": 3, "end_line": 3, "new": "        return 'unsafe'\n"}]})
        self.assertIn("error", edit)
        self.assertEqual(path.read_bytes(), changed)
        self.approve.assert_not_called()

    def test_privacy_is_rechecked_after_cache_hits_and_known_credentials_hide_revision(self):
        source = "class Service:\n    def run(self):\n        return 'ordinary'\n"
        path = self.root / "source.py"
        path.write_text(source)
        self.assertTrue(self.read()["symbol_complete"])
        for suffix in ("\0", "\udcff", "\n# sk-" + "a" * 32):
            path.write_bytes(source.encode() + suffix.encode("utf-8", errors="surrogateescape"))
            result = self.read()
            self.assertIn("error", result)
            self.assertNotIn("content", result)
            self.assertNotIn("sha256", result)
        secret = "configured-private-value"
        path.write_text(source + "# " + secret)
        with closing(Tools(replace(self.config, api_key=secret), self.approve)) as tools:
            result = tools.execute("read_file", {"path": "source.py", "symbol": "Service.run"})
        self.assertNotIn("sha256", result)
        self.assertNotIn("read_id", result)
        self.assertNotIn(secret, json.dumps(result))

    def test_invalid_modes_disabled_reads_and_privacy_paths_fail_before_parsing(self):
        source = "class Service:\n    def run(self): pass\n"
        (self.root / "source.py").write_text(source)
        with patch.object(self.tools.index, "symbols", side_effect=AssertionError("must not parse")):
            for arguments in ({"symbol": None}, {"symbol": ""}, {"symbol": "中" * 400}, {"symbol": "a\n"},
                              {"symbol": "Service.run", "offset": -2}, {"symbol": "Service.run", "limit": 0},
                              {"symbol": "Service.run", "cursor": "start"}):
                result = self.tools.execute("read_file", {"path": "source.py", **arguments})
                self.assertIn("error", result)
            for path in ("../source.py", ".env", ".git/config"):
                self.assertIn("error", self.read(path))
        with closing(Tools(replace(self.config, disabled_tools=("read_file",)), self.approve)) as tools:
            self.assertIn("error", tools.execute("read_file", {"path": "source.py", "symbol": "Service.run"}))
        with closing(Tools(replace(self.config, read_only=True), self.approve)) as tools:
            self.assertTrue(tools.execute("read_file", {"path": "source.py", "symbol": "Service.run"})["symbol_complete"])
        self.approve.assert_not_called()

    def test_parse_limits_unsupported_files_syntax_errors_and_cancellation(self):
        (self.root / "source.txt").write_text("ordinary text")
        self.assertIn("error", self.read("source.txt"))
        (self.root / "source.py").write_bytes(b"#" + b" " * MAX_FILE)
        self.assertIn("512 KiB", self.read()["error"])
        (self.root / "source.py").write_text("def broken(:\n")
        self.assertIn("parsed", self.read()["error"])
        (self.root / "source.py").write_text("class Service:\n    def run(self): pass\n")
        with patch.object(self.tools.index, "symbols", side_effect=IndexUnavailable("fixture")):
            self.assertIn("resource limit", self.read()["error"])
        self.cancel.set()
        with self.assertRaises(KeyboardInterrupt):
            self.read()

    def test_span_cache_is_detached_metadata_and_ordinary_map_shape_stays_unchanged(self):
        source = "class Service:\n    def run(self):\n        return 'body-never-in-cache'\n"
        index = SymbolIndex()
        first = index.symbols(source, "python", spans=True)
        first[0]["end_line"] = 99999
        again = index.symbols(source, "python", spans=True)
        self.assertEqual(again[0]["end_line"], 3)
        ordinary = index.symbols(source, "python")
        self.assertTrue(all(set(item) == {"name", "line", "kind"} for item in ordinary))
        self.assertNotIn("body-never-in-cache", repr(index.entries))

    def test_actual_http_named_read_to_fresh_edit_approval_and_independent_fixed_checks(self):
        (self.root / "source.py").write_bytes(("# unrelated padding\n" * 100 +
            "class Service:\n    def run(self):\n        return 2\n\ndef unrelated(): return -1\n").encode())
        checker = self.parent / "acceptance.py"
        checker.write_text("import runpy\nassert runpy.run_path('source.py')['Service']().run() == 4\n")
        captured = []
        def edit(request):
            result = json.loads(next(message["content"] for message in request["messages"]
                                     if message.get("tool_call_id") == "named"))
            self.assertTrue(result["symbol_complete"])
            return call("edit", "edit_lines", {"path": "source.py", "read_id": result["read_id"],
                "edits": [{"start_line": result["symbol_end_line"], "end_line": result["symbol_end_line"], "new": "        return 4\n"}]})
        messages = [call("named", "read_file", {"path": "source.py", "symbol": "Service.run"}), edit,
                    {"role": "assistant", "content": "Complete"}]
        with replies(messages, captured) as url:
            config = replace(self.config, base_url=url, proxy="direct", max_steps=3, timeout=10,
                             checks=((sys.executable, "-I", "-B", str(checker)),), check_after_edit=True)
            with closing(Tools(config, self.approve)) as tools:
                history, complete = Agent(config, Provider(config), tools, lambda _: None).run("Make Service.run return 4")
        self.assertTrue(complete)
        self.assertEqual(len(captured), 3)
        self.assertEqual(self.approve.call_count, 3, "one edit plus independent checkpoint and final commands")
        self.assertEqual(validate_history(history), history)
        self.assertIn(b"return 4", (self.root / "source.py").read_bytes())
        read_schema = next(tool for tool in captured[0][0]["tools"] if tool["function"]["name"] == "read_file")
        self.assertIn("symbol", read_schema["function"]["parameters"]["properties"])


if __name__ == "__main__":
    unittest.main()
