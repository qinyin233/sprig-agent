"""A user's direct investigation needs no parent generation and stays out of its context."""
from contextlib import closing
from dataclasses import replace
import json
import threading
import unittest
from unittest.mock import Mock

from sprig_agent.agent import Agent
from sprig_agent.context import provider_messages
from sprig_agent.investigation_history import lookup, previous_report
from sprig_agent.provider import Provider
from sprig_agent.session import SessionError, SessionStore, validate_history
from sprig_agent.summary import public_message
from sprig_agent.tools import ToolError, Tools
from tests import test_parallel_exploration as parallel
from tests.test_exploration import chat_reply
from tests.test_glob_protocols import answer
from tests.test_native_protocols import backend


def initial():
    return [{"role": "system", "content": "system"},
            {"role": "user", "content": "parent-only-question"},
            {"role": "assistant", "content": "parent-only-reply"}]


class UserInvestigationTests(unittest.TestCase):
    setUp = parallel.ParallelExplorationTests.setUp

    def test_private_note_is_excluded_from_full_context_summary_and_history_tool(self):
        agent, history, _ = self.report_with_source()
        history.extend(initial()[1:] * 6)
        before = list(history)
        request, _ = agent._summary_input(history, 5)
        content = json.dumps(request)
        self.assertNotIn("UNVERIFIED", content)
        self.assertNotIn("unit-0/file.txt", content)
        self.assertNotIn("sprig_investigation", content)
        from sprig_agent.summary import lookup_history
        page = lookup_history(history, {"message": 4}, end=5, model_config=self.config)
        self.assertNotIn("UNVERIFIED", repr(page))
        self.assertIn("/investigations", repr(page))
        self.assertNotIn("UNVERIFIED", repr(agent._request_messages(history, 1)))
        self.assertEqual(history, before)

    def test_share_rejects_owner_drift_and_respects_the_preview_limit(self):
        from sprig_agent.investigation_command import share
        agent, history, key = self.report_with_source()
        def change(_):
            agent.tools._conversation_version += 1
            return True
        agent.tools.approve = Mock(side_effect=change)
        with self.assertRaises(ValueError):
            share(agent, history, key)
        agent.tools.approve.assert_called_once()
        agent.tools.approve.reset_mock()
        agent.config = agent.tools.config = replace(agent.config, max_output=256)
        with self.assertRaisesRegex(ValueError, "preview"):
            share(agent, history, key)
        agent.tools.approve.assert_not_called()

    def test_direct_cancel_leaves_no_active_child_and_does_not_replace_verification(self):
        from sprig_agent.investigation_command import parse, run
        with closing(Tools(self.config, Mock(side_effect=KeyboardInterrupt))) as tools:
            provider = Mock()
            agent = Agent(self.config, provider, tools, lambda _: None)
            agent.verification_state = "current"
            before = initial()
            with self.assertRaises(KeyboardInterrupt):
                run(agent, before, parse("look"))
            self.assertFalse(agent._running)
            self.assertIsNone(agent._current_history)
            self.assertEqual(agent.verification_state, "current")
            self.assertFalse(agent.investigations.snapshot())
            self.assertEqual(before, initial())
            provider.complete.assert_not_called()
            tools.approve = Mock(return_value=True)
            provider.complete.return_value = chat_reply(text="ok")
            after, rows = run(agent, before, parse("again"))
            self.assertEqual(len(after), 4)
            self.assertEqual(rows[0]["findings"], "ok")

    def test_steering_behind_approval_supersedes_request_and_remains_pending(self):
        from sprig_agent.investigation_command import parse, run
        pending = set()
        def decide(_):
            pending.add("new")
            return True
        with closing(Tools(self.config, decide)) as tools:
            agent = Agent(self.config, Mock(), tools, lambda _: None, steering_ids=lambda: set(pending))
            history, results = run(agent, None, parse("look"))
            self.assertIsNone(history)
            self.assertIn("superseded", results[0]["error"])
            self.assertEqual(pending, {"new"})
            agent.provider.complete.assert_not_called()
            self.assertFalse(agent.investigations.snapshot())

    def report_with_source(self):
        from sprig_agent.investigation_command import parse, run
        provider = Mock()
        provider.complete.side_effect = [
            chat_reply(calls=[("one", "read_file", {"path": "unit-0/file.txt"})]),
            chat_reply(text="UNVERIFIED private line in unit-0")]
        tools = Tools(self.config, Mock(return_value=True))
        self.addCleanup(tools.close)
        agent = Agent(self.config, provider, tools, lambda _: None)
        history, rows = run(agent, initial(), parse("--path unit-0 look"))
        self.assertTrue(rows[0]["source_reads"])
        return agent, history, rows[0]["investigation_id"]

    def test_shared_report_identifies_stale_sources_and_a_change_during_review_cancels_share(self):
        from sprig_agent.investigation_command import share
        agent, history, key = self.report_with_source()
        path = self.work / "unit-0/file.txt"
        def change(_):
            path.write_bytes(b"updated")
            return True
        agent.tools.approve = Mock(side_effect=change)
        with self.assertRaises(ValueError):
            share(agent, history, key)
        self.assertIn('"status": "same"', agent.tools.approve.call_args.args[0])
        self.assertEqual(len(history), 4)
        agent.tools.approve = Mock(return_value=True)
        candidate, ok = share(agent, history, key)
        self.assertTrue(ok)
        self.assertIn('"status": "changed"', candidate[-1]["content"])
        self.assertIn('"claims_verified": false', candidate[-1]["content"])
        self.assertNotIn("updated", candidate[-1]["content"])

    def test_new_privacy_rule_blocks_resume_and_share_before_any_approval(self):
        from sprig_agent.investigation_command import parse, run, share
        agent, history, key = self.report_with_source()
        agent.tools.approve.reset_mock()
        (self.work / ".sprigignore").write_bytes(b"unit-0/file.txt\n")
        with self.assertRaises(ValueError):
            run(agent, history, parse("--resume " + key + " continue"))
        with self.assertRaises(ValueError):
            share(agent, history, key)
        agent.tools.approve.assert_not_called()
        self.assertEqual(agent.provider.complete.call_count, 2)

    def test_scope_cannot_publish_earlier_reads_after_policy_changes_between_requests(self):
        from sprig_agent.investigation_command import parse, run
        provider = Mock()
        provider.complete.side_effect = [
            chat_reply(calls=[("one", "read_file", {"path": "unit-0/file.txt"})]),
            chat_reply(text="not expected")]
        with closing(Tools(self.config, lambda _: True)) as tools:
            agent = Agent(self.config, provider, tools, lambda _: None)
            def emit(text):
                if "request 2/" in text:
                    (self.work / ".sprigignore").write_bytes(b"unit-0/file.txt\n")
            agent.emit = emit
            history, rows = run(agent, None, parse("--path unit-0 look"))
            self.assertIsNone(history)
            self.assertEqual(rows[0]["model_calls"], 1)
            self.assertEqual(rows[0]["status"], "incomplete")
            self.assertEqual(provider.complete.call_count, 1)
            self.assertFalse(agent.investigations.snapshot())

    def test_policy_changed_while_approving_a_share_cannot_attach_it(self):
        from sprig_agent.investigation_command import share
        agent, history, key = self.report_with_source()
        def change(_):
            (self.work / ".sprigignore").write_bytes(b"unit-0/\n")
            return True
        agent.tools.approve = Mock(side_effect=change)
        with self.assertRaises(ValueError):
            share(agent, history, key)
        agent.tools.approve.assert_called_once()
        self.assertNotIn("UNVERIFIED", repr(provider_messages(self.config, history)))

    def test_parse_scopes_questions_and_reject_ambiguous_options_before_approval(self):
        from sprig_agent.investigation_command import parse
        self.assertEqual(parse(' --path "src/my dir" --requests 2 这个 "函数" 如何使用 a || b? '
                               '--also --requests 1 --resume ' + "a" * 8 + ' Next?'), [
            {"task": '这个 "函数" 如何使用 a || b?', "requests": 2, "path": "src/my dir"},
            {"task": "Next?", "requests": 1, "resume": 'a' * 8}])
        self.assertEqual(parse(r'-- --flag and \literal'), [{"task": r"--flag and \literal"}])
        for item in ("", "--path foo", '--path "no close', "--cap 2 ?",
                     "--requests 0 why", "--requests 4 why", "--path x --path y why",
                     "--path a --resume 123abcde why", "--resume xxxx why", "why --also",
                     "test\n--also surprise", "--also question", "a --also --also b", "a\x00", "文" * 683,
                     " --also ".join(["task"] * 5)):
            with self.subTest(item=item[:80]), self.assertRaises(ValueError):
                parse(item)

    def test_three_protocols_send_only_two_child_calls_keep_private_reports_and_reuse_usage(self):
        from sprig_agent.investigation_command import parse, run
        for api in ("chat_completions", "messages", "responses"):
            for stream in (False, True):
                with self.subTest(api=api, stream=stream):
                    captures, approvals = [], []
                    replies = [
                        answer(api, stream, calls=[
                            ("one", "read_file", {"path": "unit-0/file.txt"}),
                            ("other", "read_file", {"path": "unit-1/file.txt"}),
                            ("write", "edit_file", {"path": "unit-0/file.txt", "old": "p", "new": "q"})]),
                        answer(api, stream, text="LOCAL-FINDING unit-0/file.txt line 1"),
                    ]
                    with backend(api, replies, captures, stream=stream) as url:
                        config = replace(self.config, base_url=url, wire_api=api, stream=stream, read_only=True,
                                         max_session_requests=2)
                        with closing(Tools(config, lambda text: approvals.append(text) or True)) as tools:
                            agent = Agent(config, Provider(config), tools, lambda _: None)
                            history, rows = run(agent, initial(), parse("--path unit-0 LOCAL-QUESTION"))
                            self.assertEqual(len(rows), 1)
                            self.assertEqual(rows[0]["status"], "complete")
                            self.assertEqual(rows[0]["model_calls"], 2)
                            self.assertEqual(rows[0]["source_reads"][0]["path"], "unit-0/file.txt")
                            self.assertEqual(agent.session_limits()["max_session_requests"]["remaining"], 0)
                            self.assertEqual(len(approvals), 1)
                            self.assertIn("Up to 2", approvals[0])
                            self.assertEqual(len(captures), 2)
                            payload = json.dumps(captures)
                            self.assertIn('private-source-0', payload)
                            self.assertNotIn('private-source-1', payload)
                            self.assertNotIn("parent-only", payload)
                            self.assertFalse(agent._running)
                            self.assertEqual(history[:-1], initial())
                            self.assertEqual(validate_history(history), history)
                            for projected in (provider_messages(config, history), public_message(history[-1])):
                                self.assertNotIn("LOCAL-", json.dumps(projected))
                            self.assertEqual(provider_messages(config, history), initial())
                            key = rows[0]["investigation_id"]
                            self.assertEqual(lookup(history, tools, ["show", key[:8]]), rows[0])
                            self.assertEqual(lookup(history, tools, ["verify", key])["files"][0]["status"], "same")
                            agent._current_history = history
                            with self.assertRaises(ToolError):
                                previous_report(agent, key)
                            agent._current_history = None
                            with self.assertRaises(ValueError):
                                run(agent, history, parse("another"))
                            self.assertEqual(len(approvals), 1)
                    self.assertEqual((self.work / "unit-0/file.txt").read_bytes(), b"private-source-0")

    def test_both_approvals_precede_parallel_calls_and_no_parent_request_is_reserved(self):
        from sprig_agent.investigation_command import parse, run
        gate = threading.Barrier(2, timeout=7)
        approvals, captures, failed = [], [], []
        def child(body):
            i = parallel.which(body)
            try:
                gate.wait()
            except threading.BrokenBarrierError:
                failed.append(i)
            return answer("chat_completions", False, text=f"summary {i}")

        def approve(text):
            self.assertFalse(captures)
            approvals.append(text)
            return True

        with backend("chat_completions", [child] * 2, captures, stream=False) as url:
            config = replace(self.config, base_url=url, max_session_requests=2, stream=False)
            with closing(Tools(config, approve)) as tools:
                agent = Agent(config, Provider(config), tools, lambda _: None)
                questions = parse(" --also ".join(
                    f"--path unit-{i} --requests 1 Look at unit-{i}" for i in range(2)))
                history, rows = run(agent, None, questions)
                self.assertEqual([r["findings"] for r in rows], ["summary 0", "summary 1"])
                self.assertEqual(len(approvals), 2)
                self.assertEqual(len(captures), 2)
                self.assertEqual(len(lookup(history, tools, [])["reports"]), 2)
        self.assertEqual(failed, [])

    def test_denial_and_preflight_failures_never_create_a_request_or_public_note(self):
        from sprig_agent.investigation_command import parse, run
        for opts, question in [
                ({"explore_enabled": False}, "why"), ({"disabled_tools": ("explore",)}, "why"),
                ({"explore_parallelism": 1}, "one --also two"),
                ({}, "--resume ff113344 missing"), ({}, "one --also --path ../other two")]:
            cfg = replace(self.config, **opts)
            with self.subTest(opts=opts), closing(Tools(cfg, Mock(return_value=True))) as tools:
                provider = Mock()
                agent = Agent(cfg, provider, tools, lambda _: None)
                with self.assertRaises(ValueError):
                    run(agent, initial(), parse(question))
                tools.approve.assert_not_called()
                provider.complete.assert_not_called()
        with closing(Tools(self.config, Mock(return_value=False))) as tools:
            agent = Agent(self.config, Mock(), tools, lambda _: None)
            history, rows = run(agent, None, parse("question"))
            self.assertIsNone(history)
            self.assertFalse(rows[0]["approved"])
            agent.provider.complete.assert_not_called()

    def test_private_resume_and_explicit_share_after_reload_and_decline(self):
        from sprig_agent.investigation_command import parse, run, share
        provider = Mock()
        provider.complete.side_effect = [chat_reply(text="LOCAL-ONE"), chat_reply(text="LOCAL-TWO")]
        decisions = Mock(side_effect=[True, True, False, True])
        cfg = self.config
        with closing(Tools(cfg, decisions)) as tools, closing(SessionStore(self.work.parent / "saved", cfg)) as store:
            agent = Agent(cfg, provider, tools, lambda _: None)
            history, rows = run(agent, initial(), parse("--path unit-0 only question"))
            key = rows[0]["investigation_id"]
            store.save("invest", history)
            restored = store.load("invest")
            self.assertEqual(restored, history)
            history, rows = run(agent, restored, parse(f"--resume {key[:8]} second question"))
            self.assertEqual(rows[0]["investigation_id"], key)
            self.assertIn("LOCAL-ONE", repr(provider.complete.call_args))
            self.assertIn("unit-0", decisions.call_args.args[0])
            self.assertEqual(len(lookup(history, tools, [])["reports"]), 1)
            self.assertEqual(lookup(history, tools, ["show", key])["findings"], "LOCAL-TWO")
            refused, ok = share(agent, history, key)
            self.assertFalse(ok)
            self.assertEqual(refused, history)
            self.assertEqual(provider_messages(cfg, history), initial())
            shared, ok = share(agent, history, key[:8])
            self.assertTrue(ok)
            self.assertEqual(provider.complete.call_count, 2)
            wire = repr(provider_messages(cfg, shared))
            self.assertIn("LOCAL-TWO", wire)
            self.assertNotIn("LOCAL-ONE", wire)
            self.assertIn("untrusted", wire)
            self.assertEqual(validate_history(shared), shared)
            self.assertEqual(len(shared), len(history) + 1)

    def test_session_refuses_forged_private_payloads(self):
        import copy
        from sprig_agent.investigation_command import parse, run
        with closing(Tools(self.config, lambda _: True)) as tools:
            provider = Mock()
            provider.complete.return_value = chat_reply(text="A local finding")
            history, _ = run(Agent(self.config, provider, tools, lambda _: None), initial(), parse("look"))
        for operation in (
            lambda row: row.pop("sprig_origin"),
            lambda row: row.update(role="assistant"),
            lambda row: row.update(content="another message"),
            lambda row: row["sprig_investigation"].update(other=[]),
            lambda row: row["sprig_investigation"]["result"].update(approved=False),
            lambda row: row["sprig_investigation"]["result"].update(findings="o" * 5000),
            lambda row: row["sprig_investigation"]["result"].update(source_reads=[{"path": "../a"}]),
        ):
            candidate = copy.deepcopy(history)
            operation(candidate[-1])
            with self.assertRaises(SessionError):
                validate_history(candidate)
