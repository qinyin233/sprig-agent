"""The last response can correct an approved edit with visible risk and failed checks."""

from contextlib import closing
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


HEADER = "def report():\n"
PAIR = '    print("heading")\n    print("separator")\n'
BODY = '    print("body")\n'
CHECK = ("from pathlib import Path; p=Path('report.py'); text=p.read_text(); "
         "ok=text.count('print(')==3 and 'body' in text; print('ok' if ok else 'wrong output'); "
         "raise SystemExit(not ok)")


class ReviewedRepairTests(unittest.TestCase):
    def run_case(self, protocol="chat_completions", stream=False, *, check=CHECK, repeat=True, approve=True,
                 repair=True, baseline=True, steer=False, **options):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        source = root / "report.py"
        source.write_bytes((HEADER + "    pass\n" + PAIR).encode())
        requests, approvals, terminal = [], [], []
        pending = []

        def call(identity, name, **args):
            return answer(protocol, stream, calls=[(identity, name, {"path": source.name, **args})])

        def change(payload):
            read = next(r for r in values(payload) if r.get("path") == source.name and r.get("read_id"))
            new = (PAIR + BODY).rstrip() if repeat else '    print("unrelated")'
            return call("change", "edit_lines", read_id=read["read_id"],
                        edits=[{"start_line": 2, "end_line": 2, "new": new}])

        def finish(payload):
            if repair and "run" not in offered(payload):
                changed = next(r for r in values(payload) if r.get("python_api_review"))
                return call("fix", "edit_lines", read_id=changed["read_id"],
                            edits=[{"start_line": 5, "end_line": 6, "lines": []}])
            return answer(protocol, stream, text="Unresolved")

        def confirm(request):
            kind = request.split()[0]
            approvals.append(kind)
            if steer and len(approvals) == 3:
                pending.append("Stop editing and report the output.")
            return approve or kind != "WRITE" or approvals.count("WRITE") == 1

        with backend(protocol, [call("read", "read_file"), change, finish], requests, stream=stream) as url:
            cfg = Config(root, "fixture", base_url=url, wire_api=protocol, stream=stream, proxy="direct",
                         checks=(tuple(probe(check)["argv"]),), check_before_task=baseline,
                         check_after_edit=True, max_steps=3, max_context_bytes=32768, compact_context=True)
            with closing(Tools(cfg, confirm, review_line_endings=True)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, terminal.append,
                              receive_input=lambda: [pending.pop()] if pending else [], **options)
                history, done = agent.run("Fix the report")
        self.assertEqual(history, validate_history(history))
        self.assertLessEqual(max(r["bytes"] for r in requests), cfg.max_context_bytes)
        self.assertNotIn("python_api_review", json.dumps(history))
        return source.read_bytes(), requests[-1]["body"], approvals, history, done

    def test_checked_review_reaches_all_transports_without_an_extra_request(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                events = []
                content, final, approvals, history, done = self.run_case(protocol, stream, on_event=events.append)
                self.assertEqual(offered(final), {"edit_lines", "edit_file"})
                self.assertIn("wrong output", repr(final))
                self.assertIn("repeated_calls", repr(final))
                self.assertEqual(tool_result(history, "change")["added_line_endings"]["edits"], [1])
                self.assertEqual(content, (HEADER + PAIR + BODY).encode())
                self.assertTrue(done)
                self.assertEqual([e.step for e in events if e.reason == "check_repair"], [3])
                self.assertEqual(approvals, ["RUN", "WRITE", "RUN", "WRITE", "RUN"])
                self.assertEqual([r["sprig_check"] for r in history if "sprig_check" in r],
                                 ["baseline", "edit-check", "acceptance"])

    def test_a_visible_warning_never_authorizes_the_repair(self):
        content, final, approvals, history, done = self.run_case(approve=False)
        self.assertIn("repeated_calls", repr(final))
        self.assertEqual(approvals, ["RUN", "WRITE", "RUN", "WRITE"])
        self.assertEqual(content, (HEADER + PAIR + BODY + PAIR).encode())
        self.assertFalse(tool_result(history, "fix")["approved"])
        self.assertFalse(done)

    def test_new_guidance_or_a_warning_that_did_not_fit_cannot_select_the_last_tools(self):
        with patch.object(Agent, "_fit_tool_observations", return_value=False):
            _, final, approvals, _, done = self.run_case()
            self.assertIn("run", offered(final))
            self.assertNotIn("python_api_review", repr(final))
            self.assertEqual(approvals.count("WRITE"), 1)
            self.assertFalse(done)
        _, final, approvals, history, done = self.run_case(steer=True)
        self.assertIn("Stop editing", repr(history))
        self.assertIn("run", offered(final))
        self.assertNotIn("python_api_review", repr(final))
        self.assertEqual(approvals.count("WRITE"), 1)
        self.assertFalse(done)

    def test_textual_findings_are_still_allowed(self):
        _, final, approvals, _, done = self.run_case(repair=False)
        self.assertNotIn("run", offered(final))
        self.assertIn("repeated_calls", repr(final))
        self.assertEqual(approvals.count("WRITE"), 1)
        self.assertFalse(done)

    def test_stale_source_missing_warning_or_no_failed_baseline_keeps_normal_tools(self):
        modified = ("from pathlib import Path; p=Path('report.py'); text=p.read_text(); "
                    "p.write_text('external change') if 'body' in text else None; raise SystemExit(1)")
        for options in ({"check": modified}, {"repeat": False}, {"baseline": False}):
            with self.subTest(options=options):
                content, final, approvals, _, done = self.run_case(**options)
                self.assertIn("run", offered(final))
                self.assertFalse(done)
                self.assertEqual(approvals.count("WRITE"), 1)
                if "check" in options:
                    self.assertEqual(content, b"external change")
