"""Numeric comparisons for checks with intentionally withheld or grouped identities."""

import json
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from sprig_agent import check_repro
from sprig_agent.agent import Agent
from sprig_agent.check_failures import failure_list
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


def counted(*names, hidden=0, size=8, **changes):
    return {"schema": 1, "collected": size, "checks_passed": size - hidden - len(names), "skipped": 0,
            "passed": not (hidden or names), "failed": list(names), "other_failures": hidden, **changes}


def grouped(*rows):
    return {"schema": 1, "valid": True, "passed": all(row["passed"] for row in rows),
            "backends": list(rows), **{key: sum(row[key] for row in rows)
                                     for key in ("collected", "checks_passed", "skipped")}}


def observed(report, **fields):
    return {"approved": True, "returncode": int(not report["passed"]),
            "output": json.dumps(report), **fields}


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.config = Config(self.root, "local", checks=((sys.executable, "-I", "-B", "checks.py"),))
        self.command = self.config.fixed_checks()[0]
        self.agent = Agent(self.config, None, None, lambda _: None)

    def feedback(self, data, phase="edit-check", **fields):
        return self.agent._check_feedback(self.command, phase, observed(data, **fields)).get("failure_delta")

    def test_unchanged_total_can_hide_mixed_results(self):
        self.assertIsNone(self.feedback(counted("case-a", "case-b", "case-c"), "baseline"))
        partial = counted("case-c", hidden=2)
        self.assertIsNone(failure_list(observed(partial)))
        self.assertEqual(self.feedback(partial), {
            "compared_with": "baseline", "format": "json_counts", "collected": 8,
            "passed_before": 5, "passed_now": 5, "unlisted_before": 0, "unlisted_now": 2,
            "listed_new": 0, "listed_repeated": 1, "listed_no_longer_listed": 2})
        hidden = self.feedback(counted(hidden=4))
        self.assertEqual(hidden["passed_now"], 4)
        self.assertEqual(hidden["listed_no_longer_listed"], 1)
        recovered = self.feedback(counted())
        self.assertEqual((recovered["unlisted_before"], recovered["passed_now"]), (4, 8))
        self.assertIsNone(self.feedback(counted()))

    def test_complete_names_retain_original_contract(self):
        self.feedback(counted("x"))
        self.assertEqual(self.feedback(counted("x", "z")), {"compared_with": "edit-check", "format": "json",
                         "new": 1, "repeated": 1, "no_longer_listed": 0, "first_new_positions_1based": [2]})

    def test_group_identity_includes_backend_even_when_rows_are_reordered(self):
        one = counted("repeat", "old-secret", backend="sensitive-name")
        two = counted("repeat", backend="second", size=7)
        self.feedback(grouped(one, two), "baseline")
        delta = self.feedback(grouped(counted("old-secret", "repeat", backend="second", size=7),
                                      counted("repeat", backend="sensitive-name")))
        self.assertEqual(delta, {"compared_with": "baseline", "format": "json_backends",
            "new": 1, "repeated": 2, "no_longer_listed": 1, "changed_backends": [
                {"position_1based": 1, "new": 1, "repeated": 1, "no_longer_listed": 0},
                {"position_1based": 2, "new": 0, "repeated": 1, "no_longer_listed": 1}]})
        self.assertNotIn("sensitive-name", json.dumps(delta))
        self.assertNotIn("old-secret", json.dumps(delta))

    def test_inconsistent_counts_missing_names_duplicates_and_partial_results_break_chain(self):
        base = counted("x", hidden=1)
        group = counted("x", backend="first")
        full = grouped(group, counted("y", backend="second"))
        for source, invalid in (
            (base, [{**base, k: v} for k, v in (
                ("passed", True), ("other_failures", False), ("other_failures", -1), ("schema", True),
                ("skipped", 1), ("checks_passed", 5), ("collected", True), ("failed", ["[REDACTED]"]),
                ("valid", False), ("backends", []), ("pytest_returncode", 2))]
             + [counted("same", "same", hidden=1), counted(hidden=2, skipped=1, checks_passed=5),
                counted("x", hidden=2, size=2), counted("x", hidden=1, size=9)]),
            (full, [{**full, k: v} for k, v in (
                ("valid", False), ("valid", 1), ("passed", True), ("checks_passed", 16), ("schema", "1"),
                ("backends", []), ("backends", [group, False]), ("failed", ["f"]))]
             + [grouped(group, group), grouped(group), grouped(counted("x", backend="[check path]")),
                grouped(group, counted("x", backend="second", hidden=1)),
                grouped(group, counted("x", backend="third")),
                grouped(group, counted("x", backend="second", size=9))])
        ):
            for data in invalid:
                with self.subTest(data=data):
                    self.feedback(source)
                    self.assertIsNone(self.feedback(data))
                    self.assertIsNone(self.feedback(source))
            for fields in ({"returncode": 0}, {"approved": False}, {"timed_out": True},
                           {"output_context_truncated": True}, {"output": '{"passed":false,' + json.dumps(source)[1:]}):
                self.feedback(source)
                self.assertIsNone(self.feedback(source, **fields))
                self.assertIsNone(self.feedback(source))

    def test_does_not_consume_output_budget_or_claim_success(self):
        data = counted("x", hidden=1)
        self.feedback(data)
        self.agent.config = replace(self.config, max_output=256)
        self.assertIsNone(self.feedback(data))
        self.agent.config = self.config
        self.assertEqual(self.feedback(data)["listed_repeated"], 1)

    def test_backend_limits_apply_to_whole_report(self):
        for count, failures, allowed in ((16, 8, True), (17, 1, False), (16, 9, False)):
            rows = [counted(*map(str, range(failures)), size=10, backend=str(i))
                    for i in range(count)]
            self.feedback(grouped(*rows))
            delta = self.feedback(grouped(*reversed(rows)))
            if allowed:
                self.assertEqual((delta["repeated"], delta["changed_backends"]), (128, []))
            else:
                self.assertIsNone(delta)

    def test_realistic_backend_shape_accepts_absence_of_other_failures(self):
        rows = [counted("failure", backend=key) for key in ("left", "right")]
        for row in rows:
            del row["other_failures"]
        self.feedback(grouped(*rows))
        rows[0].update(passed=True, checks_passed=8, failed=[])
        delta = self.feedback(grouped(*rows))
        self.assertEqual(delta["no_longer_listed"], 1)
        self.assertEqual(delta["changed_backends"][0]["position_1based"], 1)
        self.assertEqual(delta["repeated"], 1)

    def test_streamed_feedback_and_reproduction_card_follow_actual_check_results(self):
        for protocol in ("chat_completions", "messages", "responses"):
            with self.subTest(protocol=protocol):
                (self.root / "state").write_text("before", encoding="utf-8")
                before = json.dumps(counted("old", "kept"))
                after = json.dumps(counted("kept", hidden=1))
                (self.root / "checks.py").write_text(
                    "from pathlib import Path\n"
                    f"print({before!r} if Path('state').read_text() == 'before' else {after!r})\n"
                    "raise SystemExit(1)\n", encoding="utf-8")
                prompts, captured = [], []

                def inspect(payload):
                    delta = next(v["failure_delta"] for v in values(payload) if "failure_delta" in v)
                    self.assertEqual(delta["unlisted_now"], 1)
                    self.assertEqual(delta["compared_with"], "baseline")
                    return answer(protocol, True, text="Still failing")

                responses = [answer(protocol, True, calls=[("edit", "edit_file", {
                    "path": "state", "old": "before", "new": "after"})]), inspect]
                with backend(protocol, responses, captured, stream=True) as url:
                    cfg = replace(self.config, wire_api=protocol, base_url=url, stream=True, proxy="direct",
                                  check_before_task=True, check_after_edit=True, max_steps=2, max_context_bytes=32768)
                    with closing(Tools(cfg, lambda prompt: prompts.append(prompt) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        history, complete = agent.run("Check a small change")
                        self.assertFalse(complete)
                        self.assertEqual(len(captured), 2)
                        self.assertEqual(validate_history(history), history)
                        source = min(row["message"] for row in check_repro.catalog(cfg, history, 0)["failures"])
                        card = check_repro.card(cfg, history, source)
                        self.assertEqual(card["failure_delta"]["unlisted_now"], 1)
                        self.assertEqual(card["failure_delta"]["unlisted_before"], 0)
                        history, status = agent.verify(history, reproduction=source)
                        self.assertFalse(status["overall_acceptance"])
                        latest = check_repro.card(cfg, history, source)["latest_same_check"]["message"]
                        last = json.loads(history[latest - 1]["content"])
                        self.assertEqual(last["failure_delta"]["compared_with"], "selected_failure")
                        self.assertEqual(len(prompts), 5)
