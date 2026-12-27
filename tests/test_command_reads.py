"""Normal model commands expire old handles and may offer fresh, visible versions."""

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
from sprig_agent.revisions import CommandReads, MAX_RESUME_READS, command_settled
from sprig_agent.tools import Tools
from sprig_agent.tui import ApprovalScreen
from tests import test_tui as ui
from tests.test_call_windows import QUERY, SOURCES_BEFORE, edits, seed
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import offered, tool_result
from tests.test_native_protocols import backend
from tests.test_read_versions import model_call


def probe(code="pass"):
    return {"argv": [sys.executable, "-I", "-B", "-c", code]}


def replacements(body):
    if "system" in body:
        prompt = body["system"][0]["text"]
    else:
        prompt = (body.get("messages") or body["input"])[0]["content"]
    for line in prompt.splitlines():
        if line.startswith('[{"path":') and "previous_read_id" in line:
            return json.loads(line)
    return []


def script(protocol, stream):
    def revise(body):
        rows = replacements(body)
        return answer(protocol, stream, calls=[("fix", "patch_files", {"files": edits({"files": rows})})])

    command = probe("import sys; sys.path.insert(0,'.'); import library; print(library.load(name='ok'))")
    return [answer(protocol, stream, calls=[("map", "project_map", QUERY)]),
            answer(protocol, stream, calls=[("probe", "run", command)]), revise]


class CommandReadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = Config(self.root, "fixture", api_key="fixture-command-credential", proxy="direct",
                             max_steps=3, max_context_bytes=16384)
        seed(self.root)

    def test_failed_acceptance_leaves_a_verified_two_file_repair_on_the_last_response(self):
        check = tuple(probe("import sys; sys.path.insert(0,'.'); import library, client; "
                            "assert library.load(label='ok') == client.value")["argv"])
        for protocol, stream in product(("chat_completions", "messages", "responses"), (True, False)):
            seed(self.root)
            captured, approvals = [], []

            def repair(body):
                mapped = next(row for row in values(body) if row.get("calls_are_syntactic"))
                return answer(protocol, stream, calls=[("fix", "patch_files", {"files": edits(mapped)})])

            replies = [answer(protocol, stream, calls=[("map", "project_map", QUERY)]),
                       answer(protocol, stream, text="Done"), repair]
            with self.subTest(protocol=protocol, stream=stream), backend(protocol, replies, captured, stream=stream) as url:
                config = replace(self.config, base_url=url, wire_api=protocol, stream=stream,
                                 checks=(check,), check_files=tuple(SOURCES_BEFORE))
                with closing(Tools(config, lambda text: approvals.append(text.split()[0]) or True)) as tools:
                    history, done = Agent(config, Provider(config), tools, lambda _: None).run("Rename name to label")
                    self.assertEqual(tools.read_versions.snapshot(), ())
                self.assertEqual(len(captured), 3)
                self.assertIn("patch_files", offered(captured[-1]["body"]))
                self.assertTrue(all(row["bytes"] <= 16384 for row in captured))
                self.assertEqual(approvals, ["RUN", "WRITE", "WRITE", "RUN"])
                self.assertEqual(tool_result(history, "fix")["changed_files"], 2)
                self.assertEqual([tool_result(history, row["tool_calls"][0]["id"])["returncode"]
                                  for row in history if row.get("sprig_check") == "acceptance"], [1, 0])
                self.assertTrue(done)

    def test_failed_acceptance_rechecks_each_file_and_the_whole_watched_scope(self):
        check = tuple(probe("from pathlib import Path; Path('client.py').write_bytes(b'# changed'); "
                            "raise SystemExit(1)")["argv"])
        for watched in ((), ("client.py",)):
            seed(self.root)
            config = replace(self.config, checks=(check,), check_files=watched)
            provider = Mock()
            provider.complete.side_effect = [model_call("map", "project_map", QUERY),
                                             {"role": "assistant", "content": "Done"},
                                             model_call("list", "list_files", {})]
            with self.subTest(watched=watched), closing(Tools(config, lambda _: True)) as tools:
                _, complete = Agent(config, provider, tools, lambda _: None).run("Inspect load")
                self.assertFalse(complete)
                self.assertEqual(provider.complete.call_count, 3)
                live = {parts for _, (parts, _) in tools.read_versions.snapshot()}
                self.assertEqual(live, set() if watched else {("library.py",)})
                self.assertNotIn("patch_files", offered({"tools": provider.complete.call_args.args[1]}))

    def test_bad_patch_after_failed_acceptance_needs_a_fresh_proposal_before_any_write(self):
        check = tuple(probe("import sys; sys.path.insert(0,'.'); import library, client; "
                            "assert library.load(label='ok') == client.value")["argv"])
        protocol, stream = "responses", True
        captured, approvals, files = [], [], []

        def malformed(body):
            files.extend(edits(next(row for row in values(body) if row.get("calls_are_syntactic"))))
            files[1]["patch"] = files[1]["patch"].replace("@@", "@@ -3 +4 @@")
            return answer(protocol, stream, calls=[("bad", "patch_files", {"files": files})])

        def repair(body):
            failure = next(row for row in values(body) if row.get("stopped_file") == 2)
            self.assertEqual(failure["changed_files"], 0)
            self.assertEqual(approvals, ["RUN"])
            self.assertEqual(failure["revalidated_read"]["read_id"], files[1]["read_id"])
            hint = failure["edit_failure"]["suggested_header"]
            files[1]["patch"] = files[1]["patch"].replace("@@ -3 +4 @@", hint)
            return answer(protocol, stream, calls=[("fix", "patch_files", {"files": files})])

        replies = [answer(protocol, stream, calls=[("map", "project_map", QUERY)]),
                   answer(protocol, stream, text="Done"), malformed, repair]
        with backend(protocol, replies, captured, stream=stream) as url:
            cfg = replace(self.config, base_url=url, wire_api=protocol, stream=stream, checks=(check,), max_steps=4)
            with closing(Tools(cfg, lambda text: approvals.append(text.split()[0]) or True)) as tools:
                history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Rename name to label")
        self.assertTrue(done)
        self.assertEqual(approvals, ["RUN", "WRITE", "WRITE", "RUN"])
        self.assertEqual(len(captured), 4)
        self.assertTrue(all(row["bytes"] <= 16384 for row in captured))
        self.assertNotIn("revalidated_read", json.dumps(history))
        self.assertIn("@@ -3 +4 @@", json.dumps(history))

    def test_no_restoration_after_timeout_overflow_steering_or_terminal_acceptance(self):
        for reason in ("timeout", "limit", "steer", "last", "pass", "denied"):
            with self.subTest(reason=reason):
                code = {"timeout": "import time; time.sleep(2)", "limit": "print('x'*80000)",
                        "pass": "pass"}.get(reason, "raise SystemExit(1)")
                config = replace(self.config, checks=(tuple(probe(code)["argv"]),), command_output_limit=4000,
                                 timeout=.05 if reason == "timeout" else 5, max_steps=2 if reason == "last" else 3)
                pending = []
                provider = Mock()
                provider.complete.side_effect = [model_call("map", "project_map", QUERY),
                                                 {"role": "assistant", "content": "Done"},
                                                 model_call("read", "list_files", {})]

                def approve(_):
                    if reason == "steer":
                        pending.append("Stop editing")
                    return reason != "denied"

                with closing(Tools(config, approve)) as tools, patch.object(tools, "revalidate_check_reads") as refresh:
                    _, done = Agent(config, provider, tools, lambda _: None,
                                    receive_input=lambda: [pending.pop()] if pending else []).run("Inspect load")
                    refresh.assert_not_called()
                    self.assertEqual(done, reason == "pass")
                    self.assertEqual(provider.complete.call_count, 3 if reason in {"timeout", "limit", "steer"} else 2)

    def test_real_import_then_patch_without_another_map_on_all_three_protocols(self):
        check = tuple(probe("import sys; sys.path.insert(0,'.'); import client; assert client.value == 'ok'")["argv"])
        for protocol, stream in product(("chat_completions", "messages", "responses"), (True, False)):
            seed(self.root)
            captured, approvals = [], []
            with self.subTest(protocol=protocol, stream=stream), backend(
                    protocol, script(protocol, stream), captured, stream=stream) as url:
                config = replace(self.config, base_url=url, wire_api=protocol, stream=stream, checks=(check,))
                with closing(Tools(config, lambda text: approvals.append(text.split()[0]) or True)) as tools:
                    agent = Agent(config, Provider(config), tools, lambda _: None)
                    history, done = agent.run("Rename load keyword name to label everywhere.")
                self.assertTrue(done)
                self.assertEqual(len(captured), 3)
                self.assertTrue(all(row["bytes"] <= 16384 for row in captured))
                self.assertEqual(approvals, ["RUN", "WRITE", "WRITE", "RUN"])
                self.assertEqual(tool_result(history, "probe")["output"].strip(), "ok")
                self.assertEqual(tool_result(history, "fix")["changed_files"], 2)
                self.assertEqual(history[-2]["sprig_check"], "acceptance")
                self.assertEqual(tool_result(history, history[-1]["tool_call_id"])["returncode"], 0)
                self.assertIn("patch_files", offered(captured[2]["body"]))
                old = {row["path"]: row["read_id"] for row in tool_result(history, "map")["files"]}
                rows = replacements(captured[2]["body"])
                self.assertEqual({row["path"]: row["previous_read_id"] for row in rows}, old)
                self.assertTrue(set(old.values()).isdisjoint(row["read_id"] for row in rows))
                projected = next(v for v in values(captured[2]["body"]) if v.get("calls_are_syntactic"))
                self.assertEqual({row["path"]: row["read_id"] for row in projected["files"]},
                                 {row["path"]: row["read_id"] for row in rows})
                self.assertNotIn("previous_read_id", json.dumps(history))
                self.assertNotIn("Revalidated source", history[0]["content"])
                self.assertIsNone(agent._command_reads)
                self.assertEqual(agent._resumed_reads, {})

    def run_commands(self, calls, *, approve=lambda _: True, receive=None, config=None, expect_done=True):
        config = config or self.config
        provider = Mock()
        batch = [model_call(str(i), name, arguments)["tool_calls"][0] for i, (name, arguments) in enumerate(calls)]
        provider.complete.side_effect = [model_call("map", "project_map", QUERY),
                                         {"role": "assistant", "content": None, "tool_calls": batch},
                                         {"role": "assistant", "content": "Done"}]
        with closing(Tools(config, approve)) as tools:
            agent = Agent(config, provider, tools, lambda _: None, receive_input=receive)
            history, complete = agent.run("Investigate load")
            self.assertEqual(complete, expect_done)
            self.assertIsNone(agent._command_reads)
            latest, schemas = provider.complete.call_args.args[:2]
            self.assertLessEqual(request_size(config, latest, schemas), config.max_context_bytes)
            return history, {"messages": latest, "tools": schemas}

    def test_consecutive_commands_refresh_only_unchanged_files_even_on_normal_test_failure(self):
        change = probe("from pathlib import Path; Path('client.py').write_bytes(b'# changed'); raise SystemExit(1)")
        history, body = self.run_commands([("run", probe()), ("run", change)])
        self.assertEqual(tool_result(history, "1")["returncode"], 1)
        self.assertEqual([row["path"] for row in replacements(body)], ["library.py"])
        original = {row["path"]: row for row in tool_result(history, "map")["files"]}
        visible = {row["path"]: row for row in tool_result(body["messages"], "map")["files"]}
        self.assertEqual(visible["client.py"], original["client.py"])
        self.assertEqual(visible["library.py"], {**original["library.py"], "read_id": replacements(body)[0]["read_id"]})
        self.assertNotIn("patch_files", offered(body))
        self.assertEqual((self.root / "client.py").read_bytes(), b"# changed")

    def test_plan_and_settled_check_do_not_erase_a_pending_command_refresh(self):
        plan = ("update_plan", {"plan": [{"step": "Repair callers", "status": "in_progress"}]})
        check = ("run_check", {"index": 1})
        command = ("run", probe())
        cfg = replace(self.config, checks=(tuple(probe("raise SystemExit(1)")["argv"]),))
        for calls in ([command, plan], [command, check], [check, command, plan], [plan, command, check]):
            with self.subTest(order=[name for name, _ in calls]):
                history, body = self.run_commands(calls, config=cfg, expect_done=False)
                ids = {row["path"]: row["read_id"] for row in tool_result(history, "map")["files"]}
                rows = replacements(body)
                self.assertEqual({row["path"]: row["previous_read_id"] for row in rows}, ids)
                self.assertTrue(set(ids.values()).isdisjoint(row["read_id"] for row in rows))
                self.assertIn("patch_files", offered(body))

    def test_unsettled_check_or_invalid_plan_abandons_a_pending_refresh(self):
        cfg = replace(self.config, checks=(tuple(probe()["argv"]),))
        for call in (("run_check", {"index": 1}), ("run_check", {"index": 2}), ("update_plan", {"plan": "bad"})):
            approvals = iter((True, False, False))
            with self.subTest(call=call):
                _, body = self.run_commands([("run", probe()), call], config=cfg, expect_done=False,
                                            approve=lambda _: next(approvals))
                self.assertFalse(replacements(body))
                self.assertNotIn("patch_files", offered(body))

    def test_still_live_read_in_same_batch_keeps_its_own_id(self):
        history, body = self.run_commands([("run", probe()), ("read_file", {"path": "client.py"})])
        self.assertEqual([row["path"] for row in replacements(body)], ["library.py"])
        self.assertIn("patch_files", offered(body))
        current = tool_result(history, "1")["read_id"]
        self.assertNotIn(current, {row["read_id"] for row in tool_result(history, "map")["files"]})

    def test_new_ignore_rule_blocks_both_versions(self):
        command = probe("from pathlib import Path; Path('.sprigignore').write_bytes(b'*.py\\n')")
        _, body = self.run_commands([("run", command)])
        self.assertEqual(replacements(body), [])
        self.assertNotIn("patch_files", offered(body))

    def test_rejected_command_retains_live_versions_and_no_refresh(self):
        history, body = self.run_commands([("run", probe())], approve=lambda _: False)
        self.assertFalse(tool_result(history, "0")["approved"])
        self.assertFalse(replacements(body))
        self.assertIn("patch_files", offered(body))

    def test_steering_delivered_after_approval_drops_automatic_refresh(self):
        pending = []

        def receive():
            tasks = pending.copy()
            pending.clear()
            return tasks

        def approve(_):
            pending.append("Stop editing and report.")
            return True

        _, body = self.run_commands([("run", probe())], approve=approve, receive=receive)
        self.assertEqual(body["messages"][-1]["content"], "Stop editing and report.")
        self.assertNotIn("patch_files", offered(body))
        self.assertFalse(replacements(body))

    def test_terminated_command_does_not_trigger_a_refresh(self):
        for command, flag in (({**probe("import time; time.sleep(3)"), "timeout": 0.05}, "timed_out"),
                              (probe("print('a' * 100000)"), "output_limited")):
            with self.subTest(flag=flag):
                history, body = self.run_commands([("run", command)], config=replace(self.config, command_output_limit=20000))
                self.assertTrue(tool_result(history, "0")[flag])
                self.assertFalse(replacements(body))
                self.assertNotIn("patch_files", offered(body))
        for changes in ({"returncode": -2}, {"returncode": False}, {"error": "missing"}, {"outcome": "uncertain"},
                        {"skipped": True}, {"interrupted": True}, {"cancelled": True}, {"approved": False}):
            self.assertFalse(command_settled({"approved": True, "returncode": 0, **changes}))

    def projected(self, agent, observations, *, spare=8192):
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "investigate"}]
        for index, row in enumerate(observations):
            history.extend([model_call(str(index), "read_file", {"path": row["path"]}),
                            {"role": "tool", "tool_call_id": str(index), "content": json.dumps(row)}])
        messages, report = prepare_context(agent.config, history, agent.schemas)
        report["budget_bytes"] = report["after_bytes"] + spare
        paths = agent._resume_read_context(messages, report, refresh=False)
        self.assertEqual(report["after_bytes"], request_size(agent.config, messages, agent.schemas))
        self.assertLessEqual(report["after_bytes"], report["budget_bytes"])
        return paths

    def test_only_projected_live_versions_are_reread_with_a_hard_limit(self):
        with closing(Tools(self.config, self.fail)) as tools:
            source = []
            for number in range(12):
                path = f"{number}.txt"
                (self.root / path).write_bytes(b"before\n")
                source.append(tools.read_file(path))
            agent = Agent(self.config, Mock(), tools, self.fail)
            tools.read_versions.forget(source[9]["read_id"])
            agent._command_reads = CommandReads(tools)
            tools.read_versions.clear()
            source[10]["context_elided"] = True
            with patch.object(tools, "_read_validated", wraps=tools._read_validated) as read:
                paths = self.projected(agent, source[:11])
            self.assertLessEqual(read.call_count, MAX_RESUME_READS)
            self.assertEqual([call.args[0] for call in read.call_args_list], list(paths))
            self.assertIn("8.txt", paths)
            self.assertTrue({"9.txt", "10.txt", "11.txt"}.isdisjoint(paths))

    def test_exact_notice_budget_and_no_hidden_version_when_one_byte_short(self):
        with closing(Tools(self.config, self.fail)) as tools:
            source = tools.read_file("client.py")
            agent = Agent(self.config, Mock(), tools, self.fail)
            saved = CommandReads(tools)
            tools.read_versions.clear()
            history = [{"role": "system", "content": "system"}, {"role": "user", "content": "investigate"},
                       model_call("0", "read_file", {"path": source["path"]}),
                       {"role": "tool", "tool_call_id": "0", "content": json.dumps(source)}]
            messages, report = prepare_context(agent.config, history, agent.schemas)
            before = report["after_bytes"]
            agent._command_reads = saved
            self.assertEqual(agent._resume_read_context(messages, report, refresh=False), ("client.py",))
            delta = report["after_bytes"] - before
            agent._clear_resumed_reads()
            agent._command_reads = saved
            self.assertFalse(self.projected(agent, [source], spare=delta - 1))
            self.assertEqual(tools.read_versions.snapshot(), ())
            agent._command_reads = saved
            self.assertEqual(self.projected(agent, [source], spare=delta), ("client.py",))

    def test_unfitted_revalidation_notice_can_be_rechecked_after_another_command_without_a_hidden_id(self):
        for changed in (False, True):
            with self.subTest(changed=changed), closing(Tools(self.config, self.fail)) as tools:
                source = tools.read_file("client.py")
                agent = Agent(self.config, Mock(), tools, self.fail)
                agent._command_reads = CommandReads(tools)
                tools.read_versions.clear()
                self.assertFalse(self.projected(agent, [source], spare=0))
                self.assertEqual(tools.read_versions.snapshot(), ())
                self.assertFalse(agent._resumed_reads)
                self.assertFalse(tools.read_versions.resolve(source["read_id"], ("client.py",)))
                agent._command_reads = CommandReads(tools, agent._command_reads)
                if changed:
                    (self.root / "client.py").write_bytes(b"changed")
                self.assertEqual(self.projected(agent, [source]), () if changed else ("client.py",))
                entries = tools.read_versions.snapshot()
                self.assertEqual(len(entries), int(not changed))
                if entries:
                    self.assertNotEqual(entries[0][0], source["read_id"])

    def test_missing_notice_never_carries_stale_unseen_or_no_longer_current_files(self):
        for reason in ("changed", "unseen", "user", "no_next_command", "evicted"):
            with self.subTest(reason=reason), closing(Tools(self.config, self.fail)) as tools:
                seed(self.root)
                source = tools.read_file("client.py")
                agent = Agent(self.config, Mock(), tools, self.fail)
                if reason == "evicted":
                    tools.read_versions.forget(source["read_id"])
                agent._command_reads = CommandReads(tools)
                tools.read_versions.clear()
                if reason == "changed":
                    (self.root / "client.py").write_bytes(b"changed")
                self.assertFalse(self.projected(agent, [] if reason == "unseen" else [source], spare=0))
                if reason == "user":
                    agent._clear_resumed_reads()
                if reason == "changed":
                    seed(self.root)
                if reason != "no_next_command":
                    agent._command_reads = CommandReads(tools, agent._command_reads)
                self.assertFalse(self.projected(agent, [source]))
                self.assertFalse(tools.read_versions.snapshot())

    def test_partial_notice_renews_only_the_disclosed_id_and_rechecks_both_after_the_next_command(self):
        with closing(Tools(self.config, self.fail)) as tools:
            sources = [tools.read_file(name) for name in ("client.py", "library.py")]
            agent = Agent(self.config, Mock(), tools, self.fail)
            agent._command_reads = CommandReads(tools)
            tools.read_versions.clear()
            self.assertEqual(self.projected(agent, sources, spare=265), ("library.py",))
            live, = tools.read_versions.snapshot()
            self.assertEqual(live[1][0], ("library.py",))
            self.assertFalse(agent._command_reads.eligible(tools))
            agent._command_reads = CommandReads(tools, agent._command_reads)
            tools.read_versions.clear()
            self.assertEqual(self.projected(agent, sources), ("library.py", "client.py"))
            self.assertTrue(all(identity != live[0] for identity, _ in tools.read_versions.snapshot()))

    def test_changed_job_revision_owner_or_policy_prevents_revalidation(self):
        for mutate in ("job", "owner", "policy", "active"):
            with self.subTest(mutate=mutate), closing(Tools(self.config, self.fail)) as tools:
                source = tools.read_file("client.py")
                agent = Agent(self.config, Mock(), tools, self.fail)
                agent._command_reads = CommandReads(tools)
                tools.read_versions.clear()
                if mutate == "job":
                    tools.jobs.revision += 1
                elif mutate == "owner":
                    tools._conversation_version += 1
                elif mutate == "policy":
                    tools.config = replace(self.config, read_only=True)
                else:
                    tools.jobs.unsettled = lambda: True
                with patch.object(tools, "_read_validated", side_effect=self.fail):
                    self.assertFalse(self.projected(agent, [source]))
                self.assertEqual(tools.read_versions.snapshot(), ())


class CommandReadTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    click = ui.TuiTests.click
    send_text = ui.TuiTests.send_text

    async def test_enter_approve_probe_then_decline_first_write(self):
        seed(self.root)
        protocol, captured = "responses", []
        responses = [*script(protocol, True), answer(protocol, True, text="No edits")]
        with backend(protocol, responses, captured, stream=True) as url:
            self.config = replace(self.config, base_url=url, proxy="direct", wire_api=protocol, stream=True)
            app = self.app(Provider(self.config))
            async with app.run_test(size=(80, 24)) as pilot:
                await self.send_text(pilot, "Inspect then update load")
                await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen) and "RUN" in app.screen.description)
                await self.click(pilot, "#approve")
                await self.until(pilot, lambda: isinstance(app.screen, ApprovalScreen) and "library.py" in app.screen.description)
                await pilot.press("escape")
                await self.until(pilot, lambda: not app.busy)
                self.assertFalse(tool_result(app.messages, "fix")["approved"])
        self.assertEqual(len(replacements(captured[2]["body"])), 2)
        for path, original in SOURCES_BEFORE.items():
            self.assertEqual((self.root / path).read_bytes(), original)
