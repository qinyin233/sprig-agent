"""Check feedback is advisory, bounded and derived from complete reports only."""

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import unittest

from sprig_agent import check_repro
from sprig_agent.agent import Agent
from sprig_agent.check_failures import failure_delta, failure_list
from sprig_agent.config import Config
from sprig_agent.context import prepare_context, request_size
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_named_reads import call
from tests.test_native_protocols import backend


def result(text, code=1, **extra):
    return {"approved": True, "returncode": code, "output": text, **extra}


def report(*names, **extra):
    return result(json.dumps({"passed": not names, "failed": names, "collected": 642,
                              "checks_passed": 642 - len(names), "skipped": 0, **extra}), int(bool(names)))


class FailureListTests(unittest.TestCase):
    def test_structured_reports_track_cases_not_just_change_in_count(self):
        previous = failure_list(report("a", "b", "c", "d", "e", "options[-f]", "options[--foo]"))
        current = failure_list(report("options[--foo]", "options[-f]"))
        self.assertEqual(failure_delta(previous, current),
                         {"format": "json", "repeated": 2, "new": 0, "no_longer_listed": 5})
        mixed = failure_list(report("options[-f]", "new"))
        self.assertEqual(failure_delta(current, mixed), {"format": "json", "repeated": 1, "new": 1,
                         "no_longer_listed": 1, "first_new_positions_1based": [2]})
        self.assertEqual(failure_delta(mixed, failure_list(report()))["no_longer_listed"], 2)
        self.assertIsNone(failure_delta(failure_list(report()), failure_list(report())))

    def test_pytest_uses_only_complete_summary_and_ignores_traceback_text(self):
        text = ("FAILED other.py::irrelevant\n==== short test summary info ====\r\n"
                "FAILED tests/test_x.py::test_opt[--x] - AssertionError: 1 != 2\r\n"
                "FAILED tests/test_x.py::test_opt[-x] - AssertionError: 0 != 2\r\n"
                "===== 2 failed, 4 passed, 1 skipped, 2 warnings in 0.10s =====\r\n")
        summary = failure_list(result(text))
        self.assertEqual(summary, ("pytest", ("tests/test_x.py::test_opt[--x]", "tests/test_x.py::test_opt[-x]")))
        self.assertEqual(failure_delta(summary, failure_list(result("7 passed in 1.23s\n", 0)))["no_longer_listed"], 2)
        for malformed in (text.replace("2 failed", "3 failed"), text.replace("--x]", "..."),
                          text.replace("1 skipped", "1 error"), text.replace("short test summary info", "output")):
            self.assertIsNone(failure_list(result(malformed)))

    def test_untrusted_incomplete_masked_or_ambiguous_reports_are_ignored(self):
        for flag in ("output_truncated", "output_limited", "timed_out", "interrupted", "skipped", "cancelled",
                     "outcome", "context_elided", "output_context_truncated", "error"):
            self.assertIsNone(failure_list({**report("x"), flag: True}))
        for bad in (report("same", "same"), report("[REDACTED]"), report("x", other_failures=1),
                    report("x", checks_passed=640), report("x", pytest_returncode=2),
                    report("x", "y", passed=True), report("a" * 513), report({"id": 1}),
                    report(*(str(i) for i in range(129))), result('{"failed":[],"failed":["x"],"passed":false}'),
                    result('{"failed":["a"],"passed":false}', 0), {**report("x"), "approved": False},
                    result("[" * 100000), result("{" + "[" * 2500), result("no tests ran in 0.04s", 0)):
            self.assertIsNone(failure_list(bad))
        self.assertIsNone(failure_delta(failure_list(report("x")), failure_list(result("1 passed in 0.2s", 0))))


class CheckFeedbackTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.config = Config(self.root, "fixture", checks=((sys.executable, "-I", "-B", "check.py"),))

    def test_separate_working_directories_incomplete_check_and_output_limits(self):
        agent = Agent(self.config, None, None, lambda _: None)
        argv = self.config.checks[0]
        left, right = (argv, "left"), (argv, "right")
        def observe(command, data):
            return agent._check_feedback(command, "acceptance", data)
        self.assertNotIn("failure_delta", observe(left, report("left")))
        self.assertNotIn("failure_delta", observe(right, report("right")))
        self.assertEqual(observe(left, report("left"))["failure_delta"]["repeated"], 1)
        self.assertNotIn("failure_delta", observe(left, {"approved": False}))
        self.assertNotIn("failure_delta", observe(left, report("left")))
        before = report("right")
        agent.config = replace(self.config, max_output=256)
        self.assertEqual(observe(right, before), before)

    def test_optional_delta_yields_to_original_evidence_at_the_wire_limit(self):
        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "x" * 4100},
                    call("selected", "run_check", {"index": 1})]
        data = {**report("a"), "check": 1, "overall_acceptance": False,
                "failure_delta": {"format": "json", "new": 1, "repeated": 0, "no_longer_listed": 2}}
        messages.append({"role": "tool", "tool_call_id": "selected", "content": json.dumps(data)})
        for protocol in ("chat_completions", "responses", "messages"):
            cfg = replace(self.config, wire_api=protocol)
            cfg = replace(cfg, max_context_bytes=request_size(cfg, messages, []) - 1)
            selected, stats = prepare_context(cfg, messages, [], compact=False)
            self.assertTrue(stats["within_budget"])
            self.assertEqual(stats["changes"][0]["fields"], ["failure_delta"])
            self.assertEqual(json.loads(selected[-1]["content"]), {k: v for k, v in data.items() if k != "failure_delta"})
            self.assertEqual(json.loads(messages[-1]["content"]), data)

    def test_actual_unittest_rerun_card_compares_source_with_latest_only(self):
        script = self.root / "check.py"
        script.write_text("import unittest\nclass Tests(unittest.TestCase):\n"
                          "    def test_a(self): self.fail()\n    def test_b(self): raise RuntimeError()\n"
                          "unittest.main()\n", encoding="utf-8")
        approvals = []
        with closing(Tools(self.config, lambda prompt: approvals.append(prompt) or True)) as tools:
            agent = Agent(self.config, None, tools, lambda _: None)
            history, _ = agent.verify()
            source = check_repro.catalog(self.config, history, 0)["failures"][0]["message"]
            script.write_text(script.read_text(encoding="utf-8").replace("self.fail()", "pass"), encoding="utf-8")
            history, status = agent.verify(history, reproduction=source)
            self.assertEqual(status["verification"], "failed")
            self.assertFalse(status["overall_acceptance"])
            self.assertEqual(len(approvals), 2)
            card = check_repro.card(self.config, history, source)
            self.assertEqual(card["failure_delta"], {"format": "unittest", "new": 0,
                                                    "repeated": 1, "no_longer_listed": 1})
            self.assertIn("Reported test failures", check_repro.markdown(card))
            latest = json.loads(history[card["latest_same_check"]["message"] - 1]["content"])
            self.assertEqual(latest["failure_delta"], {"compared_with": "selected_failure", **card["failure_delta"]})
            self.assertNotIn("failure_delta", history[source - 1]["content"])

    def test_streamed_edit_recheck_repair_and_independent_acceptance(self):
        script = self.root / "check.py"
        script.write_text("import json\nfrom pathlib import Path\n"
                          "bad = {'before':['A','B'], 'partial':['B','C'], 'done':[]}[Path('state').read_text()]\n"
                          "print(json.dumps({'failed':bad,'passed':not bad}))\nraise SystemExit(int(bool(bad)))\n",
                          encoding="utf-8")
        for protocol in ("chat_completions", "messages", "responses"):
            with self.subTest(protocol=protocol):
                (self.root / "state").write_bytes(b"before")
                approvals, captured = [], []

                def edit(identity, old, new):
                    return answer(protocol, True, calls=[(identity, "edit_file", {
                        "path": "state", "old": old, "new": new})])

                def check(payload):
                    delta = next(v["failure_delta"] for v in values(payload) if "failure_delta" in v)
                    self.assertEqual(delta, {"format": "json", "compared_with": "baseline", "new": 1,
                                             "repeated": 1, "no_longer_listed": 1, "first_new_positions_1based": [2]})
                    return answer(protocol, True, calls=[("check", "run_check", {"index": 1})])

                def repair(payload):
                    numbered = next(v for v in values(payload) if v.get("check") == 1 and "failure_delta" in v)
                    self.assertEqual(numbered["failure_delta"]["compared_with"], "edit-check")
                    self.assertEqual(numbered["failure_delta"]["repeated"], 2)
                    self.assertFalse(numbered["overall_acceptance"])
                    return edit("fix", "partial", "done")

                responses = [edit("start", "before", "partial"), check, repair, answer(protocol, True, text="Done")]
                with backend(protocol, responses, captured, stream=True) as url:
                    cfg = replace(self.config, wire_api=protocol, base_url=url, stream=True, proxy="direct",
                                  check_after_edit=True, check_before_task=True, max_steps=4, max_context_bytes=32768)
                    with closing(Tools(cfg, lambda prompt: approvals.append(prompt) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        history, complete = agent.run("Repair failures")
                self.assertTrue(complete)
                self.assertEqual(len(approvals), 7)
                self.assertEqual(len(captured), 4)
                self.assertFalse(agent._check_reports)
                self.assertEqual(validate_history(history), history)
                self.assertEqual(history[-2]["sprig_check"], "acceptance")
                final_edit = next(json.loads(row["content"]) for row in history if row["role"] == "tool"
                                  and '"compared_with": "run_check"' in row["content"])
                self.assertEqual(final_edit["failure_delta"]["no_longer_listed"], 2)
