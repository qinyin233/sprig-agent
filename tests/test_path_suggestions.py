"""A missed path is a discovery error, never a substitute read or an edit."""

from contextlib import closing, contextmanager
from dataclasses import replace
from itertools import product
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unicodedata
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.exploration import _ScopedTools, _read
from sprig_agent.filesystem import Directory
from sprig_agent.provider import Provider
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


class PathSuggestionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "workspace"
        self.root.mkdir()
        self.config = Config(self.root, "fixture", read_only=True)

    def write(self, path):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"private body\n")
        return target

    def test_only_existing_targets_are_suggested_without_reading_or_granting_versions(self):
        self.write("src/worker.py")
        self.write("src/worker.ts")
        self.write("src/workers.pyc")
        self.write("src/模块/组件.py")
        self.write("src/café.py")
        self.write("src/team/other.py")
        self.write("src/teams/run.py")
        cases = {
            "src/wroker.py": "src/worker.py",
            "src/worker": "src/worker.py",
            "src/cafe\u0301.ts": "src/café.py",
            "src/模塊/组件.py": "src/模块/组件.py",
            "src/teamz/run.py": "src/teams/run.py",
            "teams/run.py": "src/teams/run.py",
        }
        with closing(Tools(self.config, self.fail)) as tools:
            for path, expected in cases.items():
                with self.subTest(path=path):
                    result = tools.execute("read_file", {"path": path})
                    self.assertEqual(result["error"], "Workspace path not found.")
                    self.assertEqual(unicodedata.normalize("NFC", result["suggested_paths"][0]), expected)
                    self.assertLessEqual(len(result["suggested_paths"]), 3)
                    self.assertNotIn("private body", json.dumps(result))
                    self.assertNotIn("read_id", result)
                    self.assertFalse(tools.read_versions.snapshot())
            self.assertNotIn("suggested_paths", tools.execute("read_file", {"path": "src/teamz/no.py"}))

    def test_wrong_scope_reports_a_full_path_inside_the_approved_investigation_only(self):
        self.write("src/pkg/fix.py")
        self.write("pkg/fix.py")
        with closing(Tools(self.config, self.fail)) as parent, parent._directory(("src",)) as directory:
            with closing(_ScopedTools(self.config, parent, ("src",), directory, None)) as child:
                result = _read(child, ("src",), "read_file", {"path": "src/pgg/fix.py"})
                self.assertEqual(result["suggested_directory"], "src")
                self.assertEqual(result["suggested_paths"], ["src/pkg/fix.py"])

    def test_all_source_tools_return_only_paths_usable_by_the_failed_tool(self):
        self.write("src/worker.py")
        self.write("src/worker/readme")
        params = {"read_file": {}, "grep": {"pattern": "private"}, "search": {"query": "private"},
                  "list_files": {}, "glob": {"pattern": "**/*"}, "project_map": {}}
        with closing(Tools(self.config, self.fail)) as tools:
            for name, args in params.items():
                with self.subTest(name=name):
                    result = tools.execute(name, {"path": "src/workers", **args})
                    paths = result["suggested_paths"]
                    if name == "read_file":
                        self.assertEqual(paths, ["src/worker.py"])
                    elif name in {"list_files", "glob"}:
                        self.assertEqual(paths, ["src/worker"])
                    else:
                        self.assertIn("src/worker", paths)
                    self.assertIn("error", result)
                    self.assertNotIn("read_id", result)

    def test_private_entries_do_not_appear_and_suggestions_never_open_file_bodies(self):
        secret = "fixture-sensitive-tag"
        for suffix in ("py", "key", "conf", "ts", secret, "sk-" + "A" * 32):
            self.write("module." + suffix)
        self.write(".module.py")
        self.write("module.env/child.py")
        self.write(".sprigignore").write_bytes(b"module.env/\n")
        cfg = replace(self.config, api_key=secret, config_path=self.root / "module.conf",
                      excluded_paths=("module.ts",))
        opened = []
        original = Directory.open_read

        def observe(directory, name, **options):
            opened.append(name)
            return original(directory, name, **options)

        with closing(Tools(cfg, self.fail)) as tools, patch.object(Directory, "open_read", observe):
            row = tools.execute("read_file", {"path": "module"})
            self.assertEqual(row["suggested_paths"], ["module.py"])
            self.assertFalse(set(opened) - {"module", ".sprigignore"})
            self.assertNotIn(secret, json.dumps(row))
            self.assertEqual(set(tools.execute("read_file", {"path": "module.env/child.py"})), {"error"})

    def test_linked_directories_are_neither_followed_nor_returned(self):
        external = self.root.parent / "outside"
        external.mkdir()
        (external / "worker.py").write_bytes(b"outside")
        link = self.root / "points"
        if os.name == "nt":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(external)],
                           check=True, capture_output=True)
        else:
            link.symlink_to(external, target_is_directory=True)
            (self.root / "worker.py").symlink_to(external / "worker.py")
            os.mkfifo(self.root / "pipe")
        try:
            with closing(Tools(self.config, self.fail)) as tools:
                self.assertNotIn("suggested_paths", tools.execute("list_files", {"path": "point"}))
                for path in ("point/worker.py", "workers.py", "pipes"):
                    self.assertNotIn("suggested_paths", tools.execute("read_file", {"path": path}))
        finally:
            if os.name == "nt":
                link.rmdir()  # Only the test junction.

    def test_no_enumeration_for_disabled_listing_or_mutations_or_commands(self):
        self.write("src/worker.py")
        with patch.object(Directory, "scandir", side_effect=AssertionError("unexpected listing")):
            with closing(Tools(replace(self.config, disabled_tools=("list_files",)), self.fail)) as tools:
                row = tools.execute("read_file", {"path": "src/workers.py"})
                self.assertEqual(row, {"error": "Workspace path not found.", "suggested_directory": "src"})
            with closing(Tools(replace(self.config, read_only=False), self.fail)) as tools:
                for name, args in [("edit_file", {"old": "x", "new": "y", "path": "srr/worker.py"}),
                                   ("run", {"argv": [sys.executable, "-V"], "cwd": "srr"}),
                                   ("read_file", {"path": "../outside"})]:
                    result = tools.execute(name, args)
                    self.assertIn("error", result)
                    self.assertNotIn("suggested_paths", result)

    def test_discovery_limits_cancellation_and_ignore_change_during_probe(self):
        from sprig_agent import path_suggestions

        self.write("src/worker.py")
        cancel = threading.Event()
        with closing(Tools(self.config, self.fail, cancel_event=cancel)) as tools:
            def lookup():
                return tools.execute("read_file", {"path": "src/workers.py"})

            with patch.object(path_suggestions, "MAX_ENTRIES", 0):
                self.assertNotIn("suggested_paths", lookup())
            with patch.object(path_suggestions, "MAX_SECONDS", 0):
                self.assertNotIn("suggested_paths", lookup())
            original = Directory.stat

            def revoke(directory, name):
                info = original(directory, name)
                (self.root / ".sprigignore").write_bytes(b"src/worker.py\n")
                return info

            with patch.object(Directory, "stat", revoke):
                self.assertNotIn("suggested_paths", lookup())
            self.assertTrue((self.root / ".sprigignore").exists())
            self.assertIn("error", tools.execute("read_file", {"path": "src/worker.py"}))

            @contextmanager
            def cancelled(directory):
                cancel.set()
                yield iter(())

            with patch.object(Directory, "scandir", cancelled), self.assertRaises(KeyboardInterrupt):
                lookup()

    def test_escaped_wire_and_tool_output_limits_keep_whole_paths_only(self):
        for suffix in ("py", "js", "ts", "rs"):
            self.write("项目/" + "源" * 15 + "." + suffix)
        args = {"path": "项目/" + "源" * 15}
        with closing(Tools(self.config, self.fail)) as tools:
            full = tools.execute("read_file", args)
            self.assertEqual(len(full["suggested_paths"]), 3)
            for size in (1, 2):
                row = {**full, "suggested_paths": full["suggested_paths"][:size]}
                cap = tools._result_wire_size(row)
                with tools.limit_page("read_file", cap):
                    self.assertEqual(tools.execute("read_file", args), row)
                with tools.limit_page("read_file", cap - 1):
                    less = tools.execute("read_file", args)
                    self.assertLessEqual(tools._result_wire_size(less), cap - 1)
                    self.assertLess(len(less.get("suggested_paths", [])), size)
            with tools.limit_page("read_file", 64):
                self.assertEqual(set(tools.execute("read_file", args)), {"error"})
        with closing(Tools(replace(self.config, max_output=256), self.fail)) as tools:
            small = tools.execute("read_file", args)
            self.assertLessEqual(len(json.dumps(small, ensure_ascii=False).encode()), 256)
            self.assertLess(len(small.get("suggested_paths", [])), 3)

    def test_three_requests_allow_a_corrected_read_then_approved_edit_and_acceptance(self):
        target = self.write("src/worker.py")
        check = (sys.executable, "-I", "-B", "-c",
                 "from pathlib import Path; assert Path('src/worker.py').read_bytes()==b'answer = 42\\n'")
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                target.write_bytes(b"answer = 41\n")
                requests, emitted = [], []
                approve = Mock(side_effect=[True, True])

                def retry(data):
                    row = next(item for item in values(data) if "suggested_directory" in item)
                    if "suggested_paths" not in row:
                        return answer(protocol, stream, calls=[
                            ("list", "list_files", {"path": row["suggested_directory"]})])
                    return answer(protocol, stream, calls=[
                        ("retry", "read_file", {"path": row["suggested_paths"][0], "limit": 1})])

                def edit(data):
                    for row in values(data):
                        if "entries" in row:
                            path = "src/" + row["entries"][0]["name"]
                            return answer(protocol, stream, calls=[("retry", "read_file", {"path": path})])
                        if "read_id" in row and "answer = 41" in row.get("content", ""):
                            return answer(protocol, stream, calls=[("edit", "edit_lines", {
                                "path": row["path"], "read_id": row["read_id"], "edits": [
                                    {"start_line": 1, "end_line": 1, "lines": ["answer = 42"]}]})])
                    return answer(protocol, stream, text="Could not locate source.")

                miss = answer(protocol, stream, calls=[("miss", "read_file", {"path": "src/workers.py"})])
                with backend(protocol, [miss, retry, edit], requests, stream=stream) as url:
                    config = Config(self.root, "fixture", base_url=url, proxy="direct", wire_api=protocol,
                                    stream=stream, max_context_bytes=16384, max_steps=3, checks=(check,))
                    with closing(Tools(config, approve)) as tools:
                        history, done = Agent(config, Provider(config), tools, emitted.append).run("Fix the worker")
                self.assertTrue(done)
                self.assertEqual(len(requests), 3)
                self.assertTrue(all(row["bytes"] <= config.max_context_bytes for row in requests))
                self.assertEqual(approve.call_count, 2)
                self.assertIn('[path suggestions] ["src/worker.py"]', emitted)
                self.assertEqual(target.read_bytes(), b"answer = 42\n")
                self.assertEqual(history[-2]["sprig_check"], "acceptance")
