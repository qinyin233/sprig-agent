"""Replay fixed HTTP replies against the real Click checks. No model or credentials."""

from itertools import product
import json
import os
from pathlib import Path
import sys
import unittest

from test_repository import driver
from tests.test_generation_options import output_limited
from tests.test_glob_protocols import answer
from tests.test_native_protocols import backend


class ClickOutputRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if sys.version_info[:2] != (3, 12):
            raise RuntimeError("use the locked Click Python 3.12 environment")
        root = Path(os.environ["SPRIG_CLICK_FIXTURE"]).resolve()
        cls.adapter = driver.task_module.ClickTask(root)
        fixture = driver.task_module.fixture
        cls.edits = fixture.replacements(cls.adapter.files, fixture.load(root, "reference"))

    def test_fifth_reply_decides_whether_the_reference_patch_reaches_acceptance(self):
        self.assertEqual(len(self.edits), 4)
        self.assertTrue(all(name.startswith("src/click/") and name.endswith(".py") for name in self.edits))
        protocols = ("chat_completions", "messages", "responses")
        for protocol, stream, complete in product(protocols, (False, True), (False, True)):
            with self.subTest(protocol=protocol, stream=stream, complete=complete):
                self.replay(protocol, stream, complete)

    def replay(self, protocol, stream, complete):
        path = next(iter(self.edits))
        marker = "DISCARDED-CLICK-EDIT"

        def read(offset):
            call = (f"read_{offset}", "read_file", {"path": path, "offset": offset, "limit": 2})
            return answer(protocol, stream, calls=[call])

        def cutoff(step):
            call = (f"partial_{step}", "edit_file", {
                "path": path, "old": self.edits[path][0]["old"], "new": marker})
            return output_limited(protocol, stream, call)

        replies = [read(1), read(3), cutoff(3), read(5)]
        if complete:
            calls = [(f"edit_{i}", "edit_file", {"path": name, "edits": changes})
                     for i, (name, changes) in enumerate(self.edits.items())]
            replies.extend([answer(protocol, stream, calls=calls),
                            answer(protocol, stream, text="Check the updated files.")])
        else:
            replies.append(cutoff(5))

        captured, approvals, written = [], [], set()
        # Only the known patch and the isolated oracle can be confirmed in this fixture.
        expected = ([("WRITE", 5)] * 4 + [("RUN", 5), ("RUN", 6), ("RUN", 6)]
                    if complete else [("RUN", 5)])

        def confirm(prompt):
            self.assertNotIn(marker, prompt)
            op = prompt.split()[0]
            self.assertLess(len(approvals), len(expected))
            self.assertEqual((op, len(captured)), expected[len(approvals)])
            if op == "WRITE":
                paths = [name for name in self.edits if name in prompt.replace("\\", "/")]
                self.assertEqual(len(paths), 1)
                self.assertNotIn(paths[0], written)
                written.add(paths[0])
            else:
                for part in ("verification", "oracle.py", "-I", "-B"):
                    self.assertIn(part, prompt)
            approvals.append((op, len(captured)))
            return True

        with backend(protocol, replies, captured, stream=stream) as url:
            options = dict(model="offline", proxy="direct", base_url=url, wire_api=protocol, stream=stream,
                           max_steps=8, max_tokens=8192, max_context_bytes=524288, timeout=60, request_timeout=120,
                           model_commands="checks-only", check_after_edit=True, compact_context=True,
                           deduplicate_reads=True, preserve_reasoning=True, stable_prefix=True, task_map_bytes=2048,
                           syntax_guard=True, python_binding_guard=True, recover_output_limit=True,
                           max_output_recoveries=2, focus_after_inspections=2, check_source_paths=("src/", "tests/"))
            report = driver.bench.run_case(self.adapter.case, options, case_adapter=self.adapter,
                                           confirm=confirm, post_check=driver.click_post_check)

        self.assertEqual(len(captured), 6 if complete else 5)
        self.assertIn("previous model response exceeded", json.dumps(captured[3]["body"]))
        followup = json.dumps(captured[4]["body"])
        self.assertIn("one small complete change", followup)
        self.assertIn("Visible line ranges by read_id", followup)
        self.assertNotIn("Batch independent searches", followup)
        self.assertNotIn("Propose related changes together", followup)
        if complete:
            self.assertNotIn("one small complete change", json.dumps(captured[5]["body"]))
        for request in captured:
            self.assertLessEqual(request["bytes"], options["max_context_bytes"])
            self.assertNotIn(marker, json.dumps(request["body"]))
        self.assertEqual(approvals, expected)
        self.assertEqual(written, set(self.edits) if complete else set())
        self.assertEqual(report["approvals"]["requests"], 6 if complete else 0)  # Excludes independent check.
        self.assertEqual(report["outcome"], "acceptance_passed" if complete else "provider_error")
        self.assertIs(report["acceptance_passed"], complete)
        self.assertTrue(report["verifier_intact"])
        check = report["independent_post_check"]
        self.assertEqual(check["status"], "passed" if complete else "failed")
        self.assertEqual((check["collected"], check["skipped"]), (642, 0))
        self.assertEqual(check["checks_passed"], 642 if complete else 635)
        self.assertIs(check["public_exception_contract"], complete)
        self.assertEqual(check["progress"]["fixed"], 7 if complete else 0)
        self.assertEqual(check["progress"]["regressions"], 0)
