"""A fast, approved investigation can read and continue while another request is in flight."""
from contextlib import closing
from dataclasses import replace
import json
import threading
import unittest

from sprig_agent.agent import Agent
from sprig_agent.investigation_command import parse, run
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from sprig_agent.usage_ledger import UsageLedger, UsagePersistenceError
from sprig_agent.usage_limits import SessionLimitExceeded, limit_report
from tests import test_parallel_exploration as parallel
from tests.test_glob_protocols import answer
from tests.test_native_protocols import backend
from tests.test_usage_groups import starts
from tests.test_usage_ledger import measured
from tests.test_user_investigation import initial


def two_tasks():
    return parse("--path unit-0 --requests 2 Look at unit-0 --also --path unit-1 --requests 2 Look at unit-1")


class IndependentInvestigations(unittest.TestCase):
    setUp = parallel.ParallelExplorationTests.setUp

    def exercise(self, api, stream, direct):
        # The first task waits for the *second* request of the other task.
        # Checking the dependency instead of wall-clock timings also works on busy runners.
        captured, approvals, states, failed = [], [], [], []
        owner = threading.get_ident()
        continued = threading.Event()

        def approve(text):
            self.assertEqual(threading.get_ident(), owner)
            self.assertEqual(len(captured), 0 if direct else 1)
            approvals.append(text)
            return True

        def save(_):
            self.assertEqual(threading.get_ident(), owner)
            states.append(agent.usage_ledger.snapshot())

        def child(body):
            if parallel.which(body) == 0:
                if not continued.wait(5):
                    failed.append("fast task waited for slow task")
                return answer(api, stream, text="slow result")
            if body.get("tools"):
                return answer(api, stream, calls=[("read", "read_file", {"path": "unit-1/file.txt"})])
            continued.set()
            return answer(api, stream, text="fast result")

        replies = [child] * 3
        if not direct:
            replies = [answer(api, stream, calls=parallel.proposals()), *replies, answer(api, stream, text="done")]
        cap = 4 if direct else 6
        with backend(api, replies, captured, stream=stream) as url:
            cfg = replace(self.config, base_url=url, wire_api=api, stream=stream, max_session_requests=cap)
            with closing(Tools(cfg, approve)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None, checkpoint=save)
                if direct:
                    history, reports = run(agent, initial(), two_tasks())
                else:
                    history, done = agent.run("private-parent-question")
                    self.assertTrue(done)
                    reports = parallel.reports(history)
        self.assertEqual(failed, [])
        self.assertTrue(continued.is_set())
        self.assertEqual(len(approvals), 2)
        self.assertEqual(len(captured), cap - 1)
        self.assertEqual([row["findings"] for row in reports], ["slow result", "fast result"])
        self.assertEqual([row["model_calls"] for row in reports], [1, 2])
        self.assertEqual(validate_history(history), history)
        self.assertNotIn("private-source-", json.dumps(history))
        children = captured if direct else captured[1:-1]
        self.assertEqual(sum("private-source-1" in json.dumps(row["body"]) for row in children), 1)
        self.assertNotIn("private-source-0", json.dumps(children))
        self.assertNotIn("private-parent-question", json.dumps(children))
        self.assertEqual(agent.session_limits()["max_session_requests"]["remaining"], 1)
        self.assertEqual(agent.investigations.snapshot(), ())
        count = 1 if direct else 2
        overlap = next(state for state in states if state["counts"]["attempts"] == count and state["version"] == 2)
        self.assertEqual(UsageLedger(overlap).report()["uncertain_requests"], 2)
        self.assertIsNone(states[-1]["pending"])
        for report in (agent.usage_ledger.report(), agent.provider.measurements.report()):
            self.assertEqual(report["attempts"], cap - 1)
            self.assertEqual(report["request_bytes"], sum(row["bytes"] for row in captured))

    def test_direct_investigation_can_advance_independently(self):
        self.exercise("messages", True, True)

    def test_native_delegation_streaming_and_non_streaming_keep_proposal_order(self):
        for api in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(api=api, stream=stream):
                    self.exercise(api, stream, False)

    def test_checkpoint_failure_stops_the_fast_followup_and_leaves_only_durable_uncertainty(self):
        for phase in ("settle", "extend"):
            captured, saved = [], []
            api = "messages"
            waiting, release = threading.Event(), threading.Event()

            def child(body):
                if parallel.which(body) == 0:
                    waiting.set()
                    release.wait(5)
                    return answer(api, False, text="unpublished sibling")
                waiting.wait(5)
                return answer(api, False, calls=[("read", "read_file", {"path": "unit-1/file.txt"})])

            def save(_):
                state = agent.usage_ledger.snapshot()
                if state["counts"]["attempts"] == 1 and (phase == "settle" or state["version"] == 2):
                    release.set()
                    raise OSError("storage offline")
                saved.append(state)

            with self.subTest(phase=phase), backend(api, [child] * 2, captured) as url:
                cfg = replace(self.config, stream=False, base_url=url, wire_api=api)
                with closing(Tools(cfg, lambda _: True)) as tools:
                    agent = Agent(cfg, Provider(cfg), tools, lambda _: None, checkpoint=save)
                    try:
                        with self.assertRaises(UsagePersistenceError):
                            run(agent, None, two_tasks())
                    finally:
                        release.set()
            self.assertEqual(len(captured), 2)
            self.assertTrue(agent.usage_ledger.blocked)
            self.assertFalse(agent.investigations.snapshot())
            self.assertFalse(any(t.name.startswith("sprig-explore") for t in threading.enumerate()))
            restored = UsageLedger(saved[-1]).report()
            self.assertEqual(restored["uncertain_requests"], 2 if phase == "settle" else 1)
            self.assertEqual(restored["attempts"], 0 if phase == "settle" else 1)

    def test_stop_or_scope_change_after_fast_reply_is_honoured_before_delivery(self):
        for revoke in ("stop", "ignore", "steer"):
            captured, progress, guidance = [], [], set()
            waiting = threading.Event()
            release = threading.Event()
            api = "responses"

            def child(body):
                if parallel.which(body) == 0:
                    waiting.set()
                    release.wait(5)
                    return answer(api, True, text="slow")
                waiting.wait(5)
                if body.get("tools"):
                    return answer(api, True, calls=[("read", "read_file", {"path": "unit-1/file.txt"})])
                return answer(api, True, text="PRIVATE-REPLY")

            def save(_):
                state = agent.usage_ledger.snapshot()
                if state["counts"]["attempts"] == 2 and state["pending"] is not None:
                    first, second = agent.investigations.snapshot()
                    progress.append((first.phase, second.phase))
                    if revoke == "stop":
                        progress.append(agent.investigations.stop(second.key))
                    elif revoke == "ignore":
                        (self.work / ".sprigignore").write_bytes(b"unit-1/file.txt\n")
                    else:
                        guidance.add("switch task")
                    release.set()

            with self.subTest(revoke=revoke), backend(api, [child] * 3, captured, stream=True) as url:
                (self.work / ".sprigignore").unlink(missing_ok=True)
                cfg = replace(self.config, base_url=url, stream=True, wire_api=api)
                with closing(Tools(cfg, lambda _: True)) as tools:
                    agent = Agent(cfg, Provider(cfg), tools, lambda _: None, checkpoint=save,
                                  steering_ids=lambda: guidance.copy())
                    try:
                        history, rows = run(agent, initial(), two_tasks())
                    finally:
                        release.set()
            self.assertEqual(len(captured), 3)
            self.assertEqual(progress, [("request", "received"), True] if revoke == "stop"
                             else [("request", "received")])
            self.assertNotIn("PRIVATE-REPLY", repr((history, rows)))
            self.assertEqual(rows[1]["status"], "incomplete")
            self.assertEqual(rows[1]["model_calls"], 2)
            if revoke == "stop":
                self.assertEqual(rows[0]["findings"], "slow")
                self.assertIn("stopped", rows[1]["error"])
            if revoke == "steer":
                self.assertEqual(history, initial())
                self.assertTrue(all("superseded" in row["error"] for row in rows))
            self.assertFalse(agent.investigations.snapshot())


    def test_four_way_three_turn_batch_can_drain_three_tasks_before_the_slow_first_reply(self):
        api = "messages"
        captured, arrivals, failed = [], set(), []
        fixed = threading.Barrier(4, timeout=8)
        lock, release = threading.Lock(), threading.Event()

        def child(body):
            i = parallel.which(body)
            text = json.dumps(body)
            if not body.get("tools"):
                with lock:
                    arrivals.add(i)
                    if len(arrivals) == 3:
                        release.set()
                return answer(api, False, text=f"done-{i}")
            if f"private-source-{i}" in text:
                return answer(api, False, calls=[("ls", "list_files", {"path": f"unit-{i}"})])
            try:
                fixed.wait()
            except threading.BrokenBarrierError:
                failed.append("initial batch did not overlap")
            if i == 0:
                if not release.wait(8):
                    failed.append("a later request waited on the first task")
                return answer(api, False, text="done-0")
            return answer(api, False, calls=[("read", "read_file", {"path": f"unit-{i}/file.txt"})])

        tasks = parse(" --also ".join(
            f"--path unit-{i} --requests 3 Look at unit-{i}" for i in range(4)))
        with backend(api, [child] * 10, captured) as url:
            cfg = replace(self.config, stream=False, base_url=url, wire_api=api, explore_parallelism=4,
                          max_session_requests=12)
            with closing(Tools(cfg, lambda _: True)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                try:
                    history, reports = run(agent, None, tasks)
                finally:
                    release.set()
        self.assertEqual(failed, [])
        self.assertEqual(arrivals, {1, 2, 3})
        self.assertEqual(len(captured), 10)
        self.assertEqual([r["findings"] for r in reports], [f"done-{i}" for i in range(4)])
        self.assertEqual([r["model_calls"] for r in reports], [1, 3, 3, 3])
        self.assertEqual(validate_history(history), history)
        self.assertNotIn("private-source-", json.dumps(history))
        self.assertFalse(agent.investigations.snapshot())
        self.assertEqual(agent.session_limits()["max_session_requests"]["remaining"], 2)
        for row in captured:
            owner = parallel.which(row["body"])
            for i in range(4):
                if i != owner:
                    self.assertNotIn(f"private-source-{i}", json.dumps(row["body"]))
        observed = agent.usage_ledger.report()
        self.assertEqual(observed["attempts"], 10)
        self.assertFalse(observed["pending_request"])
        self.assertEqual(observed["request_bytes"], sum(row["bytes"] for row in captured))


class OutstandingReceipts(unittest.TestCase):
    def test_interleaved_finishes_retain_full_bytes_and_make_order_explicit(self):
        usage = UsageLedger()
        limits = {"max_session_requests": 6, "max_session_request_bytes": 210}
        usage.begin_group(starts(10, 20, 30, 40), limits=limits)
        usage.finish_ready([(0, measured(request_bytes=10)), (3, measured(request_bytes=40))])
        state = usage.snapshot()
        self.assertEqual([start["request_bytes"] for start in state["pending"]], [20, 30])
        self.assertEqual([start["sequence"] for start in state["pending"]], [3, 4])
        self.assertEqual([row["used"] for row in limit_report(state, limits).values()], [4, 100])
        for too_many, caps in ((starts(111), limits), (starts(5, 6), {"max_session_requests": 5}),
                               (starts(5), {"stop_after_session_tokens": 100})):
            with self.assertRaises(SessionLimitExceeded):
                usage.extend_group(too_many, limits=caps)
            self.assertEqual(usage.snapshot(), state)
        usage.extend_group(starts(50, 60), limits=limits)
        self.assertEqual([row["remaining"] for row in limit_report(usage.snapshot(), limits).values()], [0, 0])
        usage.finish_ready([(1, measured(request_bytes=30)), (2, measured(request_bytes=50)),
                            (3, measured(request_bytes=60))])
        saved = usage.snapshot()
        self.assertEqual(saved["version"], 1)
        self.assertEqual(saved["pending"]["request_bytes"], 20)
        restored = UsageLedger(saved)
        self.assertEqual(restored.report()["uncertain_requests"], 1)
        self.assertEqual(restored.report()["attempts"], 5)
        with self.assertRaises(SessionLimitExceeded):
            restored.begin(starts(1)[0], limits=limits)
        usage.finish_ready([(0, measured(request_bytes=20))])
        self.assertIsNone(usage.snapshot()["pending"])
        self.assertEqual(usage.report()["attempts"], 6)
        self.assertEqual(usage.report()["request_bytes"], 210)
        self.assertEqual([row["record"]["request_bytes"] for row in usage.report()["recent"]], [10, 40, 30, 50, 60, 20])
        self.assertEqual([row["sequence"] for row in usage.report()["recent"]], list(range(1, 7)))
        self.assertEqual(UsageLedger(usage.snapshot()).snapshot(), usage.snapshot())

    def test_partial_checkpoint_rejects_bad_positions_and_mismatched_receipts_atomically(self):
        usage = UsageLedger()
        usage.begin_group(starts(10, 20, 30))
        original = usage.snapshot()
        a, b = measured(request_bytes=10), measured(request_bytes=20)
        for invalid in ([], [(1, a)], [(-1, a)], [(True, b)], [(3, a)], [(0, a), (0, a)],
                        [(1, b), (0, a)], [(0, a), (1, measured(request_bytes=30))]):
            with self.subTest(entries=invalid), self.assertRaises(ValueError):
                usage.finish_ready(invalid)
            self.assertEqual(usage.snapshot(), original)
        for invalid in ([], starts(1, 2), starts(1, False), starts(0, 1, 2, 3)):
            with self.assertRaises(ValueError):
                usage.extend_group(invalid)
            self.assertEqual(usage.snapshot(), original)

    def test_only_a_live_group_can_continue_and_blocked_groups_do_not_reopen(self):
        usage = UsageLedger()
        for state in ("idle", "serial", "blocked"):
            if state == "serial":
                usage.begin(starts(1)[0])
            elif state == "blocked":
                usage.finish(measured(request_bytes=1))
                usage.begin_group(starts(1, 2))
                usage.blocked = True
            before = usage.snapshot()
            with self.assertRaises(UsagePersistenceError):
                usage.extend_group(starts(3))
            with self.assertRaises(ValueError):
                usage.finish_ready([(0, measured(request_bytes=1))])
            self.assertEqual(usage.snapshot(), before)
