"""A checked batch, its exact receipts and a new proposal across all three wire formats."""

from contextlib import closing
import copy
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.probe_repair import patch_retry_targets
from sprig_agent.provider import Provider
from sprig_agent.tools import Tools
from tests.test_command_reads import probe
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import offered, tool_result
from tests.test_native_protocols import backend
from tests.test_sibling_imports import CALLER, EXPORT, FIXED, NEW, OLD, SOURCE, manifest, prepare


CHECK = ("from pathlib import Path; text=Path('pkg/entry.py').read_text(encoding='utf-8-sig'); "
         "ok='from .errors import MissingValue' in text and 'raise MissingValue()' in text; "
         "print('verified' if ok else 'caller still broken'); raise SystemExit(not ok)")
PROTOCOLS = ("chat_completions", "messages", "responses")


class CheckedPatches(unittest.TestCase):
    def case(self, protocol="chat_completions", stream=False, *, problem=None, repair=True,
             steer=False, reject=None, check=CHECK, baseline=True, updates=NEW, inspect=False):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        prepare(root)
        approvals, requests, events, pending = [], [], [], []
        reads = [(f"read{i}", "read_file", {"path": path}) for i, path in enumerate(OLD)]

        def send(identity, name, arguments):
            return answer(protocol, stream, calls=[(identity, name, arguments)])

        def update(payload):
            handles = {row["path"]: row["read_id"] for row in values(payload)
                       if "read_id" in row and "content" in row}
            return send("main", "patch_files", manifest(handles, updates))

        def caller(payload):
            complete = next(row for row in values(payload) if row.get("batch_id") and row.get("files"))
            return next(row for row in complete["files"] if row["path"] == CALLER)

        def invalid(payload):
            current = caller(payload)
            broken = {"path": CALLER, "read_id": current["read_id"], "patch": "@@\n context-only\n"}
            return send("bad", "patch_files", {"files": json.dumps([broken]) if problem == "array" else [broken]})

        def last(payload):
            if not repair:
                return answer(protocol, stream, text="Missing evidence")
            row = caller(payload)
            if repair == "unavailable":
                return send("extra", "patch_files", {"files": [{"path": CALLER, "read_id": row["read_id"],
                            "edits": [{"start_line": 2, "end_line": 1, "lines": ["from .errors import MissingValue"]}]}]})
            return send("fix", "edit_lines", {"path": CALLER, "read_id": row["read_id"],
                         "edits": [{"start_line": 2, "end_line": 1, "lines": ["from .errors import MissingValue"]}]})

        def confirm(text):
            approvals.append(text.split()[0])
            if steer and len(approvals) == 5:
                pending.append("Stop editing and describe the issue.")
            return len(approvals) != reject

        replies = [answer(protocol, stream, calls=reads), update]
        if inspect:
            replies.append(answer(protocol, stream, calls=[("search", "grep", {"pattern": "MissingValue"}),
                                                          ("read-now", "read_file", {"path": CALLER})]))
        if problem:
            replies.append(invalid)
        replies.append(last)
        with backend(protocol, replies, requests, stream=stream) as url:
            config = Config(root, "fixture", wire_api=protocol, stream=stream, base_url=url, proxy="direct",
                            check_before_task=baseline, checks=(tuple(probe(check)["argv"]),),
                            check_after_edit=True, max_steps=len(replies), max_context_bytes=32768,
                            compact_context=True)
            with closing(Tools(config, confirm)) as tools:
                agent = Agent(config, Provider(config), tools, lambda _: None, on_event=events.append,
                              receive_input=lambda: [pending.pop()] if pending else [])
                history, done = agent.run("Fix the package")
        self.assertLessEqual(max(request["bytes"] for request in requests), config.max_context_bytes)
        self.assertNotIn("python_api_review", json.dumps(history))
        self.config = config
        return ((root / CALLER).read_bytes(), requests[-1]["body"], approvals, history, done,
                [event.step for event in events if event.reason == "check_repair"])

    def test_only_a_complete_current_patch_and_failed_check_focus_the_last_response(self):
        for protocol, stream in product(PROTOCOLS, (True, False)):
            with self.subTest(protocol=protocol, stream=stream):
                data, final, approvals, history, done, focused = self.case(protocol, stream)
                self.assertEqual(offered(final), {"edit_lines", "edit_file", "patch_files"})
                self.assertEqual(focused, [3])
                self.assertIn("caller still broken", repr(final))
                self.assertIn("sibling_import", repr(final))
                self.assertEqual(approvals, ["RUN", "WRITE", "WRITE", "WRITE", "RUN", "WRITE", "RUN"])
                self.assertTrue(tool_result(history, "fix")["changed"])
                self.assertTrue(done)
                self.assertEqual(data, FIXED.encode())

    def test_external_sibling_write_new_guidance_missing_baseline_or_no_warning_keep_investigation(self):
        modified = (f"from pathlib import Path; p=Path('{SOURCE}'); "
                    "p.write_bytes(b'external') if b'MissingValue' in p.read_bytes() else None; raise SystemExit(1)")
        for kwargs in ({"check": modified}, {"steer": True}, {"baseline": False},
                       {"updates": {**NEW, CALLER: OLD[CALLER] + "\r\n"}},
                       {"updates": {**NEW, EXPORT: OLD[EXPORT]}}):
            with self.subTest(kwargs=kwargs):
                data, final, _, _, done, focused = self.case(repair=False, **kwargs)
                self.assertIn("run", offered(final))
                self.assertEqual(focused, [])
                self.assertNotEqual(data, FIXED.encode())
                self.assertFalse(done)

    def test_last_response_may_decline_or_report_gaps(self):
        for kwargs in ({"reject": 6}, {"repair": False}):
            with self.subTest(kwargs=kwargs):
                data, _, approvals, _, done, focused = self.case(**kwargs)
                self.assertEqual(data, NEW[CALLER].encode())
                self.assertFalse(done)
                self.assertEqual(focused, [3])
                self.assertEqual(approvals.count("RUN"), 2 if "reject" in kwargs else 3)

    def test_invalid_patch_after_a_failed_edit_check_offers_direct_edits_for_one_turn(self):
        for protocol, problem in product(PROTOCOLS, ("array", "context")):
            with self.subTest(protocol=protocol, problem=problem):
                data, final, approvals, history, done, focused = self.case(
                    protocol, problem == "context", problem=problem, inspect=True)
                self.assertEqual(offered(final), {"edit_lines", "edit_file"})
                self.assertIn("separate edit_lines", repr(final))
                self.assertEqual(focused, [5])
                self.assertEqual(approvals, ["RUN", "WRITE", "WRITE", "WRITE", "RUN", "WRITE", "RUN"])
                failed = tool_result(history, "bad")
                self.assertFalse(failed["changed"])
                self.assertNotIn("approved", failed)
                self.assertEqual(failed["edit_failure"]["issue"],
                                 "files_array" if problem == "array" else "missing_change")
                self.assertTrue(tool_result(history, "fix")["changed"])
                self.assertTrue(done)
                self.assertEqual(data, FIXED.encode())

    def test_unavailable_batch_is_never_replayed_or_auto_converted(self):
        data, _, approvals, history, done, focused = self.case(problem="array", repair="unavailable")
        self.assertEqual(focused, [4])
        self.assertFalse(done)
        self.assertTrue(tool_result(history, "extra")["skipped"])
        self.assertEqual(data, NEW[CALLER].encode())
        self.assertEqual(approvals.count("WRITE"), 3)

    def test_incomplete_review_or_unrelated_intervening_result_never_triggers_a_retry(self):
        _, _, _, history, _, _ = self.case(problem="array", inspect=True, repair=False)
        stop = next(i for i, row in enumerate(history) if row.get("tool_call_id") == "bad")
        tail = history[:stop + 1]
        failed = tail[next(i for i, row in enumerate(tail) if row.get("sprig_check") == "edit-check") + 1]

        def targets(rows, failures=frozenset({failed["tool_call_id"]})):
            return patch_retry_targets(self.config, rows, failures, lambda: None)

        self.assertEqual(len(targets(tail)), 3)
        self.assertFalse(targets(tail, frozenset({"unrelated"})))
        self.assertFalse(targets(tail + [{"role": "user", "content": "new task"}]))
        self.assertFalse(targets(tail[:-2] + [{"role": "user", "content": "new task"}] + tail[-2:]))
        for identity, field in (("bad", "partial"), ("bad", "approved"), ("bad", "cancelled"),
                                ("bad", "context_elided"), ("bad", "batch_id"), ("bad", "outcome"),
                                ("search", "skipped"), ("read-now", "interrupted"), ("main", "files_omitted")):
            with self.subTest(identity=identity, field=field):
                rows = copy.deepcopy(tail)
                row = next(item for item in rows if item.get("tool_call_id") == identity)
                row["content"] = json.dumps({**json.loads(row["content"]), field: True})
                self.assertFalse(targets(rows))
        for issue in ("duplicate_path", "read_id", "file_path", "too_many_files", "unknown", []):
            with self.subTest(issue=issue):
                data = json.loads(tail[-1]["content"])
                data["edit_failure"]["issue"] = issue
                self.assertFalse(targets([*tail[:-1], {**tail[-1], "content": json.dumps(data)}]))

    def test_invalid_shape_with_external_changes_cannot_limit_the_response(self):
        modified = (f"from pathlib import Path; p=Path('{SOURCE}'); "
                    "p.write_bytes(b'external') if b'MissingValue' in p.read_bytes() else None; raise SystemExit(1)")
        _, final, _, _, done, focused = self.case(check=modified, problem="array", repair=False)
        self.assertIn("run", offered(final))
        self.assertFalse(done)
        self.assertEqual(focused, [])
