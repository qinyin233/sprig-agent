"""A failed proposal can get a verified handle, never a replay or permission."""

from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context, request_size
from sprig_agent.provider import Provider
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend
from tests.test_read_versions import model_call


EDIT = {"path": "target.txt", "edits": [{"start_line": 1, "end_line": 1, "lines": ["new"]}]}


class RevisionRetryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "target.txt"
        self.path.write_bytes(b"old\r\n")
        self.config = Config(self.root, "fixture", api_key="fixture-private-retry-marker")
        self.approve = Mock(return_value=True)
        self.tools = Tools(self.config, self.approve)
        self.addCleanup(self.tools.close)

    def test_one_proposal_after_command_expiry_across_wire_formats(self):
        for protocol, stream, malformed in product(("chat_completions", "messages", "responses"),
                                                  (True, False), (True, False)):
            with self.subTest(protocol=protocol, stream=stream, malformed=malformed):
                self.path.write_bytes(b"old\r\n")
                captured, approvals = [], []

                def observed_id(body):
                    return next(row["read_id"] for row in values(body) if "sha256" in row and "content" in row)

                def expired(payload):
                    # Deliberately reuse the ID seen *before* the command, even
                    # though the current source now shows the rechecked one.
                    old = observed_id(captured[1]["body"])
                    self.assertNotEqual(observed_id(payload), old)
                    arguments = {"path": self.path.name, "patches": ["@@\n-old\n+new\n"]} if malformed else EDIT
                    return answer(protocol, stream, calls=[("expired", "edit_lines", {**arguments, "read_id": old})])

                def retry(payload):
                    failure = next(row for row in values(payload) if "edit_failure" in row)
                    self.assertEqual(failure["edit_failure"]["reason"], reason)
                    if malformed:
                        self.assertIn("patch (", failure["error"])
                        self.assertIn("edits (", failure["error"])
                    old = observed_id(captured[1]["body"])
                    fresh = failure["revalidated_read"]
                    self.assertEqual(fresh["path"], self.path.name)
                    self.assertNotEqual(fresh["read_id"], old)
                    self.assertEqual(observed_id(payload), fresh["read_id"])
                    self.assertIsNone(tools.read_versions.resolve(old, (self.path.name,)))
                    self.assertEqual(len(approvals), 1)
                    self.assertEqual(self.path.read_bytes(), b"old\r\n")
                    return answer(protocol, stream, calls=[("retry", "edit_lines", {**EDIT, **fresh})])

                reason = "edit_arguments" if malformed else "unknown_read_id"
                responses = [
                    answer(protocol, stream, calls=[("source", "read_file", {"path": self.path.name})]),
                    answer(protocol, stream, calls=[("command", "run", {"argv": [sys.executable, "-I", "-B", "-c", "pass"]})]),
                    expired, retry, answer(protocol, stream, text="Done"),
                ]
                with backend(protocol, responses, captured, stream=stream) as url:
                    config = replace(self.config, wire_api=protocol, stream=stream, base_url=url, proxy="direct")
                    with closing(Tools(config, lambda prompt: approvals.append(prompt) or True)) as tools:
                        history, complete = Agent(config, Provider(config), tools, lambda _: None).run("Update target")
                self.assertTrue(complete)
                self.assertEqual(len(captured), 5)
                self.assertEqual(len(approvals), 2)
                self.assertEqual(self.path.read_bytes(), b"new\r\n")
                self.assertNotIn("revalidated_read", json.dumps(history))
                self.assertNotIn("revalidated_read", json.dumps(captured[-1]["body"]))
                self.assertIn(reason, json.dumps(history))

    def test_missing_ending_allows_a_new_proposal_without_replaying_or_rewriting_it(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (True, False)):
            with self.subTest(protocol=protocol, stream=stream):
                self.path.write_bytes(b"old\r\nkeep")
                other = self.root / "other.txt"
                other.write_bytes(b"before")
                captured, approvals = [], []

                def missing_ending(payload):
                    identity = next(row["read_id"] for row in values(payload) if "read_id" in row and "content" in row)
                    proposal = {"path": self.path.name, "read_id": identity,
                                "edits": [{"start_line": 1, "end_line": 1, "new": "bad"}]}
                    calls = [("edit", "edit_lines", proposal)]
                    if stream:
                        calls.insert(0, ("other", "edit_file", {"path": other.name, "old": "before", "new": "after"}))
                    return answer(protocol, stream, calls=calls)

                def corrected(payload):
                    rejected = next(row for row in values(payload) if "edit_failure" in row)
                    self.assertEqual(rejected["edit_failure"]["reason"], "missing_line_ending")
                    self.assertIn("CRLF", rejected["error"])
                    self.assertIn("lines", rejected["error"])
                    if stream:
                        self.assertEqual(rejected["batch_preflight"], "failed")
                        self.assertEqual(rejected["batch_writes_completed"], 0)
                    self.assertEqual(approvals, [])
                    self.assertEqual(self.path.read_bytes(), b"old\r\nkeep")
                    proposal = {**EDIT, **rejected["revalidated_read"]}
                    return answer(protocol, stream, calls=[("retry", "edit_lines", proposal)])

                responses = [answer(protocol, stream, calls=[("read", "read_file", {"path": self.path.name})]),
                             missing_ending, corrected, answer(protocol, stream, text="Done")]
                with backend(protocol, responses, captured, stream=stream) as url:
                    config = replace(self.config, wire_api=protocol, stream=stream, base_url=url, proxy="direct")
                    with closing(Tools(config, lambda prompt: approvals.append(prompt) or True)) as tools:
                        history, complete = Agent(config, Provider(config), tools, lambda _: None).run("Update target")
                self.assertTrue(complete)
                self.assertEqual(len(captured), 4)
                self.assertEqual(len(approvals), 1)
                self.assertIn("+new", approvals[0])
                self.assertEqual(self.path.read_bytes(), b"new\r\nkeep")
                self.assertEqual(other.read_bytes(), b"before")
                self.assertNotIn("revalidated_read", json.dumps(history))
                self.assertNotIn("revalidated_read", json.dumps(captured[-1]["body"]))

    def test_missing_ending_keeps_diagnostic_when_retry_is_unavailable(self):
        self.path.write_bytes(b"old\r\nkeep")
        read = {"path": self.path.name}
        observed = self.tools.read_file(**read)
        proposal = {**read, "read_id": observed["read_id"], "edits": [{"start_line": 1, "end_line": 1, "new": "absent"}]}
        rejected = self.tools.execute("edit_lines", proposal)
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "task"},
                   model_call("read", "read_file", read),
                   {"role": "tool", "tool_call_id": "read", "content": json.dumps(observed)},
                   model_call("edit", "edit_lines", proposal),
                   {"role": "tool", "tool_call_id": "edit", "content": json.dumps(rejected)}]
        self.tools.read_versions.clear()
        self.assertEqual(self.project(history, spare=0), rejected)
        self.path.write_bytes(b"changed\nkeep")
        self.assertEqual(self.project(history), rejected)
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        self.approve.assert_not_called()

    def test_prefix_error_preserves_coordinates_and_never_reuses_hidden_or_changed_source(self):
        rejected = self.check_format_retry({"patch": "@@\n-old\nprivate-new\n"})
        self.assertEqual(rejected["edit_failure"]["patch_line"], 3)
        self.assertIn("line 3", rejected["error"])

    def test_bom_error_preserves_correction_and_never_reuses_hidden_or_changed_source(self):
        self.path.write_bytes("\ufeffold\r\n".encode())
        rejected = self.check_format_retry({"edits": [{"start_line": 1, "end_line": 1, "lines": ["\ufeffprivate-new"]}]})
        self.assertEqual(rejected["edit_failure"]["reason"], "duplicate_bom")
        self.assertIn("U+FEFF", rejected["error"])

    def check_format_retry(self, change):
        read = {"path": self.path.name}
        observed = self.tools.read_file(**read)
        proposal = {**read, "read_id": observed["read_id"], **change}
        rejected = self.tools.execute("edit_lines", proposal)
        self.assertNotIn("private-new", json.dumps(rejected))
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "task"},
                   model_call("read", "read_file", read),
                   {"role": "tool", "tool_call_id": "read", "content": json.dumps(observed)},
                   model_call("edit", "edit_lines", proposal),
                   {"role": "tool", "tool_call_id": "edit", "content": json.dumps(rejected)}]
        self.tools.read_versions.clear()
        self.assertEqual(self.project(history, spare=0), rejected)
        self.assertEqual(self.project(history[:2] + history[-2:]), rejected)
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        projected = self.project(history)
        self.assertEqual(projected["error"], rejected["error"])
        self.assertNotEqual(projected["revalidated_read"]["read_id"], observed["read_id"])
        self.path.write_bytes(b"changed\n")
        self.assertEqual(self.project(history), rejected)
        self.approve.assert_not_called()
        return rejected

    def test_malformed_arguments_never_apply_or_echo_input_even_with_valid_id(self):
        identity = self.tools.read_file(self.path.name)["read_id"]
        base = {"path": self.path.name, "read_id": identity}
        for extra in ({"patches": ["private"]}, {"edits": EDIT["edits"], "private" * 1000: 1},
                      {"edits": EDIT["edits"], "patch": "@@\n-old\n+new\n"}, {},
                      {"edits": "private"}, {"patch": ["private"]}, {"self": "private"}):
            failed = self.tools.execute("edit_lines", {**base, **extra})
            self.assertEqual(failed.get("edit_failure"), {"reason": "edit_arguments"})
            self.assertFalse(failed["changed"])
            self.assertNotIn("private", json.dumps(failed))
            self.assertLessEqual(len(json.dumps(failed).encode()), 256)
        self.approve.assert_not_called()
        self.assertEqual(self.path.read_bytes(), b"old\r\n")
        self.assertEqual(self.tools.read_file(self.path.name)["read_id"], identity)

    def test_argument_guidance_survives_changed_source_and_budget_limits(self):
        history = self.history({"patches": ["private"]})
        for spare in (0, None):
            if spare is None:
                self.path.write_bytes(b"changed\n")
            failed = self.project(history, spare=spare)
            self.assertIn("patch (", failed["error"])
            self.assertIn("edits (", failed["error"])
            self.assertNotIn("revalidated_read", failed)
            self.assertEqual(self.tools.read_versions.snapshot(), ())

    def test_invalid_shapes_get_specific_bounded_guidance_without_implicit_field_conversion(self):
        base = {"path": self.path.name, "read_id": self.tools.read_file(self.path.name)["read_id"]}
        for extra, shape, advice in (
                ({"start_line": 1, "end_line": 1, "lines": ["private"]}, "nested_fields", "each edits item"),
                ({"patches": ["private"]}, "patches", "singular"),
                ({"patch": ["private"]}, "patch_text", "one string"),
                ({"edits": "private"}, "edits_array", "JSON array"),
                ({"patch": "private", "edits": []}, "both", "exactly one"),
                ({"private" * 9999: 7}, "extra", "unknown"),
                ({}, "neither", "exactly one")):
            with self.subTest(shape=shape):
                failure = self.tools.execute("edit_lines", {**base, **extra})
                self.assertFalse(failure["changed"])
                self.assertEqual(failure["argument_shape"], shape)
                self.assertIn(advice, failure["error"])
                self.assertNotIn("private", json.dumps(failure))
                self.assertLessEqual(len(json.dumps(failure).encode()), 256)
        self.assertEqual(self.tools.execute("edit_lines", {"edits": []})["argument_shape"], "path")
        self.approve.assert_not_called()
        self.assertEqual(self.path.read_bytes(), b"old\r\n")

    def history(self, extra=None):
        read = {"path": self.path.name}
        observed = self.tools.read_file(**read)
        self.tools.read_versions.clear()
        proposal = {**EDIT, "path": self.path.name, **(extra or {})}
        rejected = self.tools.execute("edit_lines", proposal)
        return [{"role": "system", "content": "system"}, {"role": "user", "content": "task"},
                model_call("read", "read_file", read),
                {"role": "tool", "tool_call_id": "read", "content": json.dumps(observed)},
                model_call("edit", "edit_lines", proposal),
                {"role": "tool", "tool_call_id": "edit", "content": json.dumps(rejected)}]

    def project(self, history, *, tools=None, spare=None):
        tools = tools or self.tools
        config = tools.config
        agent = Agent(config, Mock(), tools, lambda _: None)
        messages, report = prepare_context(config, history, agent.schemas)
        if spare is not None:
            report["budget_bytes"] = report["after_bytes"] + spare
        agent._show_edit_reads(messages, report, agent.schemas)
        self.assertEqual(request_size(config, messages, agent.schemas), report["after_bytes"])
        self.assertLessEqual(report["after_bytes"], report["budget_bytes"])
        return next(json.loads(row["content"]) for row in messages if row.get("tool_call_id") == "edit")

    def test_patch_preflight_rechecks_only_failed_target_from_visible_search(self):
        (self.root / "other.txt").write_bytes(b"old\n")
        result = self.tools.grep("old")
        ids = {row["path"]: row["read_id"] for row in result["match_reads"]}
        files = [{"path": name, "read_id": ids["other.txt"], "patch": "@@\n-old\n+new\n"}
                 for name in ("other.txt", "target.txt")]
        rejected = self.tools.execute("patch_files", {"files": files})
        self.assertEqual(rejected["stopped_file"], 2)
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "task"},
                   model_call("find", "grep", {"pattern": "old"}),
                   {"role": "tool", "tool_call_id": "find", "content": json.dumps(result)},
                   model_call("edit", "patch_files", {"files": files}),
                   {"role": "tool", "tool_call_id": "edit", "content": json.dumps(rejected)}]
        with patch.object(self.tools, "_read_validated", wraps=self.tools._read_validated) as read:
            projected = self.project(history)
            self.assertEqual(projected["revalidated_read"], {"path": "target.txt", "read_id": ids["target.txt"]})
            self.assertEqual([call.args[0] for call in read.call_args_list], ["target.txt"])
        self.assertEqual(projected["stopped_file"], 2)
        self.approve.assert_not_called()
        self.assertEqual(self.path.read_bytes(), b"old\r\n")

    def manifest_history(self, files):
        history = self.history()
        proposal = {"files": files}
        history[-2] = model_call("edit", "patch_files", proposal)
        result = self.tools.execute("patch_files", proposal)
        self.assertEqual(result["edit_failure"]["reason"], "patch_manifest")
        history[-1]["content"] = json.dumps(result)
        return history

    def test_manifest_recovery_requires_a_unique_target_and_only_one_bad_id(self):
        other = {**EDIT, "path": "other.txt"}
        valid = "r0123456789ab-5"
        with patch.object(self.tools, "verified_read_sources") as verify:
            for files in ([EDIT, other], [EDIT, {**EDIT, "path": "./target.txt", "read_id": valid}],
                          [EDIT, None], [{**EDIT, "extra": True}], [{**EDIT, "patch": "@@"}],
                          [{**EDIT, "path": "not_seen.txt"}], [{**EDIT, "edits": [], "read_id": valid}]):
                self.assertNotIn("revalidated_read", self.project(self.manifest_history(files)))
            history = self.manifest_history([EDIT])
            receipt = json.loads(history[-1]["content"])
            for key, value in (("partial", False), ("approved", False), ("changed_files", 0), ("stopped_file", 1)):
                history[-1]["content"] = json.dumps({**receipt, key: value})
                self.assertNotIn("revalidated_read", self.project(history))
            for field, value in (("index", True), ("index", 2), ("index", 0), ("issue", "read_id")):
                bad = {**receipt, "edit_failure": {**receipt["edit_failure"], field: value}}
                history[-1]["content"] = json.dumps(bad)
                self.assertNotIn("revalidated_read", self.project(history))
            verify.assert_not_called()
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        self.approve.assert_not_called()

    def test_no_manifest_retry_on_drift_steering_exclusion_or_budget_exhaustion(self):
        history = self.manifest_history([{**EDIT, "read_id": None}])
        self.assertNotIn("revalidated_read", self.project([*history, {"role": "user", "content": "pause"}]))
        self.assertNotIn("revalidated_read", self.project(history, spare=0))
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        for settings in ({"max_session_request_bytes": 32}, {"read_only": True},
                         {"excluded_paths": ("target.txt",)}, {"disabled_tools": ("read_file",)},
                         {"disabled_tools": ("patch_files",)}):
            with closing(Tools(replace(self.config, **settings), self.approve)) as tools:
                self.assertNotIn("revalidated_read", self.project(history, tools=tools))
                self.assertEqual(tools.read_versions.snapshot(), ())
        self.path.write_bytes(b"updated\r\n")
        self.assertNotIn("revalidated_read", self.project(history))
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        self.approve.assert_not_called()

    def test_retry_requires_a_wholly_unapplied_batch(self):
        history = self.history()
        other = {"path": "other.txt", "old": "before", "new": "after"}
        call = model_call("other", "edit_file", other)["tool_calls"][0]
        history[4]["tool_calls"].insert(0, call)
        receipt = {"approved": True, "changed": True, "path": "other.txt"}
        history.insert(5, {"role": "tool", "tool_call_id": "other", "content": json.dumps(receipt)})
        with patch.object(self.tools, "_read_validated", wraps=self.tools._read_validated) as read:
            self.assertNotIn("revalidated_read", self.project(history))
            read.assert_not_called()

        (self.root / "other.txt").write_text("before", encoding="utf-8")
        self.tools.instructions.mark_served(self.tools.instructions.context())
        with self.tools.edit_batch([("edit_file", other, None), ("edit_lines", EDIT, None)]) as blocked:
            self.assertTrue(blocked[0]["skipped"])
            self.assertEqual(blocked[1]["batch_preflight"], "failed")
            for row, result in zip(history[5:], blocked):
                row["content"] = json.dumps(result)
        self.assertEqual(self.project(history)["revalidated_read"]["path"], "target.txt")
        self.approve.assert_not_called()

    def test_never_falls_back_to_earlier_digest_or_hidden_source(self):
        history = self.history()
        self.path.write_bytes(b"intermediate\n")
        alias = "./" + self.path.name
        newer = self.tools.read_file(alias)
        self.path.write_bytes(b"old\r\n")
        self.tools.read_versions.clear()
        history[4:4] = [model_call("newer", "read_file", {"path": alias}),
                        {"role": "tool", "tool_call_id": "newer", "content": json.dumps(newer)}]
        self.assertNotIn("revalidated_read", self.project(history))
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        with closing(Tools(replace(self.config, api_key="old"), self.approve)) as tools:
            self.assertNotIn("revalidated_read", self.project(history[:4] + history[6:], tools=tools))
            self.assertEqual(tools.read_versions.snapshot(), ())

    def test_cancellation_and_unsettled_jobs_during_recheck_issue_nothing(self):
        history = self.history()
        with patch.object(self.tools, "_read_validated", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.project(history)
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        with patch.object(self.tools, "jobs", revision=self.tools.jobs.revision) as jobs:
            jobs.unsettled.side_effect = [False, True]
            self.assertNotIn("revalidated_read", self.project(history))
        self.assertEqual(self.tools.read_versions.snapshot(), ())

    def test_stale_version_or_refusal_does_not_offer_a_retry(self):
        history = self.history()
        fresh = self.tools.read_file(self.path.name)
        proposal = {**EDIT, "read_id": fresh["read_id"]}
        history[3]["content"] = json.dumps(fresh)
        history[4] = model_call("edit", "edit_lines", proposal)
        self.approve.return_value = False
        for raw in (b"old\r\n", b"external\n"):
            self.path.write_bytes(raw)
            history[5]["content"] = json.dumps(self.tools.execute("edit_lines", proposal))
            with patch.object(self.tools, "verified_read_sources") as verify:
                self.assertNotIn("revalidated_read", self.project(history))
                verify.assert_not_called()
        self.approve.assert_called_once()

    def test_missing_and_malformed_ids_require_new_approval_and_version_checks(self):
        for args in ({}, {"read_id": "incorrect"}):
            self.path.write_bytes(b"old\r\n")
            history = self.history(args)
            fresh = self.project(history)["revalidated_read"]
            self.approve.assert_not_called()
            self.approve.return_value = False
            self.assertFalse(self.tools.edit_lines(**EDIT, read_id=fresh["read_id"])["approved"])
            self.approve.assert_called_once()
            self.assertEqual(self.path.read_bytes(), b"old\r\n")
            self.path.write_bytes(b"another author\n")
            stale = self.tools.edit_lines(**EDIT, read_id=fresh["read_id"])
            self.assertEqual(stale["edit_failure"]["reason"], "stale_revision")
            self.approve.assert_called_once()
            self.approve.reset_mock()

    def test_no_handle_when_file_or_privacy_changed_or_background_unsettled(self):
        history = self.history()
        self.path.write_bytes(b"different\n")
        self.assertNotIn("revalidated_read", self.project(history))
        self.path.write_bytes(b"old\r\n")
        with patch.object(self.tools.jobs, "unsettled", return_value=True):
            self.assertNotIn("revalidated_read", self.project(history))
        (self.root / ".sprigignore").write_text("target.txt\n", encoding="utf-8")
        self.assertNotIn("revalidated_read", self.project(history))
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        self.approve.assert_not_called()

    def test_no_hidden_handles_when_request_or_result_budget_is_tight(self):
        history = self.history()
        self.assertNotIn("revalidated_read", self.project(history, spare=1))
        self.assertEqual(self.tools.read_versions.snapshot(), ())
        self.path = self.path.rename(self.root / ("long-name-" * 5 + ".txt"))
        history = self.history()
        with closing(Tools(replace(self.config, max_output=256), self.approve)) as tools:
            self.assertNotIn("revalidated_read", self.project(history, tools=tools))
            self.assertEqual(tools.read_versions.snapshot(), ())

    def test_no_read_across_steering_elision_incomplete_batches_or_disabled_tools(self):
        history = self.history()
        guidance = {"role": "user", "content": "Stop editing"}
        elided = {**history[3], "content": json.dumps({**json.loads(history[3]["content"]), "context_elided": True})}
        with patch.object(self.tools, "_read_validated", wraps=self.tools._read_validated) as read:
            for candidate in ([*history, guidance], [*history[:4], guidance, *history[4:]],
                              [*history[:3], elided, *history[4:]], [*history, history[-1]]):
                self.assertNotIn("revalidated_read", self.project(candidate))
            read.assert_not_called()
        for settings in ({"read_only": True}, {"disabled_tools": ("read_file",)}, {"disabled_tools": ("edit_file",)}):
            with closing(Tools(replace(self.config, **settings), self.approve)) as tools:
                with patch.object(tools, "_read_validated", wraps=tools._read_validated) as read:
                    self.assertNotIn("revalidated_read", self.project(history, tools=tools))
                    read.assert_not_called()
