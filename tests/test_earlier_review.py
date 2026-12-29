"""Pin earlier format diagnostics to a visible, current read after another file changes."""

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
from tests.test_native_protocols import backend


MARK = "Earlier format warnings by read_id: "
LABEL = 'label = _("Cannot open folder: \'{key}\'.").format(key=3)\n'
OTHER = 'other = f"Cannot open document \'{42!r}\'."\n'


class EarlierReviewTests(unittest.TestCase):
    def run_flow(self, api="chat_completions", stream=False, *, case="repair"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / "display.py"
            source.write_bytes((LABEL + "old\n").encode())
            (root / "runner.py").write_bytes(b"mode = 0\n")
            requests, approvals, steering, notes = [], [], [], []
            code = ("from pathlib import Path; import json; "
                    "src=Path('display.py'); data=src.read_bytes(); "
                    "next_file=b'1' in Path('runner.py').read_bytes(); ")
            if case == "drift":
                code += "src.write_bytes(data+b'# drift\\n') if next_file else None; "
            if case == "private":
                code += "Path('.sprigignore').write_bytes(b'display.py\\n') if next_file else None; "
            code += ("ok=b'folder:' not in data and next_file; "
                     "name='layout' if not next_file else " + ("'changed'" if case == "different" else "'layout'") + "; "
                     "print(json.dumps(dict(failed=[] if ok else [name], passed=ok))); raise SystemExit(not ok)")

            def confirm(prompt):
                approvals.append(prompt.split()[0])
                if case == "steer" and approvals.count("RUN") == 2:
                    steering.append("Report only")
                return case != "refuse" or approvals.count("WRITE") < 3

            def finish(body):
                if case not in ("repair", "refuse", "mixed"):
                    return answer(api, stream, text="Report")
                last = body["input" if api == "responses" else "messages"][-1]
                note = last["content"][-1]["text"] if api == "messages" else last["content"]
                self.assertIn(MARK, note)
                if case == "mixed":
                    self.assertNotIn("approved_diff", repr(body))
                notes.append(note)
                target = next(r for r in values(body) if r.get("path") == "display.py" and r.get("read_id"))
                self.assertEqual(json.loads(note.split(MARK)[1]), {target["read_id"]: [
                    {"change": "parallel_punctuation", "line": 1, "use_line": 2}]})
                return answer(api, stream, calls=[("fix", "edit_lines", {
                    "path": "display.py", "read_id": target["read_id"],
                    "edits": [{"start_line": 1, "end_line": 1, "new": LABEL.replace("folder:", "folder")}]})])

            edits = [{"path": "display.py", "old": "old\n", "new": OTHER},
                     {"path": "runner.py", "old": "0", "new": "1"}]
            if case == "same":
                edits[1] = {"path": "display.py", "old": "other =", "new": "more ="}
            sibling = []
            if case in ("mixed", "failed_read"):
                target = "runner.py" if case == "mixed" else "absent.py"
                sibling = [("other", "read_file", {"path": target})]
            replies = [answer(api, stream, calls=[("first", "edit_file", edits[0])]),
                       answer(api, stream, calls=[("second", "edit_file", edits[1]), *sibling]), finish]
            with backend(api, replies, requests, stream=stream) as url:
                cfg = Config(root, "fixture", wire_api=api, base_url=url, proxy="direct", stream=stream,
                             syntax_guard=True, checks=(tuple(probe(code)["argv"]),), check_after_edit=True,
                             max_steps=3, max_context_bytes=32768)
                with closing(Tools(cfg, confirm)) as tools:
                    agent = Agent(cfg, Provider(cfg), tools, lambda _: None,
                                  receive_input=lambda: [steering.pop()] if steering else [])
                    history, done = agent.run("Match the two messages and update runner")
                    self.assertFalse(agent._format_history)
            self.assertEqual(validate_history(history), history)
            self.assertNotIn(MARK, repr(history))
            self.assertNotIn("python_api_review", repr(history))
            self.assertEqual(len(requests), 3)
            self.assertTrue(all(r["bytes"] <= cfg.max_context_bytes for r in requests))
            self.assertEqual([n for n, r in enumerate(requests) if MARK in repr(r)], [2] if notes else [])
            for note in notes:
                self.assertIn("cause", note)
                for private in ("display", "runner", "folder", "Cannot", "key", "layout"):
                    self.assertNotIn(private, note)
            return done, approvals, source.read_bytes()

    def test_repeat_failure_after_another_file_changes_across_transports(self):
        for api, stream in product(("messages", "responses", "chat_completions"), (True, False)):
            with self.subTest(api=api, stream=stream):
                done, approvals, data = self.run_flow(api, stream)
                self.assertTrue(done)
                self.assertEqual(approvals, ["WRITE", "RUN"] * 3)
                self.assertEqual(data, (LABEL.replace("folder:", "folder") + OTHER).encode())

    def test_no_new_or_stale_diagnostic_crosses_a_boundary(self):
        for case in ("drift", "private", "different", "steer", "same", "failed_read"):
            with self.subTest(case=case):
                _, _, data = self.run_flow(case=case)
                self.assertIn(b"folder:", data)

    def test_a_complete_read_sibling_does_not_hide_an_earlier_warning_or_enable_a_focused_repair(self):
        done, approvals, data = self.run_flow(case="mixed")
        self.assertTrue(done)
        self.assertEqual(approvals, ["WRITE", "RUN"] * 3)
        self.assertNotIn(b"folder:", data)

    def test_a_fresh_refusal_never_changes_the_first_write(self):
        _, approvals, data = self.run_flow(case="refuse")
        self.assertEqual(approvals.count("WRITE"), 3)
        self.assertEqual(data, (LABEL + OTHER).encode())

    def test_current_observations_take_precedence_over_older_warnings(self):
        original, seen = Agent._advice_fits, []

        def limit(agent, messages, report, schemas, **kwargs):
            if MARK in repr(messages[-1]):
                self.assertIn("approved_diff", repr(messages))
                report = {**report, "budget_bytes": report["after_bytes"]}
                seen.append(True)
            return original(agent, messages, report, schemas, **kwargs)

        with patch.object(Agent, "_advice_fits", limit):
            self.run_flow(case="tight")
        self.assertEqual(seen, [True])

    def test_no_disk_lookup_for_an_older_file_without_its_visible_receipt(self):
        verify, paths = Tools.verified_read_sources, []

        def check(tools, versions, *args, **kwargs):
            versions = tuple(versions)
            paths.extend(p for p, *_ in versions)
            return verify(tools, versions, *args, **kwargs)

        with (patch.object(Tools, "verified_read_sources", check),
              patch("sprig_agent.edit_spans.recent_visible_reads", return_value=())):
            self.run_flow(case="hidden")
        self.assertIn("runner.py", paths)
        self.assertNotIn("display.py", paths[paths.index("runner.py") + 1:])
