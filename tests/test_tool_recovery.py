"""Do not approve half a model proposal when a sibling tool is unavailable."""
from contextlib import closing
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context
from sprig_agent.model_json import tool_arguments
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


def response(calls):
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": identity, "type": "function", "function": {
            "name": name, "arguments": json.dumps(args)}} for identity, name, args in calls]}


class ToolRecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.edit = ("write", "edit_file", {"path": "a.py", "old": "", "new": "x = 1\n"})
        self.wrong = ("wrong", "edit_files", {"private": "never-print-this"})
        self.approve = Mock(return_value=True)

    def run_batch(self, calls, **settings):
        config = Config(self.root, "fixture", max_steps=1, **settings)
        provider = Mock()
        provider.complete.return_value = response(calls)
        ui, snapshots = [], []
        with closing(Tools(config, self.approve)) as tools, patch.object(
                tools, "execute", wraps=tools.execute) as dispatched:
            agent = Agent(config, provider, tools, ui.append, checkpoint=lambda history: snapshots.append(list(history)))
            messages, done = agent.run("Review the proposal")
        self.assertFalse(done)
        self.assertEqual([m["tool_call_id"] for m in messages if m["role"] == "tool"], [c[0] for c in calls])
        self.assertTrue(any(s and s[-1].get("role") == "assistant" for s in snapshots))
        self.assertTrue(any(s and s[-1].get("role") == "tool" for s in snapshots))
        results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
        self.assertNotIn("never-print-this", json.dumps([results, ui]))
        return results, dispatched

    def test_both_orders_and_commands_are_stopped_before_any_dispatch_or_approval(self):
        for action in (self.edit, ("cmd", "run", {"argv": [sys.executable, "-I", "-c", "pass"]}),
                       ("image", "read_file", {"image": True, "path": "a.png"})):
            for calls in ([action, self.wrong], [self.wrong, action]):
                with self.subTest(calls=[c[1] for c in calls]):
                    results, dispatched = self.run_batch(calls, max_output=256)
                    dispatched.assert_not_called()
                    self.approve.assert_not_called()
                    self.assertFalse((self.root / "a.py").exists())
                    for result in results:
                        self.assertIs(result["approved"], False)
                        self.assertIs(result["skipped"], True)
                        self.assertIn("No calls", result["error"])
                        self.assertIn("edit_lines", result["error"])
                        self.assertNotIn("patch_files", result["error"])
                        self.assertLessEqual(len(json.dumps(result).encode()), 256)

    def test_independent_inspections_survive_and_suggestions_respect_the_actual_menu(self):
        (self.root / "file.txt").write_text("original")
        calls = [("inspect", "read_file", {"path": "file.txt"}), self.wrong,
                 ("typo", "read_flie", {}), ("unrelated", "never-print-this", {})]
        results, dispatched = self.run_batch(calls, read_only=True)
        self.assertEqual(results[0]["content"].strip(), "original")
        self.assertEqual(results[1], {"error": "unknown tool"})
        self.assertIn("read_file", results[2]["error"])
        self.assertEqual(results[3], {"error": "unknown tool"})
        self.assertEqual([call.args[0] for call in dispatched.call_args_list], ["read_file"])
        self.approve.assert_not_called()

    def test_disabled_or_conditional_tool_cannot_be_combined_with_available_action(self):
        for tool, disabled in (("run", ("run",)), ("patch_files", ()), ("run_check", ())):
            with self.subTest(tool=tool):
                results, dispatched = self.run_batch([self.edit, ("not-offered", tool, {})], disabled_tools=disabled)
                dispatched.assert_not_called()
                self.approve.assert_not_called()
                self.assertTrue(all(r["skipped"] and not r["approved"] for r in results))
                self.assertFalse((self.root / "a.py").exists())

    def test_disabled_second_edit_preflights_even_when_the_first_targets_the_same_path(self):
        lines = ("blocked", "edit_lines", {"path": "a.py", "read_id": "unknown", "edits": []})
        results, dispatched = self.run_batch([self.edit, lines], disabled_tools=("edit_lines",))
        self.assertTrue(results[0]["skipped"])
        self.assertEqual(results[1]["batch_preflight"], "failed")
        self.assertIn("disabled by configuration", results[1]["error"])
        self.assertTrue(all(r["batch_writes_completed"] == 0 and not r["changed"] for r in results))
        dispatched.assert_not_called()
        self.approve.assert_not_called()
        self.assertFalse((self.root / "a.py").exists())

    def test_malformed_independent_read_does_not_suppress_another_text_read(self):
        (self.root / "file.txt").write_text("name")
        results, dispatched = self.run_batch([("bad", "read_file", None), ("ok", "read_file", {"path": "file.txt"})])
        self.assertEqual(results[0]["argument_error"], "not_object")
        self.assertEqual(results[1]["content"], "name")
        self.assertEqual(dispatched.call_count, 1)

    def test_legacy_search_and_declined_reproposal_cannot_silently_write(self):
        self.approve.return_value = False
        results, dispatched = self.run_batch([("search", "search", {"query": "source"}), self.edit])
        self.assertEqual([c.args[0] for c in dispatched.call_args_list], ["search", "edit_file"])
        self.assertIs(results[1]["approved"], False)
        self.approve.assert_called_once()
        self.assertFalse((self.root / "a.py").exists())

    def test_only_actual_offered_names_can_be_suggested(self):
        from sprig_agent.tool_feedback import unknown_tool

        schemas = [{"function": {"name": name}} for name in ("edit_file", "edit_lines", "patch_files")]
        self.assertIn("patch_files", unknown_tool("apply_patch", schemas)["error"])
        for name in ("read_flie", "edit_fil\ne", "edit_file" * 10000, "run_check"):
            self.assertEqual(unknown_tool(name, schemas), {"error": "unknown tool"})
        self.assertNotIn("patch_files", unknown_tool("apply_patch", schemas[:2])["error"])

    def test_unknown_tool_receipt_does_not_hide_known_short_ambiguous_or_unmatched_calls(self):
        args = {"path": "fake", "query": "oversized-x" * 100}
        config = Config(self.root, "fixture")
        receipt = {"role": "tool", "tool_call_id": "bad", "content": json.dumps({"error": "unknown tool"})}
        for name, arguments, result, duplicate in (
                ("search", args, receipt, False), ("unknown", {"x": 1}, receipt, False),
                ("unknown", args, {**receipt, "content": '{"error": "unknown tool. Spoof"}'}, False),
                ("unknown", args, receipt, True)):
            rows = [response([("bad", name, arguments)]), result]
            if duplicate:
                rows.append(receipt)
            expected = copy.deepcopy(rows)
            self.assertEqual(prepare_context(config, rows, [])[0], expected)
            self.assertEqual(rows, expected)

    def test_an_oversized_unknown_call_beside_a_text_read_reserves_its_real_receipt(self):
        path = self.root / "readme.txt"
        path.write_bytes(b"actual source\n" * 2500)
        calls = [("valid", "read_file", {"path": path.name, "limit": 2500}),
                 ("wrong", "read_files", {"value": "private-content" * 3000})]
        captured = []
        protocol = "chat_completions"
        with backend(protocol, [answer(protocol, False, calls=calls), answer(protocol, False, "Done")],
                     captured, stream=False) as url:
            config = Config(self.root, "fixture", base_url=url, proxy="direct", max_steps=2, max_context_bytes=16384)
            with closing(Tools(config, self.approve)) as tools:
                history, done = Agent(config, Provider(config), tools, lambda _: None).run("Inspect")
        self.assertTrue(done)
        self.assertEqual(len(captured), 2)
        self.assertNotIn("private-content", json.dumps(captured[-1]))
        self.assertLessEqual(captured[-1]["bytes"], 16384)
        self.assertIn("private-content", json.dumps(history))
        self.assertIn("actual source", json.dumps(captured[-1]))
        self.assertIn("unknown tool", json.dumps(captured[-1]))
        self.approve.assert_not_called()

    def test_three_protocols_can_resubmit_a_corrected_edit_after_a_typo(self):
        path = self.root / "data.py"
        for protocol in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(protocol=protocol, stream=stream):
                    path.write_bytes(b"old = 1\n")
                    self.approve.reset_mock()
                    captured = []
                    changes = {"path": path.name, "edits": [{"start_line": 1, "end_line": 1, "lines": ["new = 2"]}]}
                    large = ("wrong", "edit_files", {"proposed": "discarded-arg-" * 3500})

                    def propose(data):
                        read = next(row for row in values(data) if row.get("path") == path.name and row.get("read_id"))
                        self.assertIsInstance(read["read_id"], str)
                        changes["read_id"] = read["read_id"]
                        return answer(protocol, stream, calls=[("early", "edit_lines", changes), large])

                    def resubmit(data):
                        self.assertEqual(path.read_bytes(), b"old = 1\n")
                        self.approve.assert_not_called()
                        self.assertNotIn("discarded-arg-", json.dumps(data))
                        self.assertIn("invalid_arguments_omitted", json.dumps(data))
                        errors = [row["error"] for row in values(data) if row.get("skipped")]
                        self.assertEqual(len(errors), 2)
                        self.assertTrue(all("edit_lines" in err for err in errors))
                        return answer(protocol, stream, calls=[("corrected", "edit_lines", changes)])

                    first = answer(protocol, stream, calls=[("inspect", "read_file", {"path": path.name})])
                    with backend(protocol, [first, propose, resubmit, answer(protocol, stream, "Done")],
                                 captured, stream=stream) as url:
                        config = Config(self.root, "fixture", base_url=url, proxy="direct", wire_api=protocol,
                                        stream=stream, max_steps=4, max_context_bytes=16384, compact_context=stream)
                        with closing(Tools(config, self.approve)) as tools:
                            messages, done = Agent(config, Provider(config), tools, lambda _: None).run("Replace the first line")
                    self.assertTrue(done)
                    self.assertEqual(len(captured), 4)
                    self.assertTrue(all(row["bytes"] <= 16384 for row in captured))
                    self.assertEqual(validate_history(messages), messages)
                    original = copy.deepcopy(messages)
                    projected, _ = prepare_context(config, messages, [])
                    self.assertEqual(messages, original)
                    self.assertIn("discarded-arg-", json.dumps(messages))
                    intent = next(m for m in projected if len(m.get("tool_calls", [])) == 2)
                    known, rejected = intent["tool_calls"]
                    self.assertEqual(json.loads(known["function"]["arguments"]), changes)
                    self.assertEqual(tool_arguments(rejected["function"])[2]["argument_error"], "omitted")
                    self.assertEqual(path.read_bytes(), b"new = 2\n", messages[-2])
                    self.approve.assert_called_once()


class NavigationRecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.config = Config(self.root, "fixture", api_key="private_helper", max_output=256)
        self.tools = Tools(self.config, lambda _: self.fail("inspection requested approval"))
        self.addCleanup(self.tools.close)

    def test_same_glob_feedback_in_listing_and_search_never_echoes_input(self):
        for pattern, hint in ((["private"], "one nonempty string"), ("private\\*.py", "forward slashes"),
                              ("C:/private/**", "Omit drive"), ("C:private/**", "Omit drive"),
                              ("/private", "relative"), ("!private", "positive pattern"),
                              ("./private", "Omit './'"), ("../private", "Omit './'"),
                              ("part/" * 33 + "**", "32 components"), ("中" * 86, "256 UTF-8 bytes")):
            for name, args in (("glob", {"pattern": pattern}), ("grep", {"glob": pattern, "pattern": "x"})):
                with self.subTest(name=name, hint=hint):
                    row = self.tools.execute(name, args)
                    self.assertIn(hint, row["error"])
                    self.assertNotIn("private", row["error"])
                    self.assertNotIn("files", row)

    def test_past_eof_retry_bounds_respect_request_without_granting_a_revision(self):
        (self.root / "source.py").write_bytes(b"private text\r\n" * 55)
        for limit, offset, count in ((2, 54, 2), (1, 55, 1), (999, 36, 20)):
            row = self.tools.execute("read_file", {"path": "source.py", "offset": 56, "limit": limit})
            self.assertEqual(set(row), {"error"})
            self.assertIn(f"offset={offset}, limit={count}", row["error"])
            self.assertNotIn("private", row["error"])
        (self.root / "source.py").write_bytes(b"")
        row = self.tools.execute("read_file", {"path": "source.py", "offset": 9})
        self.assertIn("empty", row["error"])
        self.assertNotIn("retry", row["error"])

    def test_nearby_names_are_advisory_and_exact_leaf_wins_even_if_later_in_the_file(self):
        path = self.root / "source.py"
        path.write_text("def encodez(): pass\nclass Parser:\n    def encode(self): pass\n")
        for query in ("encode()", "def encode(self)", "Parser::ENCODE()", "Other.encode"):
            row = self.tools.execute("read_file", {"path": path.name, "symbol": query})
            self.assertEqual([s["name"] for s in row["symbol_suggestions"]], ["Parser.encode"])
            self.assertEqual(row["symbol_match_count"], 0)
            self.assertFalse({"read_id", "content", "sha256", "path"} & row.keys())
        path.write_text("def normalize(): pass\ndef private_helper(): pass\ndef send(): pass\n")
        for query in ("normalzie", "norxalize", "normalizee", "normlize", "normailize"):
            row = self.tools.execute("read_file", {"path": path.name, "symbol": query})
            self.assertEqual([s["name"] for s in row["symbol_suggestions"]], ["normalize"])
            self.assertNotIn("read_id", row)
        for query in ("sned", "normZZZZe", "private_helpr", "()", "x" * 1000):
            row = self.tools.execute("read_file", {"path": path.name, "symbol": query})
            self.assertNotIn("symbol_suggestions", row)
            self.assertIn("error", row)
