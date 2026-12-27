"""Parallel read-only requests reserve bytes before dispatch and settle in proposal order."""
import copy
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sprig_agent.config import Config
from sprig_agent.session import SessionStore
from sprig_agent.usage_ledger import UsageLedger, UsagePersistenceError, usage_state
from sprig_agent.usage_limits import SessionLimitExceeded, limit_report
from tests.test_usage_ledger import measured, settle


def starts(*sizes):
    return [{"streamed": False, "request_bytes": n} for n in sizes]


class UsageGroupTests(unittest.TestCase):
    def test_start_is_atomic_and_enforces_remaining_count_bytes_including_fork(self):
        parent = UsageLedger()
        settle(parent, request_bytes=101)
        ledger = parent.fork()
        settle(ledger, request_bytes=200)
        before = ledger.snapshot()
        for limits in ({"max_session_requests": 3}, {"max_session_request_bytes": 999},
                       {"stop_after_session_tokens": 500}):
            with self.subTest(limits=limits), self.assertRaises(SessionLimitExceeded):
                ledger.begin_group(starts(301, 398), limits=limits)
            self.assertEqual(ledger.snapshot(), before)
        limits = {"max_session_requests": 4, "max_session_request_bytes": 1000}
        ledger.begin_group(starts(301, 398), limits=limits)
        pending = ledger.snapshot()
        self.assertEqual(pending["version"], 2)
        self.assertTrue(ledger.report()["pending_request"])
        self.assertEqual(ledger.report()["pending_requests"], 2)
        self.assertEqual([row["remaining"] for row in limit_report(pending, limits).values()], [0, 0])
        self.assertIsNone(limit_report(pending, {"stop_after_session_tokens": 500})["stop_after_session_tokens"]["remaining"])
        for op in (ledger.fork, lambda: ledger.begin(starts(1)[0]), lambda: ledger.begin_group(starts(1, 2))):
            with self.assertRaises(UsagePersistenceError):
                op()
        ledger.finish_group([measured(request_bytes=301), measured(request_bytes=398, outcome="error", http_status=503)])
        settled = ledger.snapshot()
        self.assertEqual(settled["version"], 1)
        self.assertIsNone(settled["pending"])
        self.assertEqual(settled["sequence"], 3)
        self.assertEqual([item["sequence"] for item in settled["recent"]], [1, 2, 3])
        self.assertEqual(settled["counts"]["outcomes"], {"success": 2, "cancelled": 0, "error": 1})
        self.assertEqual([row["remaining"] for row in limit_report(settled, limits).values()], [0, 0])

    def test_loss_of_process_turns_every_reservation_into_uncertainty_exactly_once(self):
        ledger = UsageLedger()
        settle(ledger)
        ledger.begin_group(starts(200, 300, 400, 500))
        data = ledger.snapshot()
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory).resolve()
            work = parent / "workspace"
            work.mkdir()
            store = SessionStore(parent / "sessions", Config(work, "fixture"))
            messages = [{"role": "system", "content": "system"}, {"role": "user", "content": "task"}]
            try:
                store.save("task", messages, usage=data)
                store.load("task")
                restored = UsageLedger(store.loaded_usage)
                store.save("task", messages, usage=restored.snapshot())
                store.load("task")
                again = UsageLedger(store.loaded_usage)
            finally:
                store.close()
        self.assertEqual(again.snapshot(), restored.snapshot())
        self.assertEqual(again.snapshot()["version"], 1)
        self.assertEqual(again.report()["uncertain_requests"], 4)
        self.assertEqual(again.report()["attempts"], 1)
        with self.assertRaises(SessionLimitExceeded):
            again.begin(starts(1)[0], limits={"max_session_requests": 5})
        with self.assertRaises(SessionLimitExceeded):
            again.begin(starts(1)[0], limits={"max_session_request_bytes": 999999})
        settle(again)
        self.assertEqual([item["sequence"] for item in again.snapshot()["recent"]], [1, 6])

    def test_invalid_order_missing_receipts_and_corrupt_pending_data_never_settle(self):
        ledger = UsageLedger()
        settle(ledger)
        for items in ([], starts(2), starts(*range(5)), starts(1, True), starts(1, -1)):
            with self.assertRaises(ValueError):
                ledger.begin_group(items)
        ledger.begin_group(starts(21, 22))
        original = ledger.snapshot()
        for items in ([measured(request_bytes=22), measured(request_bytes=21)], [measured(request_bytes=21)],
                      [measured(request_bytes=21), measured(streamed=True, request_bytes=22)]):
            with self.assertRaises(ValueError):
                ledger.finish_group(items)
            self.assertEqual(ledger.snapshot(), original)
        for location, value in ((["version"], 1), (["pending", 0, "sequence"], 1),
                                (["pending", 1, "streamed"], None), (["pending", 1, "request_bytes"], -1),
                                (["pending", 0, "raw"], "body"), (["recent", 0, "sequence"], 2),
                                (["pending"], None), (["pending"], original["pending"][0])):
            broken = copy.deepcopy(original)
            current = broken
            for key in location[:-1]:
                current = current[key]
            current[location[-1]] = value
            with self.assertRaises(ValueError):
                usage_state(broken)

    def test_cancelled_before_delivery_releases_reserved_bytes_but_keeps_numeric_outcome(self):
        ledger = UsageLedger()
        ledger.begin_group(starts(201, 202))
        before_send = measured(attempted=False, outcome="cancelled", request_bytes=0, response_bytes=0,
                               elapsed_ms=None, http_status=None, usage=None, finish_reason=None)
        ledger.finish_group([measured(request_bytes=201), before_send])
        state = ledger.snapshot()
        self.assertEqual(state["counts"]["attempts"], 1)
        self.assertEqual(state["counts"]["not_attempted"], 1)
        self.assertEqual(state["counts"]["request_bytes"], 201)
        self.assertEqual(state["uncertain"], 0)
        self.assertEqual(state["recent"][-1]["record"]["outcome"], "cancelled")
