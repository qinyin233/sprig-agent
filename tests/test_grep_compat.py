"""Read-only compatibility at the tool boundary, without unscoped fallbacks."""
from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.exploration import _read
from sprig_agent.provider import Provider
from sprig_agent.revisions import recent_visible_reads
from sprig_agent.search import FileGlob
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


class SearchCompatibility(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.config = Config(self.root, "test", api_key="test-search-only")
        self.tools = self.enterContext(closing(Tools(self.config, self.fail)))
        for name in ("src/a.ts", "src/b.tsx", "src/sub/c.js", "src/sub/c.json", "test/a.ts", "src/.env"):
            self.write(name)
        self.write("src/ignore.ts")
        self.write(".sprigignore", "src/ignore.ts\n")

    def write(self, name, data="MARK\nmark\nmark\n"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode())

    def grep(self, **options):
        return self.tools.execute("grep", {"pattern": "mark", **options})

    def test_opencode_filter_and_case_flag_keep_scope_private_and_arguments_intact(self):
        args = {"path": "src", "include": "*.{ts,tsx}", "caseSensitive": False, "pattern": "mark"}
        original = args.copy()
        row = self.tools.execute("grep", args)
        self.assertEqual(args, original)
        self.assertEqual(row, self.grep(path="src", glob="*.{ts,tsx}", ignore_case=True))
        self.assertEqual({item["path"] for item in row["matches"]}, {"src/a.ts", "src/b.tsx"})
        self.assertEqual(len(row["matches"]), 6)
        self.assertEqual(len(self.grep(path="src", include="*.ts", caseSensitive=True)["matches"]), 2)

    def test_gemini_fields_preserve_per_file_and_total_limits_and_names_only(self):
        args = {"dir_path": "src", "include_pattern": "*.{ts,tsx,js}", "total_max_matches": 2}
        result = self.grep(**args, max_matches_per_file=1, names_only=False)
        self.assertEqual(len(result["matches"]), 2)
        self.assertEqual(len({m["path"] for m in result["matches"]}), 2)
        files = self.grep(**args, names_only=True)
        self.assertEqual(len(files["files"]), 2)
        self.assertTrue(all(f["path"].startswith("src/") for f in files["files"]))
        self.assertNotIn("matches", files)
        self.assertNotIn("match_reads", files)

    def test_only_unambiguous_boolean_and_limit_fields_are_translated(self):
        row = self.grep(path="src", **{"-i": True, "-n": True, "-C": 1, "head_limit": 1})
        self.assertEqual(row, self.grep(path="src", ignore_case=True, context=1, limit=1))
        self.assertIn("matches", row)
        self.assertEqual(self.grep(output_mode="files_with_matches"), self.grep(output_mode="files"))
        self.assertEqual(self.grep(pattern="m.rk", regex=False, case_sensitive=False),
                         self.grep(pattern="m.rk", literal=True, ignore_case=True))
        self.assertEqual(self.grep(line_numbers=True, context_lines=1), self.grep(context=1))

    def test_conflicts_invalid_flags_and_unknown_exclusions_never_open_files(self):
        with patch.object(self.tools, "search", side_effect=AssertionError("must reject before search")):
            for options in (
                {"dir_path": "src", "path": "src"}, {"include": "*.js", "glob": "*.js"},
                {"include": "*.js", "include_pattern": "*.js"}, {"case_sensitive": 0},
                {"caseSensitive": False, "ignore_case": True}, {"-i": 1}, {"-n": False},
                {"line_numbers": 1}, {"names_only": []}, {"regex": False, "literal": True},
                {"line_numbers": True, "names_only": True}, {"context": 1, "-C": 1},
                {"context_lines": 3, "-C": 3}, {"max_matches_per_file": 1, "matches_per_file": 2},
                {"limit": 1, "head_limit": 2}, {"names_only": False, "output_mode": "count"},
                {"-A": 4, "context": 1}, {"before_context": 2, "-B": 1}, {"-A": True},
                {"exclude_pattern": "PRIVATE"}, {"unknown_PRIVATE": "PRIVATE"},
            ):
                with self.subTest(fields=tuple(options)):
                    result = self.grep(**options)
                    self.assertEqual(result["argument_issue"], "fields")
                    self.assertNotIn("PRIVATE", json.dumps(result))
                    self.assertLessEqual(len(json.dumps(result).encode()), 256)

    def test_aliases_do_not_relax_integer_bounds_or_disabled_tools(self):
        for options in ({"total_max_matches": 0}, {"head_limit": True}, {"max_matches_per_file": 1001},
                        {"context_lines": -1}, {"dir_path": ".."}, {"dir_path": "src/.env"},
                        {"include": ""}, {"include_pattern": "../*.ts"}):
            with self.subTest(fields=tuple(options)):
                self.assertIn("error", self.grep(**options))
        for disabled in ("grep", "search"):
            with closing(Tools(replace(self.config, disabled_tools=(disabled,)), self.fail)) as tools:
                self.assertIn("disabled", tools.execute("grep", {"pattern": "mark", "include": "*.ts"})["error"])

    def test_directory_alias_cannot_escape_a_child_investigation(self):
        args = {"pattern": "mark", "dir_path": "src/sub", "include_pattern": "*.js"}
        result = _read(self.tools, ("src",), "grep", args)
        self.assertEqual({m["path"] for m in result["matches"]}, {"src/sub/c.js"})
        self.assertNotIn("match_reads", result)
        with patch.object(self.tools, "execute", side_effect=AssertionError("no child dispatch")):
            for extra in ({"dir_path": "test"}, {"path": "src", "dir_path": "test"}):
                self.assertIn("error", _read(self.tools, ("src",), "grep", {**args, **extra}))

    def test_one_sided_context_never_returns_lines_from_the_other_side(self):
        self.write("edges.py", "before\rmark\rfirst\r\nsecond\nmark\nend")
        after = self.grep(path="edges.py", **{"-A": 2})
        self.assertEqual([(m["before"], m["after"]) for m in after["matches"]],
                         [([], ["first", "second"]), ([], ["end"])])
        before = self.grep(path="edges.py", before_context=2)
        self.assertEqual([(m["before"], m["after"]) for m in before["matches"]],
                         [(["before"], []), (["first", "second"], [])])
        self.assertEqual(self.grep(path="edges.py", **{"-B": 1, "-A": 1}), self.grep(path="edges.py", context=1))
        for options in ({"-B": -1}, {"-A": 51}, {"after_context": "1"}, {"-A": 1, "output_mode": "files"},
                        {"context": [1, 2]}, {"before_context": 2, "context_lines": 1}):
            self.assertIn("error", self.grep(path="edges.py", **options))

    def test_read_cursor_binds_both_sides_even_with_different_spellings(self):
        self.write("page.txt", "first\nmark\nnext\nlast\nmark\ntail\n")
        base = {"path": "page.txt", "output_mode": "read", "limit": 1}
        first = self.grep(**base, **{"-B": 1})
        self.assertIn("first", first["content"])
        self.assertNotIn("next", first["content"])
        self.assertIn("error", self.grep(**base, cursor=first["next_cursor"], after_context=1))
        last = self.grep(**base, cursor=first["next_cursor"], before_context=1)
        self.assertIn("last", last["content"])
        self.assertNotIn("tail", last["content"])

    def test_deduplication_and_windows_cover_only_the_requested_union(self):
        self.write("edges.py", "hidden1\nleft\nmark1\nmark2\nright\nend\nhidden2\n")
        args = {"pattern": "^mark", "path": "edges.py", "before_context": 1, "after_context": 2}
        with closing(Tools(replace(self.config, deduplicate_reads=True), self.fail)) as tools:
            result = tools.execute("grep", args)
        self.assertEqual(result["shared_context"], {"before": 1, "after": 2})
        parts = [s for m in result["matches"] for s in (*m["before"], m["text"], *m["after"])]
        self.assertEqual(parts, ["left", "mark1", "mark2", "right", "end"])
        row = self.grep(**args, output_mode="windows", matches_per_file=2)
        page, = row["files"]
        self.assertNotIn("hidden", page["content"])
        for word in parts:
            self.assertIn(word, page["content"])

    def test_filename_alternatives_scan_once_and_configuration_globs_keep_their_original_meaning(self):
        result = self.tools.execute("glob", {"pattern": "{src,test}/**/*.{ts,tsx,ts}"})
        self.assertEqual(result["files"], ["src/a.ts", "src/b.tsx", "test/a.ts"])
        self.assertFalse(result["truncated"])
        self.assertNotIn("match_reads", result)
        self.assertFalse(FileGlob("*.{ts,tsx}").matches(("view.ts",)))
        self.assertTrue(FileGlob("*.{ts,tsx}").matches(("view.{ts,tsx}",)))
        self.assertEqual(self.grep(glob="{src,test}/**/*.{js,js}")["files_read"], 1)

    def test_glob_literals_classes_emoji_and_overlapping_branches(self):
        for name in ("src/{id}.ts", "src/a,b.ts", "src/🌳.ts"):
            self.write(name)
        for pattern, files in (("{id}.ts", ["src/{id}.ts"]), ("[{]id[}].ts", ["src/{id}.ts"]),
                               ("{a[,]b,🌳}.ts", ["src/a,b.ts", "src/🌳.ts"])):
            result = self.tools.execute("glob", {"path": "src", "pattern": pattern})
            self.assertEqual(result["files"], files)
        row = self.grep(path="src", glob="{*,a}.ts", output_mode="files")
        self.assertEqual(len(row["files"]), len({f["path"] for f in row["files"]}))
        self.assertEqual(len(row["files"]), 4)

    def test_malformed_or_explosive_choices_fail_before_any_traversal(self):
        with patch.object(self.tools, "_directory", side_effect=AssertionError("invalid pattern scanned")):
            for pattern in ("{a,b}" * 5, "{src,..}/*.py", "{a,,b}", "{{a,b},c}", "{a/b,c}",
                            "{a,b", "{a,!b}", "{a,C:}/*.py", "{a,}", "{a,b}" + "x" * 252):
                with self.subTest(pattern=pattern):
                    self.assertIn("error", self.tools.execute("glob", {"pattern": pattern}))
                    self.assertIn("error", self.grep(include=pattern))

    def test_native_protocols_keep_aliased_scope_while_issuing_current_read_ids(self):
        for protocol, stream in product(("chat_completions", "responses", "messages"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                captured = []
                calls = [("scan", "grep", {"pattern": "MARK", "dir_path": "src", "include_pattern": "*.ts",
                                             "output_mode": "windows", "total_max_matches": 2})]

                def finish(payload):
                    ids = [(item.get("path"), item["read_id"]) for item in values(payload)
                           if isinstance(item.get("read_id"), str)]
                    self.assertTrue(ids)
                    self.assertEqual({path for path, _ in ids}, {"src/a.ts"})
                    return answer(protocol, stream, text="done")

                with backend(protocol, [answer(protocol, stream, calls=calls), finish], captured, stream=stream) as url:
                    config = replace(self.config, base_url=url, wire_api=protocol, proxy="direct", stream=stream,
                                     max_steps=2, max_context_bytes=32768)
                    with closing(Tools(config, self.fail)) as tools:
                        history, done = Agent(config, Provider(config), tools, lambda x: None).run("Locate MARK")
                        self.assertTrue(done)
                        self.assertEqual([p for p, _, _ in recent_visible_reads(history, lambda: None)], ["src/a.ts"])
                        result = next(r for r in history if r.get("tool_call_id") == "scan")
                        result["content"] = result["content"].replace("src/a.ts", "test/a.ts")
                        self.assertEqual(list(recent_visible_reads(history, lambda: None)), [])
