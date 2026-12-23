"""Exercise late directory guidance in the actual next HTTP request."""

from contextlib import closing
from dataclasses import replace
import hashlib
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.instructions import InstructionError
from sprig_agent.provider import Provider, ProviderError
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


APIS = ("chat_completions", "messages", "responses")


class ScopedReadBudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cfg = Config(self.root, "fixture", proxy="direct", max_steps=2, max_context_bytes=16384)
        self.reject = Mock(side_effect=AssertionError("unexpected approval"))
        self.lib = self.root / "lib"
        self.lib.mkdir()
        self.rules = self.lib / "AGENTS.md"
        self.rules.write_bytes(b"LIB_RULE\n" + b"r" * 3850)
        self.first = self.root / "first.py"
        self.first.write_bytes(("BIG_FIRST = 1\r\n" + '# 零 "chunk"\r\n' * 1500).encode())
        for i in range(3):
            header = "def load(x):\n    return x + 1\n" if not i else "from .a0 import load\n"
            call = 'v = load("' + "数据" * 40 + '")\n'
            (self.lib / f"a{i}.py").write_bytes((header + call * 40).encode())

    def test_source_modes_measure_nested_guidance_and_only_issue_visible_versions(self):
        cases = [
            ("grep", {"path": "lib/a0.py", "pattern": "load", "output_mode": "read"}),
            ("grep", {"path": "lib", "pattern": "load", "output_mode": "windows", "limit": 3, "matches_per_file": 8}),
            ("grep", {"path": "lib", "pattern": "load", "output_mode": "symbols", "limit": 3, "matches_per_file": 8}),
            ("grep", {"path": "lib", "pattern": "load", "matches_per_file": 5}),
            ("project_map", {"path": "lib", "query": "load", "include_calls": True, "include_source": True}),
        ]
        for api, stream in product(APIS, (False, True)):
            captured, replies = [], []
            for name, args in cases:
                replies.extend([answer(api, stream, calls=[("find", name, args)]), answer(api, stream, text="Done")])
            with backend(api, replies, captured, stream=stream) as url:
                cfg = replace(self.cfg, wire_api=api, stream=stream, base_url=url)
                for name, args in cases:
                    with self.subTest(api=api, stream=stream, name=name, mode=args.get("output_mode")):
                        with closing(Tools(cfg, self.reject)) as tools:
                            history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Inspect source")
                            self.assertTrue(done)
                            self.assertNotIn("LIB_RULE", json.dumps(captured[-2]["body"]))
                            body = captured[-1]["body"]
                            self.assertIn("LIB_RULE", json.dumps(body))
                            self.assertLessEqual(captured[-1]["bytes"], cfg.max_context_bytes)
                            result = json.loads(history[-2]["content"])
                            self.assertIn(result, list(values(body)))
                            visible = {row["read_id"]: row for row in values(result) if "read_id" in row}
                            self.assertEqual(set(visible), set(dict(tools.read_versions.snapshot())))
                            for identity, row in visible.items():
                                path = Path(row["path"])
                                digest = hashlib.sha256((self.root / path).read_bytes()).hexdigest()
                                self.assertEqual(tools.read_versions.resolve(identity, path.parts), digest)
                            if name == "project_map":
                                self.assertTrue(result["source_limited"])
                                self.assertIn("1: def load(x):", result["files"][0]["content"])
                            elif args.get("output_mode") in ("windows", "symbols"):
                                self.assertEqual(len(visible), 3)
                                self.assertTrue(all(row["range_complete"] and row["next_cursor"]
                                                    for row in result["files"]))
                                if args["output_mode"] == "symbols":
                                    found = next(row for row in result["files"] if row["path"] == "lib/a0.py")
                                    self.assertTrue(found["hits"][0]["symbol_complete"])
                                    self.assertIn("2:     return x + 1", found["content"])
                            elif args.get("output_mode") == "read":
                                self.assertTrue(result["range_complete"] and result["next_cursor"])
                                self.assertIn("1: def load(x):", result["content"])
                            else:
                                self.assertTrue(result["truncated"] and result["matches"])
                                paths = {row["path"] for row in result["matches"]}
                                self.assertTrue(all(row["path"] in paths for row in visible.values()))
            self.assertEqual(len(captured), len(cases) * 2)
        self.reject.assert_not_called()

    def test_big_first_read_leaves_room_for_the_later_explicit_directory(self):
        self.rules.write_bytes(b"LIB_RULE\n" + b"r" * 4700)
        for api, stream in product(APIS, (False, True)):
            with self.subTest(api=api, stream=stream):
                captured = []
                calls = [("first", "read_file", {"path": "first.py"}),
                         ("find", "grep", {"path": "lib", "pattern": "load", "output_mode": "windows",
                                           "matches_per_file": 6})]
                replies = [answer(api, stream, calls=calls), answer(api, stream, text="Done")]
                with backend(api, replies, captured, stream=stream) as url:
                    cfg = replace(self.cfg, wire_api=api, stream=stream, base_url=url)
                    with closing(Tools(cfg, self.reject)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Inspect source")
                self.assertTrue(done)
                first, search = [json.loads(row["content"]) for row in history if row["role"] == "tool"]
                self.assertTrue(first["content"].startswith("BIG_FIRST = 1\r\n"))
                self.assertTrue(first["read_id"] and first["next_offset"])
                self.assertTrue(any(row.get("read_id") for row in search["files"]))
                self.assertEqual(len(captured), 2)
                self.assertIn("LIB_RULE", json.dumps(captured[1]["body"]))
                self.assertLessEqual(captured[1]["bytes"], cfg.max_context_bytes)

    def test_preview_is_local_only_and_cannot_authorize_edits(self):
        with closing(Tools(self.cfg, self.reject)) as tools:
            ins = tools.instructions
            ins.mark_served(ins.context())
            requests = [("read_file", {"path": "lib/a0.py"}, None)]
            pending = ins.context(upcoming=tools.upcoming_read_scopes(requests))
            self.assertIn("LIB_RULE", pending[0]["content"])
            self.assertEqual(ins.context(), [])
            self.assertEqual(ins.scopes, {()})
            self.assertEqual(ins.served, {})
            with ins.model_action():
                refused = tools.execute("edit_file", {"path": "lib/a0.py", "old": "x + 1", "new": "x + 2"})
            self.assertIn("instructions are new or changed", refused["error"])
            self.assertIn(b"x + 1", (self.lib / "a0.py").read_bytes())
            self.assertEqual(ins.served, {})
            self.reject.assert_not_called()

    def test_preview_never_crosses_an_action_or_looks_up_excluded_or_disabled_sources(self):
        with closing(Tools(self.cfg, self.reject)) as tools:
            def preview(*requests):
                return tools.instructions.context(upcoming=tools.upcoming_read_scopes(requests))

            future = ("read_file", {"path": "lib/a0.py"}, None)
            symbols = ("grep", {"path": "lib", "output_mode": "symbols"}, None)
            self.assertEqual([item["path"] for item in preview(symbols)], ["lib/AGENTS.md"])
            self.assertEqual(tools.instructions.scopes, {()})
            with patch.object(tools.instructions, "read", wraps=tools.instructions.read) as read:
                self.assertFalse(preview(("run", {"argv": ["x"]}, None), future))
                self.assertFalse(preview(("read_file", {"path": "first.py", "image": True}, None), future))
                self.assertFalse(preview(("grep", {"path": "lib", "output_mode": "files"}, None)))
                self.assertFalse(preview(("project_map", {"path": "lib", "query": "load"}, None)))
                self.assertFalse(preview(("read_file", {"path": "lib/missing.py"}, None)))
                self.assertFalse(preview(("read_file", {"path": "lib/../first.py"}, None)))
                tools.config = replace(self.cfg, disabled_tools=("project_map",))
                self.assertFalse(preview(symbols))
                tools.config = replace(self.cfg, disabled_tools=("read_file",))
                self.assertFalse(preview(future))
                tools.config = self.cfg
                ignore = self.root / ".sprigignore"
                ignore.write_bytes(b"lib/\n")
                self.assertFalse(preview(future))
                self.assertEqual({call.args[0] for call in read.call_args_list}, {"AGENTS.md"})
            ignore.unlink()
            self.rules.write_bytes(b"\xffINVALID")
            self.assertFalse(preview(future))
            tools.instructions.register(("lib",))
            with self.assertRaises(InstructionError):
                tools.instructions.context()

    def test_no_match_does_not_send_or_persist_the_previewed_rule(self):
        self.rules.write_bytes(b"LIB_RULE\n" + b"r" * 11500)
        calls = [("first", "read_file", {"path": "first.py"}),
                 ("find", "grep", {"path": "lib", "pattern": "NEVER_HERE", "output_mode": "windows"})]
        captured = []
        api = "responses"
        with backend(api, [answer(api, True, calls=calls), answer(api, True, text="Done")], captured, stream=True) as url:
            cfg = replace(self.cfg, base_url=url, wire_api=api, stream=True)
            with closing(Tools(cfg, self.reject)) as tools:
                history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Inspect")
                self.assertEqual(tools.instructions.scopes, {()})
        self.assertTrue(done)
        self.assertNotIn("LIB_RULE", json.dumps(history))
        self.assertNotIn("LIB_RULE", json.dumps(captured))
        self.assertTrue(json.loads(history[-3]["content"])["content"].startswith("BIG_FIRST = 1"))
        self.assertEqual(json.loads(history[-2]["content"])["files"], [])

    def test_required_rules_that_cannot_fit_stop_before_the_next_http_request(self):
        self.rules.write_bytes(b"LIB_RULE " + b"x" * 12000)
        captured = []
        api = "chat_completions"
        call = ("find", "grep", {"path": "lib/a0.py", "pattern": "load", "output_mode": "read"})
        with backend(api, [answer(api, False, calls=[call])], captured) as url:
            cfg = replace(self.cfg, base_url=url)
            with closing(Tools(cfg, self.reject)) as tools:
                with self.assertRaises(ProviderError) as failure:
                    Agent(cfg, Provider(cfg), tools, lambda _: None).run("Inspect source")
                self.assertEqual(failure.exception.code, "request_budget")
                self.assertIn(("lib",), tools.instructions.scopes)
                self.assertEqual(tools.read_versions.snapshot(), ())
        self.assertEqual(len(captured), 1)
        self.assertNotIn("LIB_RULE", json.dumps(captured))

    def test_budget_measurement_applies_late_exclusions_before_issuing_ids(self):
        for tool, args in (("grep", {"pattern": "load"}), ("search", {"query": "load"}),
                           ("grep", {"pattern": "load", "output_mode": "windows"}),
                           ("project_map", {"query": "load", "include_source": True})):
            ignore = self.root / ".sprigignore"
            ignore.unlink(missing_ok=True)
            with self.subTest(tool=tool, args=args), closing(Tools(self.cfg, self.reject)) as tools:
                counts = []

                def measure():
                    counts.append(len(tools.instructions.scopes))
                    if ("lib",) in tools.instructions.scopes:
                        ignore.write_bytes(b"lib/\n")
                    return 8000

                with tools.limit_page(tool, measure):
                    result = tools.execute(tool, {"path": "lib", **args})
                self.assertNotIn("error", result)
                self.assertTrue(result["truncated"])
                self.assertFalse(result.get("matches") or result.get("files"))
                self.assertEqual(tools.read_versions.snapshot(), ())
                self.assertEqual(counts, [1, 2] if "output_mode" not in args and tool != "project_map" else [2])

    def test_search_registers_both_sibling_rules_before_sharing_space_for_two_edits(self):
        paths = ["left/code.py", "right/code.py"]
        for path in paths:
            folder = (self.root / path).parent
            folder.mkdir()
            (folder / "AGENTS.md").write_bytes((folder.name + "_RULE\n").encode() + b"r" * 1900)
        source = ("old_value = 1\r\n" + ('# old_value ' + '中文 "a\\b" ' * 22 + '\r\n') * 16).encode()
        check = (sys.executable, "-I", "-B", "-c", "from pathlib import Path; "
                 "assert all(Path(d, 'code.py').read_bytes().startswith(b'new_value = 2\\r\\n') for d in ('left', 'right'))")
        for api, stream in product(APIS, (False, True)):
            with self.subTest(api=api, stream=stream):
                for path in paths:
                    (self.root / path).write_bytes(source)
                captured, approvals = [], []

                def edit(body):
                    result = next(row for row in values(body) if row.get("output_mode") == "windows" and "files" in row)
                    edits = [(f"edit{i}", "edit_lines", {"path": row["path"], "read_id": row["read_id"],
                              "edits": [{"start_line": 1, "end_line": 1, "lines": ["new_value = 2"]}]})
                             for i, row in enumerate(result["files"])]
                    return answer(api, stream, calls=edits)

                calls = [("inspect", "grep", {"pattern": "old_value", "output_mode": "windows", "glob": "code.py",
                                             "limit": 2, "matches_per_file": 8})]
                with backend(api, [answer(api, stream, calls=calls), edit], captured, stream=stream) as url:
                    cfg = replace(self.cfg, wire_api=api, stream=stream, base_url=url, checks=(check,))
                    with closing(Tools(cfg, lambda text: approvals.append(text.split()[0]) or True)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Change both values")
                self.assertTrue(done)
                self.assertEqual(approvals, ["WRITE", "WRITE", "RUN"])
                self.assertEqual(len(captured), 2)
                self.assertLessEqual(captured[1]["bytes"], cfg.max_context_bytes)
                self.assertNotIn("LIB_RULE", json.dumps(captured))
                result = json.loads(next(row["content"] for row in history if row.get("tool_call_id") == "inspect"))
                self.assertEqual(sorted(row["path"] for row in result["files"]), paths)
                for row in result["files"]:
                    text = json.dumps(captured[1]["body"])
                    self.assertIn(row["path"].split("/")[0] + "_RULE", text)
                    self.assertIn("1: old_value = 1\r\n", row["content"])
                    self.assertTrue(row["range_complete"] and row["next_cursor"])
                    self.assertEqual((self.root / row["path"]).read_bytes(), source.replace(b"old_value = 1", b"new_value = 2"))

    def test_scoped_investigation_uses_its_own_rule_budget_and_discards_local_handles(self):
        self.rules.write_bytes(b"LIB_RULE\n" + b"r" * 9000)
        (self.lib / "sub").mkdir()
        (self.lib / "sub" / "AGENTS.md").write_bytes(b"CHILD_ONLY " + b"c" * 3800)
        (self.lib / "sub" / "client.py").write_bytes((self.lib / "a1.py").read_bytes())
        captured, approvals = [], []
        api = "messages"
        calls = [("first", "read_file", {"path": "lib/a0.py"}),
                 ("grep", "grep", {"path": "lib/sub", "output_mode": "windows", "pattern": "load", "matches_per_file": 8})]
        replies = [answer(api, True, calls=[("ask", "explore", {"path": "lib", "task": "Inspect load", "requests": 2})]),
                   answer(api, True, calls=calls), answer(api, True, text="I found load."), answer(api, True, text="Done")]
        with backend(api, replies, captured, stream=True) as url:
            cfg = replace(self.cfg, base_url=url, wire_api=api, stream=True, explore_enabled=True)
            with closing(Tools(cfg, lambda text: approvals.append(text) or True)) as tools:
                history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Inspect")
                self.assertEqual(tools.read_versions.snapshot(), ())
        self.assertTrue(done)
        self.assertEqual(len(approvals), 1)
        self.assertEqual(len(captured), 4)
        self.assertTrue(all(row["bytes"] <= cfg.max_context_bytes for row in captured))
        child = captured[2]["body"]
        self.assertIn("CHILD_ONLY", json.dumps(child))
        self.assertIn("def load(x)", json.dumps(child))
        self.assertTrue(any(row.get("path") == "lib/sub/client.py" and row.get("content") for row in values(child)))
        self.assertNotIn("read_id", json.dumps(child))
        self.assertNotIn("CHILD_ONLY", json.dumps(history))
        self.assertNotIn("CHILD_ONLY", json.dumps(captured[3]["body"]))
