"""A quoted manifest is inert. Only a fresh explicit, pinned proposal may reuse it."""
from contextlib import closing
from dataclasses import replace
from itertools import product
import json
import unittest

from sprig_agent.agent import Agent
from sprig_agent.patch_retry import MAX_PROPOSAL_BYTES
from sprig_agent.provider import Provider
from sprig_agent.runtime import work_label
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests import test_patch_retry as retry
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import FILES, manifest, prepare, tool_result
from tests.test_native_protocols import backend


def pinned(files):
    return [{"path": item["path"], "read_id": item["read_id"]} for item in files]


class QuotedPatchTests(unittest.TestCase):
    setUp = retry.PatchRetryTests.setUp
    source = retry.PatchRetryTests.source

    def case(self, protocol="chat_completions", stream=False, *, encode=json.dumps,
             mutate=None, permit=True, repeat=False, offer=True, edit=None):
        prepare(self.root)
        self.approvals, self.events, self.captured, self.tokens = [], [], [], []
        self.original, self.resubmitted = [], {}
        self.steps = []

        def wrong(payload):
            ids = {row["path"]: row["read_id"] for row in values(payload)
                   if isinstance(row.get("read_id"), str) and row.get("path") in FILES}
            self.original[:] = manifest(ids)
            self.original[1] = retry.correction(self.original[1])
            last = self.original[2]
            del last["patch"]
            last["replacements"] = [{"old": '"old"', "new": '"new"'}]
            if edit:
                edit(self.original)
            return answer(protocol, stream, calls=[("bad", "patch_files", {"files": encode(self.original)})])

        def again(payload):
            self.steps.append((self.source(), len(self.approvals)))
            token = retry.retry_id(payload)
            self.tokens.append(token)
            self.resubmitted.update(retry_batch=token or "unavailable", files=pinned(self.original))
            calls = [("retry", "patch_files", self.resubmitted)]
            if mutate:
                mutate(calls)
            return answer(protocol, stream, calls=calls)

        def replay(payload):
            self.tokens.append(retry.retry_id(payload))
            return answer(protocol, stream, calls=[("twice", "patch_files", self.resubmitted)])

        responses = [answer(protocol, stream, calls=retry.reads()), wrong, again]
        if repeat:
            responses.append(replay)
        responses.append(answer(protocol, stream, text="done"))
        with backend(protocol, responses, self.captured, stream=stream) as url:
            cfg = replace(self.config, wire_api=protocol, stream=stream, base_url=url, max_steps=len(responses))
            with closing(Tools(cfg, lambda text: self.approvals.append(text) or permit)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, self.events.append)
                history, done = agent.run("rename three declarations")
                self.snapshot = agent.runtime_snapshot()
        self.assertTrue(done)
        self.assertEqual(history, validate_history(history))
        self.assertEqual(self.steps, [(self.old, 0)])
        self.assertEqual(bool(self.tokens[0]), offer)
        failed = tool_result(history, "bad")
        self.assertFalse(failed["changed"])
        self.assertNotIn("approved", failed)
        self.assertEqual(failed["edit_failure"]["issue"], "files_array")
        if repeat:
            self.assertIsNone(self.tokens[1])
            self.assertIn("expired", repr(tool_result(history, "twice")))
        return tool_result(history, "retry")

    def test_fresh_manifest_references_preserve_exact_diff_and_require_each_approval(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (True, False)):
            with self.subTest(protocol=protocol, stream=stream):
                result = self.case(protocol, stream, repeat=True)
                self.assertEqual(result["changed_files"], 3)
                self.assertEqual(self.source(), self.new)
                self.assertEqual(len(self.approvals), 3)
                for name, prompt in zip(FILES, self.approvals, strict=True):
                    self.assertIn(name, prompt)
                    self.assertIn('"new"', prompt)
                self.assertIn("quoted", json.dumps(self.captured[2]["body"]["tools"]))
                self.assertEqual(self.snapshot["work"]["patch_retries"],
                                 {"offered": 1, "quoted_offered": 1, "requested": 2,
                                  "expanded": 1, "quoted_expanded": 1})
                self.assertIn("1/2/1", work_label(self.snapshot, chinese=True))
                self.assertIn("1/2/1", work_label(self.snapshot))
                self.assertNotIn(self.tokens[0], repr(self.snapshot))
                self.assertTrue(any("recheck all 3 files" in event for event in self.events))

    def test_a_single_decline_stops_the_batch_and_consumes_the_token(self):
        result = self.case(permit=False, repeat=True)
        self.assertEqual(len(self.approvals), 1)
        self.assertEqual(result["changed_files"], 0)
        self.assertEqual(self.source(), self.old)

    def test_only_the_complete_ordered_set_of_pins_can_be_resubmitted(self):
        for wrong in ("token", "order", "missing", "extra", "path", "version", "edit", "mixed", "quoted"):
            def mutate(calls):
                proposal = self.resubmitted
                refs = proposal["files"]
                if wrong == "token":
                    proposal["retry_batch"] = "unknown"
                elif wrong == "order":
                    refs.reverse()
                elif wrong == "missing":
                    refs.pop()
                elif wrong == "extra":
                    refs.append(refs[0])
                elif wrong == "path":
                    refs[0]["path"] = "./" + refs[0]["path"]
                elif wrong == "version":
                    refs[1]["read_id"] = refs[0]["read_id"]
                elif wrong == "edit":
                    refs[0]["patch"] = self.original[0]["patch"]
                elif wrong == "mixed":
                    calls.append(("second", "edit_lines", self.original[1]))
                else:
                    proposal["files"] = json.dumps(refs)

            with self.subTest(bad=wrong):
                result = self.case(mutate=mutate)
                self.assertIn("expired", repr(result))
                self.assertEqual(self.approvals, [])
                self.assertEqual(self.source(), self.old)

    def test_ambiguous_truncated_recursive_or_unpinned_values_have_no_shortcut(self):
        def duplicate(files):
            return json.dumps(files).replace('"path":', '"path":"secret","path":', 1)

        def excessive(files):
            return json.dumps(files).replace('"edits": [', '"edits": [' + '[' * 64 + '0' + ']' * 64 + ',', 1)

        def hidden(files):
            return json.dumps(files).replace('REGISTRY', r'testing-\u006fnly')

        for encode in (duplicate, excessive, hidden, lambda f: json.dumps(f)[:-1], lambda f: json.dumps(f) + " {}",
                       lambda f: json.dumps(f[0]), lambda f: json.dumps(json.dumps(f)), lambda f: json.dumps(f[:1]),
                       lambda f: json.dumps(f + [f[0]]), lambda f: json.dumps([{**f[0], "read_id": "invalid"}, *f[1:]]),
                       lambda f: json.dumps([{**f[0], "approved": True}, *f[1:]]),
                       lambda f: json.dumps(f).replace('REGISTRY', r'\ud800'),
                       lambda f: json.dumps(f).replace('"start_line": 1', '"start_line": Infinity')):
            with self.subTest(encoder=encode):
                result = self.case(encode=encode, offer=False)
                self.assertEqual(self.snapshot["work"]["patch_retries"], {"requested": 1})
                self.assertIn("expired", repr(result))
                self.assertEqual(self.source(), self.old)
                self.assertFalse(self.approvals)

    def test_unoffered_target_in_quoted_array_and_stale_read_are_not_accepted(self):
        for kind in ("unseen", "stale"):
            def edit(files):
                if kind == "stale":
                    files[0]["read_id"] = files[2]["read_id"]
                else:
                    files[0]["path"] = "not-read.py"

            with self.subTest(kind=kind):
                self.case(edit=edit, offer=False)
                self.assertFalse(self.approvals)
                self.assertEqual(self.source(), self.old)

    def test_modified_target_after_offer_stops_before_any_approval(self):
        changed = b"unrelated edit\n"

        def mutate(_):
            (self.root / "exports.py").write_bytes(changed)

        result = self.case(mutate=mutate)
        self.assertEqual(result["changed_files"], 0)
        self.assertFalse(self.approvals)
        self.assertEqual(self.source(), [*self.old[:2], changed])

    def test_rechecking_catches_a_syntax_error_before_approval(self):
        def edit(files):
            files[1]["edits"][0]["lines"] = ["COMMAND = ("]

        result = self.case(edit=edit, repeat=True)
        self.assertEqual(result["stopped_file"], 2)
        self.assertEqual(result["changed_files"], 0)
        self.assertEqual(result["edit_failure"]["reason"], "syntax_guard")
        self.assertFalse(self.approvals)
        self.assertEqual(self.source(), self.old)

    def test_large_quoted_manifest_can_be_identified_without_repeating_the_content(self):
        def edit(files):
            files[1]["edits"][0]["lines"].extend([f"# {i} " + "x" * 100 for i in range(200)])

        result = self.case(edit=edit)
        self.assertEqual(result["changed_files"], 3)
        self.assertEqual(len(self.approvals), 3)
        encoded = json.dumps({"files": self.original}, separators=(",", ":")).encode()
        retry_bytes = json.dumps(self.resubmitted, separators=(",", ":")).encode()
        self.assertGreater(len(encoded), 20_000)
        self.assertLess(len(retry_bytes), 500)
        self.assertIn(b"# 199 ", self.source()[1])

    def test_quoted_limit_applies_to_original_wire_body_before_decoding(self):
        def edit(files):
            files[0]["patch"] += " " * MAX_PROPOSAL_BYTES

        self.config = replace(self.config, max_context_bytes=1024 * 1024)
        self.case(edit=edit, offer=False)
        self.assertFalse(self.approvals)
        self.assertEqual(self.source(), self.old)
