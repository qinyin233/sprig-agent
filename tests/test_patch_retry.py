"""A failed preflight may be revised once. It never grants approval."""
from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.tools import Tools
from sprig_agent.tui import ApprovalScreen, TaskInput
from tests import test_tui as ui
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import FILES, manifest, prepare, tool_result
from tests.test_native_protocols import backend


def retry_id(payload):
    for item in values(payload["tools"]):
        if "retry_batch" in item:
            return item["retry_batch"]["enum"][0]
    return None


def correction(target):
    return {"path": "dispatch.py", "read_id": target["read_id"],
            "edits": [{"start_line": 1, "end_line": 1, "lines": ['COMMAND = "new"']}]}


def proposals(payload):
    ids = {item["path"]: item["read_id"] for item in values(payload)
           if isinstance(item.get("read_id"), str) and item.get("path") in FILES}
    files = manifest(ids)
    files[1] = correction(files[1])
    files[1]["edits"][0]["lines"] = ["COMMAND = ("]
    return files


def reads():
    return [(f"r{i}", "read_file", {"path": path}) for i, path in enumerate(FILES)]


class PatchRetryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.config = Config(self.root, "local", syntax_guard=True, api_key="testing-only",
                             proxy="direct", max_context_bytes=65536)
        self.old = [b'REGISTRY = "old"\n', b'COMMAND = "old"\r\n', b'PUBLIC = "old"\n']
        self.new = [s.replace(b"old", b"new") for s in self.old]

    def source(self):
        return [(self.root / name).read_bytes() for name in FILES]

    def trial(self, *, protocol="chat_completions", stream=False, batch=True, mutate=None, permit=None,
              on_error=None, prefix=None, follow=None, checks=False, expect=True, **options):
        prepare(self.root)
        self.approvals, self.events, self.captured, self.pending = [], [], [], []
        self.original, self.revised = [], {}
        self.token = None

        def propose(payload):
            self.assertIsNone(retry_id(payload))
            self.original[:] = proposals(payload)
            if prefix:
                prefix(self.original)
            if batch == "exact":
                calls = [(f"edit{i}", "edit_file", {"path": entry["path"], "read_id": entry["read_id"],
                          "old": '"missing"' if i == 1 else '"old"', "new": '"new"'})
                         for i, entry in enumerate(self.original)]
            elif batch:
                calls = [("proposal", "patch_files", {"files": self.original})]
            else:
                calls = [(f"edit{i}", "edit_lines", item) for i, item in enumerate(self.original)]
            return answer(protocol, stream, calls=calls)

        def revise(payload):
            self.assertFalse(self.approvals)
            self.token = retry_id(payload)
            self.assertEqual(bool(self.token), expect)
            self.revised.update(retry_batch=self.token or "unavailable", files=[correction(self.original[1])])
            calls = [("retry", "patch_files", self.revised)]
            if mutate:
                mutate(calls)
            return answer(protocol, stream, calls=calls)

        def extra(payload):
            self.assertIsNone(retry_id(payload))
            return answer(protocol, stream, calls=follow(self.revised))

        def permit_action(prompt):
            self.approvals.append(prompt)
            return permit(len(self.approvals)) if permit else True

        def receive():
            pending, self.pending = self.pending, []
            return pending

        def emit(event):
            self.events.append(event)
            if on_error and event.startswith("[syntax]"):
                on_error()

        replies = [answer(protocol, stream, calls=reads()), propose, revise]
        if follow:
            replies.append(extra)
        replies.append(answer(protocol, stream, text="done"))
        steps = options.pop("max_steps", len(replies))
        if checks:
            options.update(checks=((sys.executable, "-I", "-B", "-c",
                                   "from pathlib import Path; assert all('new' in Path(p).read_text() for p in "
                                   + repr(list(FILES)) + ")"),), check_after_edit=True)
        with backend(protocol, replies, self.captured, stream=stream) as url:
            config = replace(self.config, wire_api=protocol, stream=stream, base_url=url, max_steps=steps, **options)
            with closing(Tools(config, permit_action)) as tools:
                agent = Agent(config, Provider(config), tools, emit, receive_input=receive)
                self.tools, self.agent = tools, agent
                self.history, self.done = agent.run("Update three declarations")
                self.records = list(tools.history.state["records"])
                self.assertIsNone(tools._edit_batch)
                self.assertIsNone(tools._patch_superseded)
        return tool_result(self.history, "retry")

    def test_each_protocol_allows_only_one_correction_and_rechecks_all_files_and_checks(self):
        for protocol, stream, batch in product(("chat_completions", "messages", "responses"), (True, False), (True, False)):
            with self.subTest(protocol=protocol, stream=stream, batch=batch):
                result = self.trial(protocol=protocol, stream=stream, batch=batch, checks=True)
                self.assertTrue(self.done)
                self.assertEqual(result["requested_files"], 3)
                self.assertEqual(result["changed_files"], 3)
                self.assertEqual(self.source(), self.new)
                self.assertEqual(len(self.records), 3)
                self.assertEqual(len(self.approvals), 5)
                self.assertEqual([row["sprig_check"] for row in self.history if "sprig_check" in row],
                                 ["edit-check", "acceptance"])
                self.assertEqual(self.agent.work_progress.first_change_step, 3)
                self.assertIsNone(retry_id(self.captured[3]["body"]))
                self.assertEqual([row["path"] for row in result["files"]], list(FILES))
                self.assertTrue(any("recheck" in event and "3" in event for event in self.events))
                self.assertTrue(all(row["bytes"] <= self.config.max_context_bytes for row in self.captured))

    def test_last_turn_correction_still_requires_independent_acceptance(self):
        row = self.trial(max_steps=3, checks=True)
        self.assertTrue(self.done)
        self.assertEqual((row["changed_files"], len(self.approvals)), (3, 4))
        self.assertEqual([event["sprig_check"] for event in self.history if "sprig_check" in event], ["acceptance"])

    def test_normal_patch_does_not_implicitly_reuse_any_other_files(self):
        row = self.trial(mutate=lambda _: self.revised.pop("retry_batch"))
        self.assertEqual((row["changed_files"], len(self.approvals)), (1, 1))
        self.assertEqual(self.source(), [self.old[0], self.new[1], self.old[2]])

    def test_large_siblings_need_no_regeneration_and_produce_identical_bytes(self):
        def sizeable(files):
            for entry in (files[0], files[2]):
                entry.pop("patch")
                entry["edits"] = [{"start_line": 1, "end_line": 1, "lines": [
                    FILES[entry["path"]] + ' = "new"', *[f"# {i} " + "x" * 120 for i in range(96)]]}]

        def resubmit(_):
            corrected, = self.revised["files"]
            self.revised.clear()
            self.revised.update(files=[self.original[0], corrected, self.original[2]])

        sizes = []
        for mutate in (resubmit, None):
            result = self.trial(prefix=sizeable, mutate=mutate, max_context_bytes=131072)
            self.assertEqual((result["changed_files"], len(self.approvals)), (3, 3))
            sizes.append(len(json.dumps(self.revised, separators=(",", ":")).encode()))
            if mutate:
                expected = self.source()
            else:
                self.assertEqual(self.source(), expected)
        self.assertGreater(sizes[0], 24000)
        self.assertLess(sizes[1], 256)

    def test_raw_argument_limit_rejects_retention_independent_of_wire_budget(self):
        with patch("sprig_agent.patch_retry.MAX_PROPOSAL_BYTES", 160):
            self.assertIn("error", self.trial(expect=False))
        self.assertFalse(self.approvals)
        self.assertFalse(self.records)

    def test_overlooked_wrong_version_in_the_unvisited_suffix_never_issues_a_retry(self):
        def wrong_version(files):
            files[2]["read_id"] = files[0]["read_id"]

        self.assertIn("error", self.trial(batch=False, prefix=wrong_version, expect=False))
        self.assertFalse(self.approvals)
        self.assertFalse(self.records)

    def test_revise_mismatched_context_or_exact_text_with_the_original_manifest(self):
        def bad_patch(files):
            files[1].pop("edits")
            files[1]["patch"] = "@@\n-NOT_PRESENT\n+COMMAND = 2\n"

        for batch in (True, False):
            row = self.trial(batch=batch, prefix=bad_patch)
            self.assertEqual((row["changed_files"], self.source()), (3, self.new))

        def fix_pair(_):
            target, = self.revised["files"]
            target.pop("edits")
            target["replacements"] = [{"old": '"old"', "new": '"new"'}]

        row = self.trial(batch="exact", mutate=fix_pair)
        self.assertEqual((row["changed_files"], self.source()), (3, self.new))

    def test_later_unsupported_line_call_cannot_be_reinterpreted_as_an_exact_edit(self):
        def bad_file(files):
            files[2].pop("patch")
            files[2]["replacements"] = [{"old": '"old"', "new": '"new"'}]

        self.assertIn("error", self.trial(batch=False, prefix=bad_file, expect=False))
        self.assertFalse(self.approvals)
        self.assertEqual(self.source(), self.old)

    def test_corrected_entry_that_still_fails_preflight_never_creates_another_handle(self):
        def invalid(_):
            self.revised["files"] = [self.original[1]]

        row = self.trial(mutate=invalid, follow=lambda args: [("again", "patch_files", args)])
        self.assertEqual((row["stopped_file"], row["changed_files"]), (2, 0))
        self.assertIn("error", tool_result(self.history, "again"))
        self.assertFalse(self.approvals)
        self.assertFalse(self.records)

    def test_bad_tokens_targets_versions_and_mixed_calls_reject_the_entire_response(self):
        def change(which, calls):
            target = self.revised["files"][0]
            if which == "wrong token":
                self.revised["retry_batch"] = "bogus"
            elif which == "non-string":
                self.revised["retry_batch"] = [self.token]
            elif which == "wrong file":
                self.revised["files"] = [self.original[0]]
            elif which == "wrong revision":
                target["read_id"] = self.original[0]["read_id"]
            elif which == "extra property":
                self.revised["approve"] = True
            elif which == "extra target":
                self.revised["files"].append(self.original[2])
            elif which == "missing target":
                self.revised["files"] = []
            elif which == "malformed":
                self.revised["files"] = [{}]
            elif which == "mixed":
                calls.insert(0, ("extra", "edit_lines", self.original[2]))
            elif which == "twice":
                calls.append(("extra", "patch_files", self.revised))

        for which in ("wrong token", "non-string", "wrong file", "wrong revision", "extra property", "extra target",
                      "missing target", "malformed", "mixed", "twice"):
            with self.subTest(which=which):
                row = self.trial(mutate=lambda calls: change(which, calls))
                self.assertIn("error", row)
                self.assertFalse(self.approvals)
                self.assertFalse(self.records)
                self.assertEqual(self.source(), self.old)

    def test_refusal_then_replayed_token_cannot_request_the_remaining_writes(self):
        row = self.trial(permit=lambda n: n != 2, follow=lambda args: [("again", "patch_files", args)])
        self.assertEqual((row["changed_files"], row["stopped_file"], row["partial"]), (1, 2, True))
        self.assertIn("error", tool_result(self.history, "again"))
        self.assertEqual((len(self.approvals), len(self.records)), (2, 1))
        self.assertEqual(self.source(), [self.new[0], *self.old[1:]])

    def test_steering_during_first_approval_stops_before_the_second_one(self):
        def allow(_):
            self.pending.append("Stop after the first change")
            return True
        row = self.trial(permit=allow)
        self.assertEqual((row["changed_files"], row["stopped_file"]), (1, 2))
        self.assertIn("user guidance", row["error"])
        self.assertEqual((len(self.approvals), len(self.records)), (1, 1))

    def test_user_guidance_and_prior_source_changes_withdraw_retry(self):
        for changed in ("guidance", "target", "privacy", "rules", "version", "owner"):
            with self.subTest(changed=changed):
                def intervene():
                    if changed == "guidance":
                        self.pending.append("Stop editing now")
                    elif changed == "target":
                        (self.root / "exports.py").write_text("public = 7\n")
                    elif changed == "privacy":
                        (self.root / ".sprigignore").write_text("exports.py\n")
                    elif changed == "rules":
                        (self.root / "AGENTS.md").write_text("do not modify exports.py\n")
                    elif changed == "version":
                        self.tools.read_versions.clear()
                    else:
                        self.tools._conversation_version += 1

                try:
                    row = self.trial(on_error=intervene, expect=False)
                    self.assertIn("error", row)
                    self.assertFalse(self.approvals)
                    self.assertFalse(self.records)
                finally:
                    for path in ("AGENTS.md", ".sprigignore"):
                        (self.root / path).unlink(missing_ok=True)

    def test_elided_arguments_cannot_trigger_a_retry(self):
        project = Agent.project_context

        def omit(agent, *args, **kwargs):
            messages, report = project(agent, *args, **kwargs)
            for row in messages:
                for call in row.get("tool_calls", []):
                    if call["id"] == "proposal":
                        call["function"] = {"name": "patch_files", "arguments": "{}"}
            return messages, report

        with patch.object(Agent, "project_context", omit):
            self.assertIn("error", self.trial(expect=False))
        self.assertFalse(self.approvals)

    def test_budget_limited_proposals_never_gain_a_retry(self):
        fit = Agent._advice_fits

        def limited(agent, messages, report, schemas, **options):
            if any("retry_batch" in schema["function"]["parameters"]["properties"] for schema in schemas):
                return False
            return fit(agent, messages, report, schemas, **options)

        with patch.object(Agent, "_advice_fits", limited):
            self.assertIn("error", self.trial(expect=False))
        self.assertFalse(self.approvals)

    def test_drift_between_offer_and_action_invalidates_all_targets(self):
        for changed in ("registry.py", "exports.py", ".sprigignore", "AGENTS.md", "owner", "policy", "read_id"):
            with self.subTest(changed=changed):
                def mutate(_):
                    if changed == "owner":
                        self.tools._conversation_version += 1
                    elif changed == "policy":
                        self.tools.config = replace(self.tools.config, read_only=True)
                    elif changed == "read_id":
                        self.tools.read_versions.clear()
                    else:
                        (self.root / changed).write_text("exports.py\n" if changed == ".sprigignore" else "x = 4\n")

                try:
                    row = self.trial(mutate=mutate)
                    self.assertIn("error", row)
                    self.assertFalse(self.approvals)
                    self.assertFalse(self.records)
                finally:
                    for path in ("AGENTS.md", ".sprigignore"):
                        (self.root / path).unlink(missing_ok=True)

    def test_changed_later_file_during_first_approval_prevents_even_the_first_write(self):
        def change(_):
            (self.root / "exports.py").write_text("public = 7\n")
            return True
        self.assertIn("error", self.trial(permit=change))
        self.assertEqual(len(self.approvals), 1)
        self.assertFalse(self.records)
        self.assertEqual(self.source()[:2], self.old[:2])

    def test_disabled_patch_tool_or_unverified_later_entry_cannot_be_recovered(self):
        for options in ({"batch": False, "disabled_tools": ("patch_files",)},
                        {"prefix": lambda files: files[2].update(read_id=files[0]["read_id"])},
                        {"prefix": lambda files: files[2].update(path="registry.py"), "batch": False}):
            with self.subTest(options=options):
                self.assertIn("error", self.trial(expect=False, **options))
                self.assertFalse(self.approvals)
                self.assertFalse(self.records)


class PatchRetryTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    click = ui.TuiTests.click

    async def test_enter_failed_batch_correct_and_escape_second_diff(self):
        prepare(self.root)
        protocol, captured, files = "messages", [], []

        def propose(payload):
            files[:] = proposals(payload)
            calls = [(f"part{i}", "edit_lines", entry) for i, entry in enumerate(files)]
            return answer(protocol, True, calls=calls)

        def revise(payload):
            args = {"retry_batch": retry_id(payload), "files": [correction(files[1])]}
            return answer(protocol, True, calls=[("fix", "patch_files", args)])

        replies = [answer(protocol, True, calls=reads()), propose, revise, answer(protocol, True, text="Stopped")]
        with backend(protocol, replies, captured, stream=True) as url:
            self.config = replace(self.config, base_url=url, proxy="direct", wire_api=protocol, syntax_guard=True)
            app = self.app(Provider(self.config))
            async with app.run_test(size=(80, 24)) as pilot:
                editor = app.query_one("#task", TaskInput)
                editor.load_text("Coordinate the three fixture files")
                editor.focus()
                await pilot.press("enter")
                await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen)
                                 and "registry.py" in app.screen.description)
                self.assertEqual(len(captured), 3)
                self.assertEqual((self.root / "registry.py").read_bytes(), b'REGISTRY = "old"\n')
                await self.click(pilot, "#approve")
                await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen)
                                 and "dispatch.py" in app.screen.description)
                await pilot.press("escape")
                await self.until(pilot, lambda: not app.busy)
                result = tool_result(app.messages, "fix")
                self.assertEqual((result["changed_files"], result["stopped_file"]), (1, 2))
        self.assertEqual((self.root / "registry.py").read_bytes(), b'REGISTRY = "new"\n')
        self.assertEqual((self.root / "dispatch.py").read_bytes(), b'COMMAND = "old"\r\n')
        self.assertEqual((self.root / "exports.py").read_bytes(), b'PUBLIC = "old"\n')
