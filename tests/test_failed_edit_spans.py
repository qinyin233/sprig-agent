"""New line locations after a settled, failed check. No extra source or approval."""
from contextlib import closing
import copy
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_command_reads import probe
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import offered, tool_result
from tests.test_native_protocols import backend
from tests import test_tui as ui
from tests.test_requirement_edits import edit


KEY = "approved_diff"
FAIL = "raise SystemExit(1)"
CHECK = ("from pathlib import Path; value=Path('part.txt').read_bytes(); "
         "print('wrong result' if b'wrong' in value else 'ok'); raise SystemExit(b'wrong' in value)")


class ApprovedDiffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.file = self.root / "part.txt"
        self.before = b"private-neighbor\r\nold\r\nunchanged\r\nend\r\n"
        self.file.write_bytes(self.before)
        self.after = b"private-neighbor\r\nnew\r\nwrong\r\nunchanged\r\nend\r\n"

    def test_repair_by_updated_line_numbers_across_all_transports_without_any_new_source(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            self.file.write_bytes(self.before)
            requests, approvals, emitted = [], [], []
            wrong = answer(protocol, stream, calls=[("edit", "edit_file", {
                "path": self.file.name, "old": "old\r\n", "new": "new\r\nwrong\r\n"})])

            def fix(body):
                target = next(r for r in values(body) if r.get("path") == "part.txt" and "read_id" in r)
                return answer(protocol, stream, calls=[("fix", "edit_lines", {
                    "path": "part.txt", "read_id": target["read_id"],
                    "edits": [{"start_line": 3, "end_line": 3, "lines": ["correct"]}]})])

            with self.subTest(protocol=protocol, stream=stream), backend(protocol, [wrong, fix], requests, stream=stream) as url:
                cfg = Config(self.root, "test", wire_api=protocol, stream=stream, base_url=url, proxy="direct",
                             checks=(tuple(probe(CHECK)["argv"]),), check_after_edit=True,
                             max_steps=2, max_context_bytes=24576)
                with closing(Tools(cfg, lambda text: approvals.append(text.split()[0]) or True)) as tools:
                    history, done = Agent(cfg, Provider(cfg), tools, emitted.append).run("Fix the result")
                self.assertTrue(done)
                self.assertEqual(self.file.read_bytes(), self.after.replace(b"wrong", b"correct"))
                self.assertEqual(approvals, ["WRITE", "RUN", "WRITE", "RUN"])
                self.assertEqual(history, validate_history(history))
                self.assertNotIn(KEY, repr(history))
                self.assertEqual(len(requests), 2)
                last = requests[-1]["body"]
                found = [r for r in values(last) if KEY in r]
                self.assertEqual(len(found), 1)
                item, = found
                self.assertEqual(item[KEY]["after_lines"], [[2, 3]])
                self.assertIn("cause", item[KEY]["note"])
                self.assertEqual(item["read_id"], tool_result(history, "edit")["read_id"])
                self.assertIn("wrong result", repr(last))
                self.assertNotIn("private-neighbor", repr(last))
                self.assertNotIn("sprig_edit_ids", repr(last))
                self.assertLessEqual(requests[-1]["bytes"], cfg.max_context_bytes)

    def run_case(self, *, check=FAIL, approve=True, steering=False, second_text=False, **opts):
        self.file.write_bytes(self.before)
        approvals, output, queue = [], [], []
        provider = ui.ScriptedProvider([edit("edit", self.file.name, "old", "new\r\nwrong"),
                                       ui.response(), ui.response()])
        cfg = Config(self.root, "test", checks=(tuple(probe(check)["argv"]),), check_after_edit=True,
                     max_steps=3 if second_text else 2, **opts)

        def confirm(text):
            approvals.append(text.split()[0])
            if steering and approvals[-1] == "RUN":
                queue.append("Only report the evidence.")
            return approve or not text.startswith("RUN")

        with closing(Tools(cfg, confirm)) as tools:
            agent = Agent(cfg, provider, tools, output.append, receive_input=lambda: [queue.pop()] if queue else [])
            history, done = agent.run("Fix it")
            self.assertIsNone(agent._failed_edit)
        self.assertNotIn(KEY, repr(history))
        return provider.calls, approvals, done

    def test_attachments_are_short_lived_and_passes_or_refusals_do_not_produce_them(self):
        calls, approvals, _ = self.run_case(second_text=True)
        self.assertIn(KEY, repr(calls[1]))
        self.assertNotIn(KEY, repr(calls[2]))
        calls, approvals, _ = self.run_case(check="pass")
        self.assertNotIn(KEY, repr(calls))
        calls, approvals, done = self.run_case(approve=False)
        self.assertFalse(done)
        self.assertEqual(approvals, ["WRITE", "RUN"])
        self.assertEqual(len(calls), 1)
        calls, _, _ = self.run_case(steering=True)
        self.assertNotIn(KEY, repr(calls))

    def test_skip_observations_when_edit_or_privacy_changed_during_check(self):
        for code in ("from pathlib import Path; Path('part.txt').write_bytes(b'drift'); ",
                     "from pathlib import Path; Path('.sprigignore').write_bytes(b'part.txt\\n'); "):
            with self.subTest(check=code):
                calls, _, _ = self.run_case(check=code + FAIL)
                self.assertNotIn(KEY, repr(calls))
                (self.root / ".sprigignore").unlink(missing_ok=True)

    def test_missing_read_policy_identifiers_and_small_output_limits(self):
        for options in ({"disabled_tools": ("read_file",)}, {"disabled_tools": ("edit_lines",)},
                        {"max_output": 256}):
            with self.subTest(options=options):
                calls, _, _ = self.run_case(**options)
                self.assertNotIn(KEY, repr(calls))
        with patch.object(Tools, "verified_read_sources", return_value={}):
            calls, _, _ = self.run_case()
            self.assertNotIn(KEY, repr(calls))

    def test_boundaries_cover_leading_trailing_deletions_empty_file_and_mixed_endings(self):
        from sprig_agent.edit_spans import spans
        for before, after, written, removed in (
                (b"a\rb\r", b"b\r", [], [0]),
                (b"a\nb", b"a\n", [], [1]),
                (b"line\n", b"", [], [0]),
                (None, b"\xef\xbb\xbfa\r\nb\rc\n", [[1, 3]], []),
                (b"\xef\xbb\xbfhead\r\na\rb\nc", b"\xef\xbb\xbfhead\r\nA\rB\nc", [[2, 3]], []),
                ("A\u2028B\nc".encode(), "A\u2028X\nC".encode(), [[1, 2]], [])):
            with self.subTest(before=before):
                part = spans(before, after, lambda: None)
                self.assertEqual(part["after_lines"], written)
                self.assertEqual(part.get("deletions_after", []), removed)

    def test_line_count_and_range_caps_and_cancellation(self):
        from sprig_agent.edit_spans import MAX_HUNKS, MAX_LINES, spans
        with self.assertRaises(KeyboardInterrupt):
            spans(self.before, self.after, lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
        self.assertIsNone(spans(None, b"x\n" * (MAX_LINES + 1), lambda: None))
        def many(tag):
            return "".join(f"same{i}\n{tag}{i}\n" for i in range(MAX_HUNKS + 1)).encode()
        self.assertIsNone(spans(many("a"), many("b"), lambda: None))

    def test_checked_multi_file_repair_retains_python_reviews_and_skips_partial_or_stale_sets(self):
        from tests.test_checked_patch_recovery import CheckedPatches, SOURCE, NEW, EXPORT, OLD
        case = CheckedPatches()
        self.addCleanup(case.doCleanups)
        _, final, _, history, done, _ = case.case()
        approved = next(r for r in values(final) if r.get("files") and r.get("batch_id"))
        self.assertTrue(done)
        self.assertEqual(len(approved["files"]), 3)
        self.assertTrue(all(KEY in entry for entry in approved["files"]))
        self.assertTrue(any("python_api_review" in entry for entry in approved["files"]))
        self.assertNotIn(KEY, repr(history))
        changed = (f"from pathlib import Path; p=Path('{SOURCE}'); "
                   "p.write_bytes(b'changed') if b'MissingValue' in p.read_bytes() else None; raise SystemExit(1)")
        for options in ({"updates": {**NEW, EXPORT: OLD[EXPORT]}}, {"check": changed}, {"steer": True}):
            _, last, *_ = case.case(repair=False, **options)
            self.assertNotIn(KEY, repr(last))

    def test_optional_ranges_never_force_compaction_or_an_extra_request(self):
        def refuse(agent, messages, report, schemas, updates):
            if not any(KEY in entry for entry in updates.values()):
                return fit(agent, messages, report, schemas, updates)
            attempted.append(True)
            constrained = {**report, "budget_bytes": report["after_bytes"]}
            result = fit(agent, messages, constrained, schemas, updates)
            self.assertFalse(result)
            return result

        fit, attempted = Agent._fit_tool_observations, []
        with patch.object(Agent, "_fit_tool_observations", refuse):
            calls, approvals, done = self.run_case()
        self.assertFalse(done)
        self.assertEqual(attempted, [True])
        self.assertNotIn(KEY, repr(calls))
        self.assertEqual(len(calls), 2)

    def test_truncated_edit_or_changed_receipt_and_unrelated_failure_are_not_display_evidence(self):
        from sprig_agent.probe_repair import visible_checkpoint_edits
        self.file.write_bytes(self.before)
        cfg = Config(self.root, "fixture", checks=(tuple(probe(FAIL)["argv"]),), check_after_edit=True, max_steps=2)
        provider = ui.ScriptedProvider([edit("edit", self.file.name, "old", "bad"), ui.response()])
        with closing(Tools(cfg, lambda _: True)) as tools:
            history, _ = Agent(cfg, provider, tools, lambda _: None).run("Fix it")
        start = next(i for i, item in enumerate(history) if item.get("sprig_check") == "edit-check")
        tail = history[:start + 3]
        failures = {tail[-2]["tool_call_id"]}
        def bound(projected):
            return visible_checkpoint_edits(cfg, tail, projected, failures, lambda: None)
        self.assertEqual(len(bound(tail)), 1)
        self.assertFalse(visible_checkpoint_edits(cfg, tail, tail, {"another"}, lambda: None))
        self.assertFalse(bound(tail[:start]))
        shortened = copy.deepcopy(tail)
        shortened[start - 2]["tool_calls"][0]["function"]["arguments"] = "{}"
        self.assertFalse(bound(shortened))
        for field, value in (("partial", True), ("path", "other"), ("read_id", "r000000000000-5")):
            changed = copy.deepcopy(tail)
            row = changed[start - 1]
            row["content"] = json.dumps({**json.loads(row["content"]), field: value})
            self.assertFalse(bound(changed))

    def inspection(self, *, read="part.txt", command=CHECK, approve=True, steer=False, drift=False):
        self.file.write_bytes(self.before)
        (self.root / "other.txt").write_bytes(b"irrelevant\n")
        captured, events, approvals, pending = [], [], [], []
        def call(identity, name, args):
            return answer("chat_completions", False, calls=[(identity, name, args)])

        def confirm(text):
            approvals.append(text.split()[0])
            return len(approvals) != 3 or approve

        def observe(event):
            events.append(event)
            if event.phase == "tool" and event.tool == "read_file" and event.outcome == "completed":
                if steer:
                    pending.append("Change of task")
                if drift:
                    self.file.write_bytes(b"external")

        def finish(body):
            if "run" in offered(body):
                return answer("chat_completions", False, text="Unresolved")
            row = next(v for v in values(body) if v.get("path") == read and "content" in v and v.get("read_id"))
            return call("repair", "edit_lines", {"path": read, "read_id": row["read_id"],
                        "edits": [{"start_line": 2, "end_line": 2, "lines": ["correct"]}]})
        steps = [call("edit", "edit_file", {"path": self.file.name, "old": "old", "new": "wrong"}),
                 call("read", "read_file", {"path": read}), finish]
        with backend("chat_completions", steps, captured, stream=False) as url:
            cfg = Config(self.root, "test", checks=(tuple(probe(command)["argv"]),),
                         check_after_edit=True, max_steps=3, base_url=url, proxy="direct")
            with closing(Tools(cfg, confirm)) as tools:
                history, done = Agent(cfg, Provider(cfg), tools, lambda _: None, on_event=observe,
                                      receive_input=lambda: [pending.pop()] if pending else []).run("Fix it")
        return captured, events, approvals, history, done

    def test_last_turn_after_reading_current_changes_keeps_approval_and_independent_checks(self):
        for approved in (True, False):
            calls, events, prompts, history, done = self.inspection(approve=approved)
            self.assertEqual(offered(calls[-1]["body"]), {"edit_lines", "edit_file"})
            self.assertIn("wrong result", repr(calls[-1]))
            self.assertIn("run", offered(calls[1]["body"]))
            self.assertEqual([e.step for e in events if e.reason == "check_repair"], [3])
            self.assertEqual(done, approved)
            self.assertEqual(prompts, ["WRITE", "RUN", "WRITE"] + (["RUN"] if approved else []))
            self.assertEqual(self.file.read_bytes(), self.before.replace(b"old", b"correct" if approved else b"wrong"))

    def test_no_restriction_on_unrelated_or_stale_reads_new_steering_and_incomplete_evidence(self):
        for options in ({"read": "other.txt"}, {"read": "missing"}, {"steer": True}, {"drift": True},
                        {"command": "print('x' * 30000); " + FAIL}, {"command": "pass"}):
            with self.subTest(options=options):
                calls, events, *_ = self.inspection(**options)
                self.assertIn("run", offered(calls[-1]["body"]))
                self.assertFalse(any(event.reason == "check_repair" for event in events))
