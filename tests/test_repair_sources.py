"""Current source can follow a failed edit check only on a separately selected path."""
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
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_command_reads import probe
from tests.test_failed_edit_spans import CHECK, FAIL, KEY
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import tool_result
from tests.test_native_protocols import backend
from tests.test_requirement_edits import edit
from tests.test_tui import ScriptedProvider, response


NEIGHBOR = "post-edit-context"


def excerpts(request):
    return [piece for row in values(request) if KEY in row for piece in row[KEY].get("source_excerpts", [])]


class RepairSourceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.file = self.root / "part.txt"
        self.before = b"post-edit-context\r\nold\r\nunchanged\r\nend\r\n"
        self.cfg = Config(self.root, "fixture", proxy="direct", check_after_edit=True, max_steps=2,
                          max_context_bytes=24576, checks=(tuple(probe(CHECK)["argv"]),),
                          repair_source_paths=("part.txt",))

    def test_no_frame_needed_on_any_wire_and_current_id_still_requires_fresh_approval(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.file.write_bytes(self.before)
                captured, approvals, outputs = [], [], []
                wrong = answer(protocol, stream, calls=[("bad", "edit_file", {
                    "path": self.file.name, "old": "old\r\n", "new": "new\r\nwrong\r\n"})])

                def repair(body):
                    if not excerpts(body):
                        return answer(protocol, stream, text="No current excerpt")
                    marker, = [row for row in values(body) if KEY in row]
                    return answer(protocol, stream, calls=[("fix", "edit_lines", {
                        "path": marker["path"], "read_id": marker["read_id"],
                        "edits": [{"start_line": 3, "end_line": 3, "lines": ["correct"]}]})])

                with backend(protocol, [wrong, repair], captured, stream=stream) as url:
                    cfg = replace(self.cfg, base_url=url, wire_api=protocol, stream=stream, stable_prefix=stream)
                    with closing(Tools(cfg, lambda q: approvals.append(q.split()[0]) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, outputs.append)
                        history, done = agent.run("Repair part.txt")
                        self.assertEqual(agent.work_progress.report().repair_source_windows, 1)
                self.assertNotIn(NEIGHBOR, repr(captured[0]))
                self.assertNotIn(NEIGHBOR, repr(history))
                self.assertNotIn(NEIGHBOR, repr(outputs))
                self.assertEqual(validate_history(history), history)
                self.assertEqual(len(captured), 2)
                body = captured[1]["body"]
                self.assertLessEqual(captured[1]["bytes"], cfg.max_context_bytes)
                row, = [r for r in values(body) if KEY in r]
                self.assertEqual(row["read_id"], tool_result(history, "bad")["read_id"])
                snippet, = excerpts(body)
                self.assertIn(f"1: {NEIGHBOR}\r\n", snippet["content"])
                self.assertIn("3: wrong\r\n", snippet["content"])
                self.assertNotIn("old", snippet["content"])
                self.assertTrue(done)
                self.assertEqual(approvals, ["WRITE", "RUN", "WRITE", "RUN"])
                self.assertIn(b"correct\r\n", self.file.read_bytes())

    def run_case(self, *, check=FAIL, before=None, old="old", new="wrong", allowed=True, steer=False,
                 file="part.txt", extra=(), **options):
        target = self.root / file
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(self.before if before is None else before)
        provider = ScriptedProvider([edit("edit", file, old, new), response(), response()])
        approvals, queue, emitted = [], [], []
        cfg = replace(self.cfg, checks=(tuple(probe(check)["argv"]) + extra,), **options)

        def confirm(prompt):
            approvals.append(prompt.split()[0])
            if steer and approvals[-1] == "RUN":
                queue.append("Stop editing and review.")
            return allowed or approvals[-1] == "WRITE"

        with closing(Tools(cfg, confirm)) as tools:
            agent = Agent(cfg, provider, tools, emitted.append, receive_input=lambda: [queue.pop()] if queue else [])
            history, _ = agent.run("Fix the file")
        self.assertNotIn(KEY, repr(history))
        return provider.calls, approvals

    def test_explicit_scope_is_independent_of_check_sources_and_expires_immediately(self):
        for paths in ((), ("other.txt",), ("part.txt/",), ("Part.txt",)):
            calls, _ = self.run_case(repair_source_paths=paths, check_source_paths=("part.txt",))
            self.assertIn(KEY, repr(calls))
            self.assertNotIn(NEIGHBOR, repr(calls))
        calls, _ = self.run_case(file="pkg/part.txt", repair_source_paths=("pkg/",), max_steps=3)
        self.assertIn(NEIGHBOR, repr(calls[1]))
        self.assertNotIn(NEIGHBOR, repr(calls[2:]))
        self.assertTrue(excerpts(calls[1]))

    def test_no_source_on_drift_approval_failure_new_guidance_pass_or_disabled_tool(self):
        for options in ({"check": "pass"}, {"steer": True}, {"allowed": False},
                        {"disabled_tools": ("read_file",)}, {"disabled_tools": ("edit_lines",)},
                        {"check": "from pathlib import Path; Path('part.txt').write_bytes(b'other'); " + FAIL},
                        {"check": "from pathlib import Path; Path('.sprigignore').write_text('part.txt'); " + FAIL}):
            with self.subTest(flags=tuple(options)):
                calls, _ = self.run_case(**options)
                self.assertNotIn(NEIGHBOR, repr(calls))
                self.assertFalse(any(excerpts(r) for r in calls))
                (self.root / ".sprigignore").unlink(missing_ok=True)
        with patch.object(Tools, "verified_read_sources", return_value={}):
            calls, _ = self.run_case()
            self.assertNotIn(NEIGHBOR, repr(calls))

    def test_no_private_source_on_late_secret_hidden_driver_or_truncated_report(self):
        cases = (
            {"before": self.before + b"very-secret-value\n", "api_key": "very-secret-value"},
            {"before": self.before + (str(self.root / "private-check.py") + "\n").encode(),
             "extra": (str(self.root / "private-check.py"),)},
            {"max_output": 1024, "check": "print('x'*8192); " + FAIL},
        )
        for opts in cases:
            with self.subTest(flags=tuple(opts)):
                calls, _ = self.run_case(**opts)
                self.assertNotIn(NEIGHBOR, repr(calls))

    def test_report_source_takes_priority_and_is_never_duplicated(self):
        calls, _ = self.run_case(check="print('part.txt:2:1: wrong'); " + FAIL,
                                 check_source_paths=("part.txt",))
        self.assertEqual(repr(calls[1]).count(NEIGHBOR), 1)
        self.assertFalse(excerpts(calls[1]))
        self.assertIn(KEY, repr(calls[1]))

    def test_deletion_and_long_ranges_keep_complete_physical_lines(self):
        calls, _ = self.run_case(old="old\r\n", new="")
        piece, = excerpts(calls[1])
        self.assertIn("2: unchanged\r\n", piece["content"])
        self.assertNotIn("old", piece["content"])
        calls, _ = self.run_case(before=b"old\n" + b"x" * 8000 + b"\nfinal\n")
        piece, = excerpts(calls[1])
        self.assertEqual(piece["content"], "1: wrong\n")
        calls, _ = self.run_case(before=b"old\n", new="a" * 5000)
        self.assertFalse(excerpts(calls[1]))
        self.assertIn(KEY, repr(calls[1]))

    def test_late_policy_or_content_drift_during_excerpt_selection_revokes_source(self):
        from sprig_agent import repair_sources
        extract = repair_sources._excerpt
        for change in ("privacy", "contents"):
            def revoke(*args, **kwargs):
                window = extract(*args, **kwargs)
                if change == "privacy":
                    (self.root / ".sprigignore").write_text("part.txt\n", encoding="utf8")
                else:
                    self.file.write_bytes(b"newer\n")
                return window

            with self.subTest(change=change), patch.object(repair_sources, "_excerpt", side_effect=revoke) as extract_call:
                calls, _ = self.run_case()
                self.assertTrue(extract_call.called)
                self.assertNotIn(NEIGHBOR, repr(calls))
            (self.root / ".sprigignore").unlink(missing_ok=True)

    def test_each_file_has_independent_consent_and_multi_hunk_windows_are_bounded(self):
        (self.root / "lib").mkdir()
        for name in ("lib/alpha", "lib/beta", "outside"):
            (self.root / name).write_text(f"unseen-{name}\n" + "old\n" + "keep\n" * 20 + "prior\n",
                                          encoding="utf8")
        from tests.test_tui import call
        batch = {"role": "assistant", "content": None, "tool_calls": []}
        for i, name in enumerate(("lib/alpha", "lib/beta", "outside")):
            request = call(f"e{i}", "edit_file", {"path": name, "edits": [
                {"old": "old", "new": "wrong"}, {"old": "prior", "new": "later"}]})
            batch["tool_calls"].extend(request["tool_calls"])
        provider = ScriptedProvider([batch, response()])
        cfg = replace(self.cfg, checks=(tuple(probe(FAIL)["argv"]),), repair_source_paths=("lib/",))
        with closing(Tools(cfg, lambda _: True)) as tools:
            history, _ = Agent(cfg, provider, tools, lambda _: None).run("Fix")
        snippets = excerpts(provider.calls[1])
        self.assertEqual(len(snippets), 4)
        self.assertEqual({s["path"] for s in snippets}, {"lib/alpha", "lib/beta"})
        self.assertLessEqual(len(json.dumps(snippets).encode()), 8192)
        self.assertNotIn("unseen-outside", repr(provider.calls[1]))
        self.assertNotIn("unseen-", repr(history))

    def test_new_scoped_guidance_is_never_silently_skipped_and_cancellation_propagates(self):
        from sprig_agent.instructions import ProjectInstructions
        with patch.object(ProjectInstructions, "additional_context", return_value=[{"scope": "new"}]):
            calls, _ = self.run_case()
            self.assertIn(KEY, repr(calls[1]))
            self.assertFalse(excerpts(calls[1]))
        with patch("sprig_agent.repair_sources._excerpt", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_case()

    def test_budget_drops_source_before_losing_verified_diff_or_check(self):
        calls, _ = self.run_case(max_output=470)
        self.assertFalse(excerpts(calls[1]))
        self.assertIn(KEY, repr(calls[1]))
        self.assertNotIn(NEIGHBOR, repr(calls))
        for row in calls[1]:
            if row["role"] == "tool":
                self.assertLessEqual(len(row["content"].encode("utf-8")), 470)
                self.assertIsInstance(json.loads(row["content"]), dict)
