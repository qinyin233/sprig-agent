"""A final, checked repair after a diagnostic must use current, visible evidence."""
from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.probe_repair import checked_targets
from sprig_agent.runtime import runtime_label
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_command_reads import probe, replacements
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import offered, tool_result
from tests.test_native_protocols import backend


PATH = "settings.py"
CHECK = probe("from pathlib import Path; import sys; "
              "ok = Path('settings.py').read_bytes() == b'level = 3\\n'; "
              "print('all cases passed' if ok else 'one boundary failed'); sys.exit(not ok)")
DIAGNOSE = probe("print('observed wrong boundary')")


def edit(identity, value):
    return {"path": PATH, "read_id": identity,
            "edits": [{"start_line": 1, "end_line": 1, "lines": [f"level = {value}"]}]}


class ProbeRepairTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / PATH
        self.config = Config(self.root, "fixture", checks=(tuple(CHECK["argv"]),),
                             check_before_task=True, check_after_edit=True, proxy="direct",
                             max_steps=4, max_context_bytes=32768, compact_context=True)

    def run_case(self, *, protocol="chat_completions", stream=False, probes=(DIAGNOSE,),
                 final="repair", approve=None, config=None, **options):
        self.path.write_bytes(b"level = 1\n")
        captured, approvals, terminal, observed = [], [], [], []

        def submit(identity, tool, arguments):
            return answer(protocol, stream, calls=[(identity, tool, arguments)])

        def first(payload):
            row = next(v for v in values(payload) if "content" in v and "read_id" in v)
            return submit("first", "edit_lines", edit(row["read_id"], 2))

        def finish(payload):
            observed.extend(replacements(payload))
            if final == "repair" and observed:
                return submit("second", "edit_lines", edit(observed[0]["read_id"], 3))
            if final == "mixed" and observed:
                return answer(protocol, stream, calls=[("second", "edit_lines", edit(observed[0]["read_id"], 3)),
                                                      ("extra", "run", DIAGNOSE)])
            return answer(protocol, stream, text="No further evidence")

        def confirm(request):
            approvals.append(request.split()[0])
            return approve(approvals) if approve else True

        replies = [submit("read", "read_file", {"path": PATH}), first]
        replies.extend(submit(f"probe{i}", "run", args) for i, args in enumerate(probes))
        replies.append(finish)
        with backend(protocol, replies, captured, stream=stream) as url:
            cfg = replace(config or self.config, max_steps=len(replies), base_url=url, wire_api=protocol, stream=stream)
            with closing(Tools(cfg, confirm)) as tools:
                history, done = Agent(cfg, Provider(cfg), tools, terminal.append, **options).run("Fix the boundary")
        self.assertEqual(history, validate_history(history))
        self.assertTrue(all(row["bytes"] <= cfg.max_context_bytes for row in captured))
        return captured, approvals, terminal, observed, history, done

    def test_three_protocols_offer_an_edit_or_findings_after_a_probe_and_recheck_the_result(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                requests, approvals, terminal, seen, history, done = self.run_case(protocol=protocol, stream=stream)
                self.assertEqual(len(requests), 4)
                self.assertIn("run", offered(requests[2]["body"]))
                self.assertEqual(offered(requests[-1]["body"]), {"edit_lines", "edit_file"})
                self.assertIn("one boundary failed", repr(requests[-1]["body"]))
                self.assertIn("observed wrong boundary", repr(requests[-1]["body"]))
                self.assertIn("after a diagnostic", repr(terminal))
                self.assertEqual([row["sprig_check"] for row in history if "sprig_check" in row],
                                 ["baseline", "edit-check", "acceptance"])
                self.assertEqual(len(seen), 1)
                self.assertEqual(seen[0]["previous_read_id"], tool_result(history, "first")["read_id"])
                self.assertNotEqual(seen[0]["previous_read_id"], seen[0]["read_id"])
                self.assertNotIn("after a diagnostic", repr(history))
                self.assertTrue(done)
                self.assertEqual(approvals, ["RUN", "WRITE", "RUN", "RUN", "WRITE", "RUN"])
                self.assertEqual(self.path.read_bytes(), b"level = 3\n")

    def test_three_commands_keep_their_outputs_and_only_the_last_turn_changes(self):
        events = []
        requests, approvals, _, _, history, done = self.run_case(
            probes=(DIAGNOSE, probe("print('extra observation'); raise SystemExit(1)"), DIAGNOSE),
            on_event=events.append)
        self.assertTrue(done)
        self.assertTrue(all("run" in offered(row["body"]) for row in requests[:-1]))
        self.assertNotIn("run", offered(requests[-1]["body"]))
        self.assertIn("extra observation", repr(requests[-1]["body"]))
        self.assertEqual(approvals.count("RUN"), 6)
        focused, = [e for e in events if e.phase == "model" and e.reason == "probe_repair"]
        self.assertEqual(focused.step, 6)
        self.assertIn("诊断", runtime_label(focused, chinese=True))
        self.assertIn("diagnostic", runtime_label(focused))
        self.assertEqual(tool_result(history, "probe1")["returncode"], 1)

    def test_the_final_turn_accepts_findings_and_refuses_a_mixed_action_batch(self):
        for final in ("report", "mixed"):
            with self.subTest(final=final):
                requests, approvals, _, _, history, done = self.run_case(final=final)
                self.assertNotIn("run", offered(requests[-1]["body"]))
                self.assertFalse(done)
                self.assertEqual(self.path.read_bytes(), b"level = 2\n")
                self.assertEqual(approvals.count("WRITE"), 1)
                if final == "mixed":
                    self.assertTrue(all(tool_result(history, name)["skipped"] for name in ("second", "extra")))
                    self.assertEqual(approvals.count("RUN"), 3)
                else:
                    self.assertEqual(approvals.count("RUN"), 4)  # independent acceptance still ran

    def test_two_file_repair_needs_both_current_receipts_and_separate_approvals(self):
        paths = [PATH, "second.py"]
        for stale in (False, True):
            with self.subTest(stale=stale):
                for name in paths:
                    (self.root / name).write_bytes(b"level = 1\n")
                captured, approvals = [], []

                def reply(calls):
                    return answer("chat_completions", False, calls=calls)

                def patch(key, entries, number):
                    files = [{**edit(row["read_id"], number), "path": row["path"]} for row in entries]
                    return reply([(key, "patch_files", {"files": files})])

                def partial(payload):
                    return patch("patch", [v for v in values(payload) if "read_id" in v and "content" in v], 2)

                def finish(payload):
                    if stale:
                        return answer("chat_completions", False, text="Unverified")
                    return patch("fixed", replacements(payload), 3)

                diagnostic = (probe("from pathlib import Path; Path('second.py').write_bytes(b'other')")
                              if stale else DIAGNOSE)
                replies = [reply([(f"read{i}", "read_file", {"path": path}) for i, path in enumerate(paths)]),
                           partial, reply([("p", "run", diagnostic)]), finish]
                with backend("chat_completions", replies, captured) as url:
                    cfg = replace(self.config, base_url=url)
                    with closing(Tools(cfg, lambda prompt: approvals.append(prompt.split()[0]) or True)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Fix both")
                self.assertEqual(len(captured), 4)
                self.assertEqual(done, not stale)
                self.assertEqual("run" in offered(captured[-1]["body"]), stale)
                self.assertEqual(approvals.count("WRITE"), 2 if stale else 4)
                self.assertEqual((self.root / paths[1]).read_bytes(), b"other" if stale else b"level = 3\n")
                if not stale:
                    self.assertEqual(offered(captured[-1]["body"]), {"edit_file", "edit_lines", "patch_files"})
                    self.assertTrue(tool_result(history, "fixed")["approved"])

    def test_changed_files_refusals_new_guidance_and_superseding_checks_restore_normal_tools(self):
        for reason in ("changed", "watched", "refused", "guidance", "check", "no_checkpoint", "passing"):
            with self.subTest(reason=reason):
                cfg = self.config
                pending = []
                diagnostic = DIAGNOSE
                if reason == "changed":
                    diagnostic = probe("from pathlib import Path; Path('settings.py').write_bytes(b'other')")
                elif reason == "watched":
                    (self.root / "watch").write_bytes(b"before")
                    cfg = replace(cfg, check_files=("watch",))
                    diagnostic = probe("from pathlib import Path; Path('watch').write_bytes(b'after')")
                elif reason == "check":
                    diagnostic = CHECK
                elif reason == "no_checkpoint":
                    cfg = replace(cfg, check_after_edit=False)
                elif reason == "passing":
                    cfg = replace(cfg, checks=(tuple(probe("print('ok')")["argv"]),))

                def approve(actions):
                    if len(actions) == 4:
                        if reason == "guidance":
                            pending.append("Investigate a new question")
                        if reason == "refused":
                            return False
                    return True

                requests, _, terminal, _, history, _ = self.run_case(
                    probes=(diagnostic,), approve=approve, config=cfg, final="report",
                    receive_input=lambda: [pending.pop()] if pending else [])
                self.assertIn("run", offered(requests[-1]["body"]))
                self.assertNotIn("after a diagnostic", repr(terminal))
                if reason == "guidance":
                    self.assertIn("Investigate a new question", repr(history))

    def test_final_write_still_requires_approval_and_a_matching_current_file(self):
        for denied in (True, False):
            with self.subTest(denied=denied):
                def approve(actions):
                    if actions.count("WRITE") == 2 and actions[-1] == "WRITE":
                        if denied:
                            return False
                        self.path.write_bytes(b"parallel change\n")
                    return True

                requests, approvals, _, _, history, done = self.run_case(approve=approve)
                self.assertNotIn("run", offered(requests[-1]["body"]))
                self.assertEqual(approvals.count("WRITE"), 2)
                self.assertFalse(done)
                self.assertFalse(tool_result(history, "second").get("changed"))
                self.assertEqual(self.path.read_bytes(), b"level = 2\n" if denied else b"parallel change\n")

    def test_missing_receipts_elision_and_interruption_cannot_create_evidence(self):
        _, _, _, renewed, history, _ = self.run_case()
        seen = tool_result(history, "first")
        versions = {(PATH, seen["sha256"]): (renewed[0]["read_id"], (PATH,))}
        end = next(i for i, row in enumerate(history) if row.get("tool_call_id") == "probe0") + 1
        original = history[:end]
        failure = next(row for row in original if row.get("sprig_check") == "edit-check")["tool_calls"][0]["id"]

        def targets(rows, current=versions, ids=frozenset([failure])):
            return checked_targets(self.config, rows, ids, current, lambda: None)

        self.assertEqual(targets(original), ((PATH, seen["sha256"], renewed[0]["read_id"]),))
        self.assertFalse(targets(original, {}))
        self.assertFalse(targets(original, ids=frozenset(["other"])))
        for name, status in (("first", {"partial": True}), (failure, {"context_elided": True}),
                             ("probe0", {"timed_out": True}), ("probe0", {"cancelled": True}),
                             ("probe0", {"output_limited": True})):
            with self.subTest(name=name, status=status):
                changed = [{**row, "content": json.dumps({**json.loads(row["content"]), **status})}
                           if row.get("tool_call_id") == name else row for row in original]
                self.assertFalse(targets(changed))
        changed = json.loads(json.dumps(original))
        changed[-1]["tool_call_id"] = "unrelated"
        self.assertFalse(targets(changed))
        changed = json.loads(json.dumps(original))
        edit_call = next(row for row in changed if row.get("tool_calls", [{}])[0].get("id") == "first")
        edit_call["tool_calls"][0]["function"]["arguments"] = '{"context_elided":true}'
        self.assertFalse(targets(changed))
        # A separately reviewed missing line separator is a valid receipt
        # only for the exact line edit that lacked a trailing newline.
        adjusted = json.loads(json.dumps(original))
        first = next(row for row in adjusted if row.get("tool_calls", [{}])[0].get("id") == "first")
        function = first["tool_calls"][0]["function"]
        arguments = json.loads(function["arguments"])
        entry, = arguments["edits"]
        entry["new"] = entry.pop("lines")[0]
        function["arguments"] = json.dumps(arguments)
        receipt = next(row for row in adjusted if row.get("tool_call_id") == "first")
        for endings in (True, {"edits": [], "eol": "LF"}, {"edits": [1], "eol": "other"},
                        {"edits": [1, 1], "eol": "LF"}, {"edits": [True], "eol": "LF"},
                        {"edits": [2], "eol": "LF"}, {"edits": [1], "eol": "LF", "unknown": True}):
            receipt["content"] = json.dumps({**seen, "added_line_endings": endings})
            self.assertFalse(targets(adjusted))
        receipt["content"] = json.dumps({**seen, "added_line_endings": {"edits": [1], "eol": "LF"}})
        self.assertEqual(targets(adjusted), targets(original))
        entry["new"] += "\n"
        function["arguments"] = json.dumps(arguments)
        self.assertFalse(targets(adjusted))
