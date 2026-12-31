"""Concurrent model requests, serialized approvals, bounded read-only child contexts."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.filesystem import Directory
from sprig_agent.provider import Provider, ProviderError
from sprig_agent.session import validate_history
from sprig_agent.settings import load_settings, public_config
from sprig_agent.tools import Tools
from sprig_agent.usage_ledger import UsagePersistenceError
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


def proposals(count=2, requests=2):
    return [(f"job{i}", "explore", {"task": f"Look at unit-{i}", "path": f"unit-{i}", "requests": requests})
            for i in range(count)]


def reports(history):
    return [json.loads(row["content"]) for row in history if row["role"] == "tool"]


def which(body):
    data = json.dumps(body)
    return next(i for i in range(4) if f"Look at unit-{i}" in data)


class ParallelExplorationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve() / "project"
        self.work.mkdir()
        for i in range(4):
            sub = self.work / f"unit-{i}"
            sub.mkdir()
            (sub / "file.txt").write_bytes(f"private-source-{i}".encode())
            (sub / "AGENTS.md").write_bytes(f"private-rule-{i}".encode())
        self.config = Config(self.work, "fixture", proxy="direct", explore_enabled=True,
                             explore_parallelism=2, max_steps=2, base_url="http://127.0.0.1:1")

    def test_trusted_config_changes_the_session_binding_without_turning_on_explore(self):
        base = replace(self.config, explore_parallelism=1)
        self.assertNotIn("explore_parallelism", base.binding())
        self.assertEqual(self.config.binding()["explore_parallelism"], 2)
        for wrong in (True, 0, 5, 1.0, "2"):
            with self.assertRaises(ValueError):
                replace(base, explore_parallelism=wrong)
        with Directory(self.work.parent) as private:
            private.write_new("user.toml", b"[profiles.dev.execution]\nexplore_parallelism=4\n", private=True)
        settings = load_settings(self.work.parent / "user.toml")
        cfg, info = settings.resolve({"model": "fixture", "profile": "dev", "workdir": str(self.work)}, {})
        self.assertFalse(cfg.explore_enabled)
        self.assertEqual(public_config(cfg, info)["explore"]["parallelism"], 4)
        self.assertNotIn("explore_parallelism", cfg.binding())
        with Directory(self.work) as directory:
            directory.write_new("project.toml", b"[execution]\nexplore_parallelism=3\n", private=True)
        with self.assertRaisesRegex(ValueError, "project configuration cannot change execution"):
            settings.with_project(self.work / "project.toml")

    def test_byte_capped_http_overlaps_in_two_waves_but_approvals_and_checkpoints_stay_on_owner(self):
        owner = threading.get_ident()
        for api in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(protocol=api, stream=stream):
                    gate = threading.Barrier(2, timeout=5)
                    approved, captured, combined, failed, states, events = [], [], [], [], [], []

                    def approve(text):
                        self.assertEqual(threading.get_ident(), owner)
                        self.assertEqual(len(captured), 1)
                        approved.append(text)
                        return True

                    def checkpoint(history):
                        self.assertEqual(threading.get_ident(), owner)
                        states.append(agent.usage_ledger.snapshot())

                    def child(body):
                        i = which(body)
                        try:
                            gate.wait()
                        except threading.BrokenBarrierError:
                            failed.append(i)
                        combined.append((i, json.dumps(body)))
                        if body.get("tools"):
                            return answer(api, stream, calls=[
                                ("read", "read_file", {"path": f"unit-{i}/file.txt"}),
                                ("outside", "read_file", {"path": f"unit-{1-i}/file.txt"}),
                                ("command", "run", {"argv": ["never-execute"]})])
                        return answer(api, stream, text=f"unit-{i}/file.txt:1 observed")

                    replies = [answer(api, stream, calls=proposals()), *[child] * 4,
                               answer(api, stream, text="Done")]
                    with backend(api, replies, captured, stream=stream) as url:
                        cfg = replace(self.config, wire_api=api, stream=stream, base_url=url,
                                      max_session_requests=6, max_session_request_bytes=2_000_000)
                        with closing(Tools(cfg, approve)) as tools:
                            agent = Agent(cfg, Provider(cfg), tools, lambda _: None, checkpoint=checkpoint,
                                          on_event=events.append)
                            history, done = agent.run("parent-only-instruction")
                            self.assertEqual(tools.read_versions.snapshot(), ())
                    self.assertTrue(done)
                    self.assertEqual(failed, [])
                    self.assertEqual(len(approved), 2)
                    self.assertEqual(len(captured), 6)
                    self.assertEqual(len([x for x in states if x["version"] == 2]), 2)
                    for i, body in combined:
                        self.assertNotIn(f"private-source-{1-i}", body)
                        self.assertIn(f"private-rule-{i}", body)
                        self.assertNotIn(f"private-rule-{1-i}", body)
                        self.assertNotIn("parent-only-instruction", body)
                        if "private-source-" in body:
                            self.assertNotIn("read_id", body)
                            self.assertIn(f"private-source-{i}", body)
                            self.assertIn("outside the approved", body)
                            self.assertIn("only workspace inspection", body)
                    self.assertEqual(sum("private-source-" in body for _, body in combined), 2)
                    self.assertEqual([item["model_calls"] for item in reports(history)], [2, 2])
                    self.assertEqual([item["findings"] for item in reports(history)],
                                     [f"unit-{i}/file.txt:1 observed" for i in range(2)])
                    self.assertEqual(len({item["investigation_id"] for item in reports(history)}), 2)
                    self.assertEqual(history, validate_history(history))
                    self.assertNotIn("private-source-", json.dumps(history))
                    self.assertNotIn("private-source-", json.dumps(captured[-1]["body"]))
                    self.assertEqual(agent.session_limits()["max_session_requests"]["remaining"], 0)
                    for totals in (agent.usage_ledger.report(), agent.provider.measurements.report()):
                        self.assertEqual(totals["attempts"], 6)
                        self.assertEqual(totals["request_bytes"], sum(item["bytes"] for item in captured))
                    self.assertEqual(len([ev for ev in events if ev.phase == "approval" and ev.outcome == "approved"]), 2)

    def test_child_token_breakdowns_stay_local_without_blocking_group_settlement(self):
        from tests.test_streaming import chunk, sse
        for api in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(protocol=api, stream=stream):
                    if api == "chat_completions":
                        usage = {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12,
                                 "prompt_tokens_details": {"cached_tokens": 4}}
                        child = (sse(chunk({"content": "OK"}, "stop"), {"choices": [], "usage": usage})
                                 if stream else {"choices": [{"finish_reason": "stop",
                                      "message": {"role": "assistant", "content": "OK"}}], "usage": usage})
                    else:
                        child = answer(api, stream, "OK")
                        if api == "messages":
                            child["usage"].update(input_tokens=5, cache_read_input_tokens=4)
                        else:
                            child["usage"]["input_tokens_details"] = {"cached_tokens": 4}
                    responses = [answer(api, stream, calls=proposals(requests=1)), child, child,
                                 answer(api, stream, "Done")]
                    captured = []
                    with backend(api, responses, captured, stream=stream) as url:
                        cfg = replace(self.config, base_url=url, wire_api=api, stream=stream,
                                      max_session_requests=4, max_session_request_bytes=500000)
                        with closing(Tools(cfg, lambda _: True)) as tools:
                            agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                            _, done = agent.run("Inspect both")
                    self.assertTrue(done)
                    self.assertEqual(len(captured), 4)
                    self.assertFalse(agent.usage_ledger.blocked)
                    saved = agent.usage_ledger.snapshot()
                    self.assertIsNone(saved["pending"])
                    self.assertNotIn("token_details", json.dumps(saved))
                    self.assertNotIn("first_tool_ms", json.dumps(saved))
                    current = agent.provider.measurements.report()
                    self.assertEqual(current["token_details"]["cache_read_input_tokens"]["reported_sum"], 8)
                    self.assertEqual(sum("token_details" in q for q in current["recent"]), 2)
                    self.assertEqual(agent.usage_ledger.report()["attempts"], 4)

    def test_a_declined_scope_sends_nothing_and_siblings_cannot_repeat_the_offer(self):
        captured, approvals = [], []
        api = "messages"
        calls = proposals(requests=1)
        replies = [answer(api, False, calls=calls), answer(api, False, text="observed"),
                   answer(api, False, calls=[("again", *calls[0][1:])]), answer(api, False, text="Done")]
        with backend(api, replies, captured) as url:
            cfg = replace(self.config, wire_api=api, base_url=url, stream=False, max_steps=3)
            with closing(Tools(cfg, lambda text: approvals.append(text) or len(approvals) == 2)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                history, done = agent.run("Inspect")
        self.assertTrue(done)
        self.assertEqual(len(approvals), 2)
        self.assertEqual(len(captured), 4)
        self.assertEqual(which(captured[1]["body"]), 1)
        self.assertNotIn("unit-0", json.dumps(captured[1]["body"]))
        self.assertEqual(reports(history)[0], {"approved": False, "model_calls": 0})
        self.assertEqual(reports(history)[1]["findings"], "observed")
        self.assertIn("already offered", reports(history)[2]["error"])
        self.assertTrue(agent.had_rejected_action)

    def test_four_proposals_are_ordered_and_one_provider_error_does_not_erase_other_findings(self):
        api = "responses"
        captured, approvals, arrivals = [], [], []
        barrier = threading.Barrier(4, timeout=5)
        sent = [threading.Event() for _ in range(4)]

        def respond(body):
            i = which(body)
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                return 500, {}
            if i < 3:
                sent[i + 1].wait(5)
            arrivals.append(i)
            sent[i].set()
            if i == 2:
                return 503, {"error": {"message": "upstream private detail"}}
            return answer(api, False, text=f"report {i}")

        replies = [answer(api, False, calls=proposals(4, 1)), *[respond] * 4, answer(api, False, text="Done")]
        with backend(api, replies, captured) as url:
            cfg = replace(self.config, base_url=url, wire_api=api, stream=False, retry_attempts=2, explore_parallelism=4)
            with closing(Tools(cfg, lambda text: approvals.append(text) or True)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                history, done = agent.run("Inspect")
        self.assertTrue(done)
        self.assertEqual(arrivals, [3, 2, 1, 0])
        self.assertEqual(len(approvals), 4)
        self.assertEqual(len(captured), 6)
        self.assertEqual([row.get("findings") for row in reports(history)], ["report 0", "report 1", None, "report 3"])
        self.assertEqual(reports(history)[2]["status"], "incomplete")
        self.assertNotIn("upstream private detail", json.dumps(history))
        usage = agent.usage_ledger.report()
        self.assertEqual(usage["outcomes"], {"success": 5, "error": 1, "cancelled": 0})
        self.assertEqual([row["record"]["http_status"] for row in usage["recent"]], [200, 200, 200, 503, 200, 200])

    def test_group_above_cap_never_requests_approval_and_default_is_still_one(self):
        for cap, sent in ((1, 1), (2, 0)):
            captured, approvals = [], []
            proposal = answer("messages", False, calls=proposals(3, 1))
            responses = [proposal] + [answer("messages", False, text="report")] * sent + [answer("messages", False, text="Done")]
            with self.subTest(cap=cap), backend("messages", responses, captured) as url:
                cfg = replace(self.config, base_url=url, wire_api="messages", stream=False, explore_parallelism=cap)
                with closing(Tools(cfg, lambda text: approvals.append(text) or True)) as tools:
                    history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Check")
                self.assertEqual(len(captured), sent + 2)
                self.assertEqual(len(approvals), sent)
                self.assertTrue(done)
                self.assertEqual(len(reports(history)), 3)
                if not sent:
                    self.assertTrue(all(row["skipped"] for row in reports(history)))

    def test_reserve_reporting_turns_and_parent_before_any_group_approval(self):
        for cap in (4, 5, 6):
            captured, approvals = [], []
            api = "messages"
            replies = [answer(api, False, calls=proposals(requests=3))]
            if cap == 6:
                replies.extend([answer(api, False, calls=[("ls", "list_files", {})])] * 2)
                replies.extend([answer(api, False, text="review")] * 2)
            replies.append(answer(api, False, text="Done"))
            with self.subTest(cap=cap), backend(api, replies, captured) as url:
                cfg = replace(self.config, base_url=url, wire_api=api, stream=False, max_session_requests=cap)
                with closing(Tools(cfg, lambda text: approvals.append(text) or True)) as tools:
                    history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Inspect")
                self.assertTrue(done)
                self.assertEqual(len(captured), 6 if cap == 6 else 2)
                self.assertEqual(len(approvals), 2 if cap == 6 else 0)
                if cap == 6:
                    self.assertTrue(all("Up to 2 extra" in text for text in approvals))
                    self.assertEqual([item["model_calls"] for item in reports(history)], [2, 2])
                else:
                    self.assertTrue(all("insufficient" in item["error"] for item in reports(history)))

    def test_an_uncertain_group_checkpoint_never_permits_a_later_request(self):
        for phase in ("start", "finish"):
            api = "messages"
            states, captured = [], []
            replies = [answer(api, False, calls=proposals(requests=1)), *[answer(api, False, text="child")] * 2]

            def checkpoint(history):
                state = agent.usage_ledger.snapshot()
                if (phase == "start" and state["version"] == 2 or
                        phase == "finish" and state["counts"]["attempts"] == 3):
                    raise OSError("private storage failure")
                states.append(state)

            with self.subTest(phase=phase), backend(api, replies, captured) as url:
                cfg = replace(self.config, base_url=url, wire_api=api, stream=False)
                with closing(Tools(cfg, lambda _: True)) as tools:
                    agent = Agent(cfg, Provider(cfg), tools, lambda _: None, checkpoint=checkpoint)
                    with self.assertRaises(UsagePersistenceError):
                        agent.run("Inspect")
                self.assertTrue(agent.usage_ledger.blocked)
                self.assertEqual(len(captured), 1 if phase == "start" else 3)
                if phase == "finish":
                    self.assertEqual(len(states[-1]["pending"]), 2)

    def test_reported_token_threshold_serializes_children_and_stops_before_the_next_send(self):
        api = "responses"
        captured, states = [], []
        replies = [answer(api, False, calls=proposals(requests=1)), answer(api, False, text="report")]
        with backend(api, replies, captured) as url:
            cfg = replace(self.config, wire_api=api, base_url=url, stream=False, stop_after_session_tokens=24)
            with closing(Tools(cfg, lambda _: True)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None,
                              checkpoint=lambda _: states.append(agent.usage_ledger.snapshot()))
                with self.assertRaisesRegex(ProviderError, "stop_after_session_tokens"):
                    agent.run("Inspect")
        self.assertEqual(len(captured), 2)
        self.assertEqual(which(captured[1]["body"]), 0)
        self.assertTrue(all(state["version"] == 1 for state in states))
        self.assertEqual(agent.usage_ledger.report()["attempts"], 2)
        self.assertEqual(agent.session_limits()["stop_after_session_tokens"]["remaining"], 0)

    def test_directory_revoked_by_second_approval_is_not_sent_and_never_reuses_its_handle(self):
        captured, approvals = [], []

        def approve(text):
            approvals.append(text)
            if len(approvals) == 2:
                (self.work / ".sprigignore").write_bytes(b"unit-0/\n")
            return True

        api = "messages"
        replies = [answer(api, False, calls=proposals(requests=1)), answer(api, False, text="second"),
                   answer(api, False, text="Done")]
        with backend(api, replies, captured) as url:
            cfg = replace(self.config, base_url=url, wire_api=api, stream=False)
            with closing(Tools(cfg, approve)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                history, done = agent.run("Inspect")
        self.assertTrue(done)
        self.assertEqual(len(approvals), 2)
        self.assertEqual(len(captured), 3)
        self.assertEqual(which(captured[1]["body"]), 1)
        first, second = reports(history)
        self.assertEqual(first["model_calls"], 0)
        self.assertEqual(first["status"], "incomplete")
        self.assertEqual(second["findings"], "second")
        self.assertFalse(agent.usage_ledger.report()["pending_request"])

    def test_steer_during_first_approval_stops_remaining_offers_and_sends_no_child_request(self):
        captured, approvals, guidance = [], [], []

        def approve(text):
            approvals.append(text)
            guidance.append("User now wants a short answer")
            return True

        def receive():
            tasks = guidance[:]
            guidance.clear()
            return tasks

        api = "messages"
        replies = [answer(api, False, calls=proposals(requests=1)), answer(api, False, text="Done")]
        with backend(api, replies, captured) as url:
            cfg = replace(self.config, base_url=url, wire_api=api, stream=False)
            with closing(Tools(cfg, approve)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None, receive_input=receive,
                              steering_ids=lambda: frozenset(guidance))
                history, done = agent.run("Inspect")
        self.assertTrue(done)
        self.assertEqual(len(approvals), 1)
        self.assertEqual(len(captured), 2)
        self.assertIn("User now wants", json.dumps(captured[-1]["body"]))
        self.assertEqual([item["model_calls"] for item in reports(history)], [0, 0])
        self.assertEqual(history, validate_history(history))
        self.assertEqual(agent.usage_ledger.report()["attempts"], 2)

    def test_user_cancellation_joins_all_children_and_settles_requests_before_returning(self):
        api = "messages"
        captured, states = [], []
        cancel = threading.Event()
        started = threading.Barrier(2, timeout=5)
        release = threading.Event()

        def respond(body):
            try:
                started.wait()
                cancel.set()
            except threading.BrokenBarrierError:
                return 500, {}
            release.wait(4)
            return answer(api, False, text="stale")

        replies = [answer(api, False, calls=proposals(requests=1)), respond, respond]
        with backend(api, replies, captured) as url:
            cfg = replace(self.config, base_url=url, wire_api=api, stream=False)
            try:
                with closing(Tools(cfg, lambda _: True, cancel_event=cancel)) as tools:
                    agent = Agent(cfg, Provider(cfg), tools, lambda _: None, cancel_event=cancel,
                                  checkpoint=lambda _: states.append(agent.usage_ledger.snapshot()))
                    with self.assertRaises(KeyboardInterrupt):
                        agent.run("Inspect")
            finally:
                release.set()
        self.assertEqual(len(captured), 3)
        self.assertIsNone(states[-1]["pending"])
        self.assertEqual(states[-1]["counts"]["outcomes"]["cancelled"], 2)
        self.assertFalse(any(thread.name.startswith("sprig-explore") for thread in threading.enumerate()))

    def test_parallel_reports_split_the_actual_remaining_request_budget(self):
        for api in ("chat_completions", "messages", "responses"):
            captured, approvals = [], []
            long_text = 'result " \\ 🤖\t' * 1200
            replies = [answer(api, False, calls=proposals(4, 1)),
                       *[answer(api, False, text=long_text)] * 4, answer(api, False, text="Done")]
            with self.subTest(protocol=api), backend(api, replies, captured) as url:
                cfg = replace(self.config, wire_api=api, base_url=url, stream=False, max_context_bytes=16384,
                              explore_parallelism=4)
                with closing(Tools(cfg, lambda text: approvals.append(text) or True)) as tools:
                    history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Inspect" + "z" * 4000)
                self.assertTrue(done)
                self.assertEqual(len(approvals), 4)
                self.assertEqual(len(captured), 6)
                self.assertTrue(all(item["bytes"] <= 16384 for item in captured))
                for result in reports(history):
                    self.assertTrue(result["truncated"])
                    self.assertTrue(long_text.startswith(result["findings"]))
                    self.assertIn(result, list(values(captured[-1]["body"])))

    def test_overlapping_resume_ids_do_not_allow_conflicting_successors(self):
        api = "messages"
        captured = []
        args = {"task": "continue", "resume": "a" * 32, "requests": 1}
        replies = [answer(api, False, calls=[("z", "explore", args), ("y", "explore", args)]),
                   answer(api, False, text="Done")]
        with backend(api, replies, captured) as url:
            cfg = replace(self.config, wire_api=api, base_url=url, stream=False)
            with closing(Tools(cfg, self.fail)) as tools:
                history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Continue")
        self.assertTrue(done)
        self.assertEqual(len(captured), 2)
        self.assertTrue(all(row["skipped"] and "only once" in row["error"] for row in reports(history)))

    def test_combined_byte_limit_applies_before_either_worker_sends(self):
        api = "messages"
        initial = answer(api, False, calls=proposals(requests=1))
        captured = []
        with backend(api, [initial, *[answer(api, False, text="report")] * 2,
                           answer(api, False, text="Done")], captured) as url:
            cfg = replace(self.config, wire_api=api, base_url=url, stream=False)
            with closing(Tools(cfg, lambda _: True)) as tools:
                Agent(cfg, Provider(cfg), tools, lambda _: None).run("Inspect")
        budget = sum(item["bytes"] for item in captured[:3]) - 1
        observed, frozen = [], []
        with backend(api, [initial, answer(api, False, text="No report")], observed) as url:
            cfg = replace(cfg, base_url=url, max_session_request_bytes=budget)
            with closing(Tools(cfg, lambda _: True)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None,
                              checkpoint=lambda m: frozen.append(list(m)))
                try:
                    agent.run("Inspect")
                except ProviderError as error:
                    self.assertEqual(error.code, "session_limit")
        self.assertLessEqual(sum(item["bytes"] for item in observed), budget)
        self.assertFalse(any("Approved directory:" in json.dumps(item["body"]) for item in observed))
        self.assertTrue(any(len(reports(history)) == 2 for history in frozen))
        self.assertTrue(all("session limit" in row["error"] and row["model_calls"] == 0 for row in reports(frozen[-1])))
        self.assertFalse(agent.usage_ledger.report()["pending_request"])


class ParallelExplorationTuiTests(unittest.IsolatedAsyncioTestCase):
    async def test_enter_steers_both_live_requests_and_receipts_survive_reopening(self):
        from textual.widgets import TextArea
        from sprig_agent.tui import ApprovalScreen, SprigApp
        from tests.test_tui import TuiTests

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "repo"
            for i in range(2):
                (root / f"unit-{i}").mkdir(parents=True)
            api = "chat_completions"
            captured = []
            release = threading.Event()

            def await_steering(body):
                release.wait(12)
                return answer(api, False, text="stale child report")

            replies = [answer(api, False, calls=proposals(requests=1)), await_steering, await_steering,
                       answer(api, False, text="Following new instructions")]
            with backend(api, replies, captured) as url:
                cfg = Config(root, "fixture", proxy="direct", base_url=url, stream=False,
                             max_steps=2, explore_enabled=True, explore_parallelism=2)
                app = SprigApp(cfg, provider=Provider(cfg), session_dir=root.parent / "sessions",
                               save_session="parallel")
                try:
                    async with app.run_test(size=(100, 32)) as pilot:
                        editor = app.query_one("#task", TextArea)
                        editor.load_text("Inspect the two modules")
                        editor.focus()
                        await pilot.press("enter")
                        for i in range(2):
                            await TuiTests.until(self, pilot, lambda: isinstance(app.screen, ApprovalScreen)
                                                 and f"unit-{i}" in app.screen.description)
                            self.assertEqual(len(captured), 1)
                            approve = app.screen.query_one("#approve")
                            approve.focus()
                            await TuiTests.until(self, pilot, lambda: app.screen.focused is approve)
                            await pilot.press("enter")
                        await TuiTests.until(self, pilot, lambda: len(captured) == 3)
                        self.assertTrue(app.busy)
                        editor.load_text("Stop investigating and answer briefly")
                        editor.focus()
                        await pilot.press("enter")
                        await TuiTests.until(self, pilot, lambda: not app.busy and len(captured) == 4)
                        self.assertFalse(release.is_set())
                        self.assertIn("Stop investigating", json.dumps(captured[-1]["body"]))
                        self.assertNotIn("stale child report", json.dumps(app.messages))
                        self.assertEqual([row["status"] for row in reports(app.messages)], ["incomplete"] * 2)
                        self.assertEqual(app.store.load("parallel"), validate_history(app.messages))
                        self.assertIsNone(app.store.loaded_usage["pending"])
                        self.assertEqual(app.store.loaded_usage["counts"]["outcomes"]["cancelled"], 2)
                        self.assertFalse(app.pending_tasks)
                finally:
                    release.set()
                    app.close()
