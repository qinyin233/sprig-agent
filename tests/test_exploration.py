"""Approved exploration through the normal agent and provider entry points."""

from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.filesystem import Directory
from sprig_agent.provider import Provider
from sprig_agent.session import SessionStore
from sprig_agent.settings import load_settings, public_config
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


def report(history):
    return next(json.loads(message["content"]) for message in history if message["role"] == "tool")


def chat_reply(*, text=None, calls=()):
    return json.loads(answer("chat_completions", False, text=text, calls=calls))["choices"][0]["message"]


class ExplorationTests(unittest.TestCase):
    def test_session_attempts_reserve_room_for_the_parent_and_do_not_authorize_extra_calls(self):
        for cap in (2, 3, 4):
            with self.subTest(cap=cap), tempfile.TemporaryDirectory() as directory:
                captured = []
                approve = Mock(return_value=True)
                responses = [answer("messages", False, calls=[("ask", "explore", {"task": "Inspect", "requests": 3})])]
                if cap == 4:
                    responses.append(answer("messages", False, calls=[("read", "list_files", {})]))
                    responses.append(answer("messages", False, text="Insufficient evidence"))
                responses.append(answer("messages", False, text="No changes"))
                with backend("messages", responses, captured) as url:
                    cfg = Config(Path(directory), "fixture", base_url=url, proxy="direct", wire_api="messages",
                                 max_steps=2, max_session_requests=cap, explore_enabled=True)
                    with closing(Tools(cfg, approve)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        history, done = agent.run("Explore")
                self.assertTrue(done)
                expected = 2 if cap < 4 else 4
                self.assertEqual(len(captured), expected)
                self.assertEqual(agent.session_limits()["max_session_requests"]["remaining"], cap - expected)
                if cap < 4:
                    approve.assert_not_called()
                    self.assertIn("session", report(history)["error"])
                else:
                    approve.assert_called_once()
                    self.assertEqual(report(history)["model_calls"], 2)
                    self.assertTrue(captured[1]["body"].get("tools"))
                    self.assertFalse(captured[2]["body"].get("tools"))

    def test_no_space_for_parent_report_does_not_request_approval_or_spend_child_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Config(Path(directory), "fixture", max_steps=2, explore_enabled=True)
            approve = Mock(side_effect=AssertionError("unusable investigation requested approval"))
            provider = Mock()
            provider.complete.side_effect = [chat_reply(calls=[("ask", "explore", {"task": "Inspect"})]),
                                              chat_reply(text="No report")]
            with closing(Tools(config, approve)) as tools:
                agent = Agent(config, provider, tools, lambda _: None)
                with patch.object(agent, "_page_wire_budget", return_value=100):
                    history, done = agent.run("Inspect")
            self.assertTrue(done)
            self.assertIn("cannot fit an investigation report", report(history)["error"])
            self.assertEqual(provider.complete.call_count, 2)
            approve.assert_not_called()

    def test_four_large_reads_and_escaped_findings_fit_separate_child_and_parent_budgets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "src" / "lib"
            folder.mkdir(parents=True)
            (folder / "AGENTS.md").write_bytes(b"NESTED_RULE " + b"a" * 3200)
            paths = [f"src/lib/{name}.py" for name in "abcd"]
            for path in paths:
                (root / path).write_bytes(("LOCAL_CHILD_VALUE = 1\r\n" + '# 中文 "x\\y"\r\n' * 1200).encode())
            long_report = "Found four definitions. " + '记录\t"\\' * 1600
            for protocol in ("chat_completions", "messages", "responses"):
                for stream in (False, True):
                    with self.subTest(protocol=protocol, stream=stream):
                        captured, approvals = [], []
                        responses = [
                            answer(protocol, stream, calls=[("inspect", "explore", {
                                "path": "src", "task": "Find values", "requests": 2})]),
                            answer(protocol, stream, calls=[("read" + str(i), "read_file", {"path": path})
                                                            for i, path in enumerate(paths)]),
                            answer(protocol, stream, text=long_report), answer(protocol, stream, text="Done"),
                        ]
                        with backend(protocol, responses, captured, stream=stream) as url:
                            config = Config(root, "fixture", base_url=url, wire_api=protocol, stream=stream, proxy="direct",
                                            max_steps=2, max_context_bytes=16384, explore_enabled=True)
                            with closing(Tools(config, lambda text: approvals.append(text) or True)) as tools:
                                agent = Agent(config, Provider(config), tools, lambda _: None)
                                history, done = agent.run("PARENT_ONLY " + "x" * 6000)
                                self.assertEqual(tools.read_versions.snapshot(), ())
                        self.assertTrue(done)
                        self.assertEqual(len(approvals), 1)
                        self.assertEqual(len(captured), 4)
                        self.assertTrue(all(item["bytes"] <= 16384 for item in captured))
                        self.assertEqual(agent.usage_ledger.report()["attempts"], 4)
                        final = captured[2]["body"]
                        self.assertNotIn("PARENT_ONLY", json.dumps(final))
                        self.assertNotIn("read_id", json.dumps(final))
                        self.assertIn("NESTED_RULE", json.dumps(final))
                        self.assertFalse(final.get("tools"))
                        pages = [row for row in values(final) if "end_line" in row]
                        self.assertEqual([row["path"] for row in pages], paths)
                        self.assertTrue(all(row["content"].startswith("LOCAL_CHILD_VALUE = 1\r\n")
                                            and row["truncated"] and not row["line_truncated"] for row in pages))
                        result = report(history)
                        self.assertEqual(result["status"], "complete")
                        self.assertEqual(result["model_calls"], 2)
                        self.assertTrue(result["truncated"])
                        self.assertTrue(result["findings"].startswith("Found four definitions. "))
                        self.assertTrue(long_report.startswith(result["findings"]))
                        self.assertIn(result, list(values(captured[3]["body"])))
                        for private in ("NESTED_RULE", "LOCAL_CHILD_VALUE"):
                            self.assertNotIn(private, json.dumps(history))
                            self.assertNotIn(private, json.dumps(captured[3]["body"]))

    def test_scoped_map_and_grep_do_not_pass_edit_handles_to_child_or_parent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sample.py").write_bytes(b"def target():\n    return 7\n")
            captured = []
            responses = [
                answer("messages", False, calls=[("ask", "explore", {"task": "Inspect target"})]),
                answer("messages", False, calls=[
                    ("map", "project_map", {"query": "target", "include_source": True}),
                    ("grep", "grep", {"pattern": "target"}),
                ]),
                answer("messages", False, calls=[("read", "read_file", {"path": "sample.py"})]),
                answer("messages", False, text="Found a function"), answer("messages", False, text="Done"),
            ]
            with backend("messages", responses, captured) as url:
                config = Config(root, "fixture", base_url=url, wire_api="messages", proxy="direct",
                                max_steps=2, max_context_bytes=16384, explore_enabled=True)
                with closing(Tools(config, lambda _: True)) as tools:
                    history, done = Agent(config, Provider(config), tools, lambda _: None).run("Explore")
                    self.assertEqual(tools.read_versions.snapshot(), ())
            self.assertTrue(done)
            self.assertEqual(report(history)["model_calls"], 3)
            self.assertEqual(len(captured), 5)
            self.assertTrue(captured[2]["body"]["tools"])
            self.assertFalse(captured[3]["body"].get("tools"))
            self.assertTrue(any(row.get("matches") for row in values(captured[2]["body"])))
            self.assertIn("return 7", json.dumps(captured[2]["body"]))
            self.assertNotIn("return 7", json.dumps(history))
            for frame in captured[2:4]:
                for row in values(frame["body"]):
                    self.assertNotIn("read_id", row)
                    self.assertNotIn("match_reads", row)

    def test_saved_exploration_can_continue_in_the_same_scope_on_each_protocol(self):
        for protocol in ("chat_completions", "messages", "responses"):
            with self.subTest(protocol=protocol), tempfile.TemporaryDirectory() as temp:
                parent = Path(temp)
                root = parent / "workspace"
                scope = root / "src"
                scope.mkdir(parents=True)
                source = scope / "code.py"
                source.write_text("SOURCE_BEFORE = 42\n", encoding="utf-8")
                (root / "outside.txt").write_text("OUTSIDE_BODY", encoding="utf-8")
                captured, approvals = [], []

                def reply(*, calls=(), text=None):
                    return answer(protocol, False, calls=calls, text=text)

                def use_saved_id(data):
                    prior = next(row for row in values(data) if row.get("findings") == "Reported value was 42")
                    return reply(calls=[("resume", "explore", {
                        "resume": prior["investigation_id"], "task": "Check the current value", "requests": 2})])

                responses = [
                    reply(calls=[("explore", "explore", {"task": "Locate the value", "path": "src", "requests": 2})]),
                    reply(calls=[("read-first", "read_file", {"path": "src/code.py"})]),
                    reply(text="Reported value was 42"), reply(text="Initial investigation complete"),
                    use_saved_id,
                    reply(calls=[("read-current", "read_file", {"path": "src/code.py"}),
                                 ("outside", "read_file", {"path": "outside.txt"})]),
                    reply(text="Reported value is now 52"), reply(text="Follow-up complete"),
                ]
                with backend(protocol, responses, captured) as url:
                    config = Config(root, "fixture", base_url=url, proxy="direct", wire_api=protocol,
                                    explore_enabled=True, max_steps=2)
                    approve = lambda text: approvals.append(text) or True
                    with closing(SessionStore(parent / "sessions", config)) as store, closing(Tools(config, approve)) as tools:
                        agent = Agent(config, Provider(config), tools, lambda _: None)
                        agent.checkpoint = lambda rows: store.save("investigation", rows, **agent.reference_save_options())
                        history, finished = agent.run("Main conversation sentinel")
                        self.assertTrue(finished)
                        identity = report(history).get("investigation_id")
                        self.assertRegex(identity or "", r"^[0-9a-f]{32}$")
                        self.assertNotIn("SOURCE_BEFORE", json.dumps(history))
                    source.write_text("SOURCE_AFTER = 52\n", encoding="utf-8")
                    with closing(SessionStore(parent / "sessions", config)) as store, closing(Tools(config, approve)) as tools:
                        history = store.load("investigation")
                        agent = Agent(config, Provider(config), tools, lambda _: None)
                        agent.restore_usage(store.loaded_usage, history)
                        agent.checkpoint = lambda rows: store.save("investigation", rows, **agent.reference_save_options())
                        history, finished = agent.run("Continue the saved investigation", history)
                        self.assertTrue(finished)
                        self.assertEqual(agent.usage_ledger.report()["attempts"], 8)
                        self.assertEqual(store.load("investigation"), history)
                self.assertEqual(len(captured), 8)
                self.assertEqual(len(approvals), 2)
                self.assertIn('EXPLORE "src"', approvals[1])
                self.assertIn("Reported value was 42", approvals[1])
                follow_up = json.dumps(captured[5]["body"], ensure_ascii=False)
                self.assertIn("Reported value was 42", follow_up)
                self.assertIn("Check the current value", follow_up)
                self.assertNotIn("Main conversation sentinel", follow_up)
                self.assertNotIn("SOURCE_BEFORE", follow_up)
                final = json.dumps(captured[6]["body"], ensure_ascii=False)
                self.assertIn("SOURCE_AFTER", final)
                self.assertNotIn("OUTSIDE_BODY", final)
                results = [json.loads(row["content"]) for row in history if row["role"] == "tool"]
                self.assertEqual([row["investigation_id"] for row in results], [identity, identity])
                self.assertEqual(results[-1]["findings"], "Reported value is now 52")

    def test_resume_checks_saved_origin_refuses_wider_scope_and_requires_new_approval(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "src").mkdir()
            config = Config(root, "fixture", explore_enabled=True, max_steps=4)
            provider = Mock()
            provider.complete.side_effect = [chat_reply(calls=[("init", "explore", {
                "task": "Inspect the directory", "path": "src", "requests": 1})]),
                chat_reply(text="A previous observation"), chat_reply(text="Done")]
            with closing(Tools(config, lambda _: True)) as tools:
                history, _ = Agent(config, provider, tools, lambda _: None).run("Begin investigation")
            identity = report(history)["investigation_id"]

            foreign = "f" * 32
            history.extend([chat_reply(calls=[("other", "read_file", {"path": "outside.txt"})]),
                            {"role": "tool", "tool_call_id": "other", "content": json.dumps({
                                "investigation_id": foreign, "approved": True, "status": "complete",
                                "findings": "This result is unrelated to an investigation"})}])
            expected = len(history)
            provider.reset_mock()
            provider.complete.side_effect = [
                chat_reply(calls=[("foreign", "explore", {"task": "Follow up", "resume": foreign})]),
                chat_reply(calls=[("wider", "explore", {"task": "Follow up", "resume": identity, "path": "."})]),
                chat_reply(calls=[("declined", "explore", {"task": "Follow up", "resume": identity})]),
                chat_reply(text="Done"),
            ]
            approvals = []
            with closing(Tools(config, lambda text: approvals.append(text) or False)) as tools:
                history, _ = Agent(config, provider, tools, lambda _: None).run("Follow up", history)
            results = [json.loads(row["content"]) for row in history[expected:] if row["role"] == "tool"]
            self.assertIn("no complete investigation", results[0]["error"])
            self.assertIn("omit path", results[1]["error"])
            self.assertEqual(results[2], {"approved": False, "model_calls": 0})
            self.assertEqual(provider.complete.call_count, 4)
            self.assertEqual(len(approvals), 1)
            self.assertIn('EXPLORE "src"', approvals[0])

    def test_isolated_scoped_reads_and_measured_findings_over_all_protocols(self):
        for protocol in ("chat_completions", "messages", "responses"):
            for streaming in (False, True):
                with self.subTest(protocol=protocol, streaming=streaming), tempfile.TemporaryDirectory() as temp:
                    root = Path(temp)
                    (root / "src").mkdir()
                    (root / "src" / "code.py").write_bytes(b"private_child_source = 42\n")
                    (root / "outside.txt").write_bytes(b"outside_scope_source\n")
                    (root / "AGENTS.md").write_bytes(b"fixture_guidance\n")
                    responses = [
                        answer(protocol, streaming, calls=[("explore", "explore", {
                            "task": "Inspect the module", "path": "src", "requests": 2})]),
                        answer(protocol, streaming, calls=[
                            ("read", "read_file", {"path": "src/code.py", "line_numbers": True}),
                            ("grep", "grep", {"pattern": "private_child_source", "literal": True, "output_mode": "windows"}),
                            ("escape", "read_file", {"path": "outside.txt"}),
                            ("command", "run", {"argv": ["never-execute-this"]})]),
                        answer(protocol, streaming, text="src/code.py:1 sets 42"),
                        answer(protocol, streaming, text="Done"),
                    ]
                    approved, captured = [], []
                    with backend(protocol, responses, captured, stream=streaming) as url:
                        config = Config(root, "fixture", base_url=url, proxy="direct", wire_api=protocol,
                                        stream=streaming, max_steps=2, explore_enabled=True,
                                        disabled_tools=("project_map",))
                        provider = Provider(config)
                        with closing(Tools(config, lambda text: approved.append(text) or True)) as tools:
                            agent = Agent(config, provider, tools, lambda _: None)
                            history, complete = agent.run("Parent-only context")
                    self.assertTrue(complete)
                    self.assertEqual(len(captured), 4)
                    self.assertEqual(len(approved), 1)
                    for expected in ('EXPLORE "src"', "Inspect the module", url, "Up to 2 extra model requests"):
                        self.assertIn(expected, approved[0])
                    first, final = (entry["body"] for entry in captured[1:3])
                    self.assertEqual(first["model"], "fixture")
                    self.assertEqual({row.get("name") or row["function"]["name"] for row in first["tools"]},
                                     {"read_file", "list_files", "glob", "grep"})
                    self.assertFalse(final.get("tools"))
                    self.assertIn("fixture_guidance", json.dumps(first))
                    self.assertNotIn("Parent-only context", json.dumps([first, final]))
                    self.assertNotIn("outside_scope_source", json.dumps(final))
                    payloads = list(values(final))
                    self.assertTrue(any("private_child_source" in item.get("content", "")
                                        for item in payloads if isinstance(item.get("content"), str)))
                    windows = next(item["files"] for item in payloads if item.get("output_mode") == "windows" and "files" in item)
                    self.assertEqual([window["path"] for window in windows], ["src/code.py"])
                    self.assertIn({"error": "path is invalid or outside the approved exploration directory"}, payloads)
                    self.assertIn({"error": "exploration allows only workspace inspection tools"}, payloads)
                    self.assertNotIn("read_id", json.dumps(final))
                    self.assertEqual(report(history)["findings"], "src/code.py:1 sets 42")
                    self.assertNotIn("private_child_source", json.dumps(history))
                    self.assertEqual(provider.measurements.report()["attempts"], 4)
                    self.assertEqual(agent.usage_ledger.report()["attempts"], 4)

    def test_rejected_offer_cannot_be_repeated_and_unconfigured_tool_cannot_run(self):
        proposals = [("explore", "explore", {"task": "Inspect"})]
        for enabled in (False, True):
            with self.subTest(enabled=enabled), tempfile.TemporaryDirectory() as temp:
                approved, captured = [], []
                # Use the real tool-call format with an in-process scripted provider.
                replies = [chat_reply(calls=proposals), chat_reply(calls=[("again", *proposals[0][1:])]),
                           chat_reply(text="Done")]
                provider = Mock()
                provider.complete.side_effect = replies
                config = Config(Path(temp), "fixture", explore_enabled=enabled, max_steps=3)
                with closing(Tools(config, lambda text: approved.append(text) or False)) as tools:
                    agent = Agent(config, provider, tools, captured.append)
                    history, complete = agent.run("Inspect")
                self.assertTrue(complete)
                self.assertEqual(provider.complete.call_count, 3)
                self.assertEqual(len(approved), int(enabled))
                outcomes = [json.loads(m["content"]) for m in history if m["role"] == "tool"]
                if enabled:
                    self.assertEqual(outcomes[0], {"approved": False, "model_calls": 0})
                    self.assertIn("already offered", outcomes[1]["error"])
                else:
                    self.assertTrue(all("error" in outcome for outcome in outcomes))

    def test_tool_free_final_request_rejects_forged_actions_and_bounds_findings(self):
        for final in ("界" * 4096, None):
            with self.subTest(text=final is not None), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                child = chat_reply(text=final, calls=() if final else [
                    ("forged", "edit_file", {"path": "forbidden.txt", "content": "created"})])
                provider = Mock()
                provider.complete.side_effect = [chat_reply(calls=[
                    ("explore", "explore", {"task": "Inspect", "requests": 1})]), child, chat_reply(text="Done")]
                config = Config(root, "fixture", explore_enabled=True, max_output=256, max_steps=2)
                with closing(Tools(config, lambda _: True)) as tools:
                    history, complete = Agent(config, provider, tools, lambda _: None).run("Inspect")
                self.assertTrue(complete)
                self.assertEqual(provider.complete.call_args_list[1].args[1], [])
                self.assertFalse((root / "forbidden.txt").exists())
                result = report(history)
                self.assertEqual(result["model_calls"], 1)
                if final:
                    self.assertTrue(result["truncated"])
                    self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 256)
                else:
                    self.assertEqual(result["status"], "incomplete")

    def test_cancellation_after_approval_prevents_child_requests(self):
        with tempfile.TemporaryDirectory() as temp:
            cancel = Event()
            provider = Mock()
            provider.complete.return_value = chat_reply(calls=[("explore", "explore", {"task": "Inspect"})])
            config = Config(Path(temp), "fixture", explore_enabled=True)

            def approve(_):
                cancel.set()
                return True

            with closing(Tools(config, approve, cancel_event=cancel)) as tools:
                with self.assertRaises(KeyboardInterrupt):
                    Agent(config, provider, tools, lambda _: None, cancel_event=cancel).run("Inspect")
            self.assertEqual(provider.complete.call_count, 1)

    @unittest.skipIf(os.name == "nt", "Windows directory handles prevent renaming the open scope")
    def test_posix_transient_scope_replacement_cannot_change_the_read(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            scope, replacement, held = (root / name for name in ("src", "replacement", "held"))
            scope.mkdir()
            replacement.mkdir()
            (scope / "original.txt").touch()
            (replacement / "outside.txt").touch()
            provider = Mock()
            original_list = Tools.list_files

            def replace_scope_during_read(tools, path):
                scope.rename(held)
                replacement.rename(scope)
                try:
                    return original_list(tools, path)
                finally:
                    scope.rename(replacement)
                    held.rename(scope)

            def child_final(messages, schemas):
                entries = json.loads(messages[-1]["content"])["entries"]
                self.assertEqual(entries, [{"name": "original.txt", "type": "file"}])
                return chat_reply(text="Found the original")

            replies = iter([chat_reply(calls=[("explore", "explore", {
                "task": "List source files", "path": "src", "requests": 2})]),
                chat_reply(calls=[("list", "list_files", {})]), child_final, chat_reply(text="Done")])

            def respond(messages, schemas, **_):
                reply = next(replies)
                return reply(messages, schemas) if callable(reply) else reply

            provider.complete.side_effect = respond
            config = Config(root, "fixture", explore_enabled=True, max_steps=2)
            with closing(Tools(config, lambda _: True)) as tools, patch.object(Tools, "list_files", replace_scope_during_read):
                history, _ = Agent(config, provider, tools, lambda _: None).run("Inspect")
            self.assertEqual(report(history)["findings"], "Found the original")

    def test_only_trusted_layers_can_enable_exploration(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / "workspace").mkdir()
            work = root / "workspace"
            with Directory(root) as directory:
                directory.write_new("config.toml", b"[profiles.development.execution]\nexplore = true\n", private=True)
            settings = load_settings(root / "config.toml")
            options = {"workdir": str(work), "model": "fixture", "profile": "development"}
            config, metadata = settings.resolve(options, {})
            self.assertTrue(config.explore_enabled)
            self.assertTrue(public_config(config, metadata)["explore"]["enabled"])
            self.assertTrue(config.binding()["explore"])
            self.assertNotIn("explore", Config(work, "fixture").binding())
            with Directory(work) as directory:
                directory.write_new("project.toml", b"[execution]\nexplore = true\n", private=True)
            with self.assertRaisesRegex(ValueError, "project configuration cannot change execution"):
                settings.with_project(work / "project.toml")


class ExplorationTuiTests(unittest.IsolatedAsyncioTestCase):
    async def test_enter_submits_and_scope_approval_gates_child_requests(self):
        from textual.widgets import TextArea
        from sprig_agent.tui import ApprovalScreen, SprigApp
        from tests.test_tui import TuiTests

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "workspace"
            (root / "src").mkdir(parents=True)
            (root / "src" / "code.py").write_bytes(b"value = 42\n")
            captured = []
            responses = [
                answer("chat_completions", False, calls=[("explore", "explore", {
                    "task": "Inspect source", "path": "src", "requests": 2})]),
                answer("chat_completions", False, calls=[("read", "read_file", {"path": "src/code.py"})]),
                answer("chat_completions", False, text="Found value"),
                answer("chat_completions", False, text="Done"),
            ]
            with backend("chat_completions", responses, captured) as url:
                config = Config(root, "fixture", base_url=url, proxy="direct", explore_enabled=True, max_steps=2)
                app = SprigApp(config, provider=Provider(config), session_dir=Path(temp) / "sessions")
                try:
                    async with app.run_test(size=(80, 24)) as pilot:
                        editor = app.query_one("#task", TextArea)
                        editor.load_text("Inspect the module")
                        editor.focus()
                        await pilot.press("enter")
                        await TuiTests.until(self, pilot, lambda: isinstance(app.screen, ApprovalScreen))
                        self.assertEqual(len(captured), 1)
                        self.assertIn('EXPLORE "src"', app.screen.description)
                        approve = app.screen.query_one("#approve")
                        approve.focus()
                        await TuiTests.until(self, pilot, lambda: app.screen.focused is approve)
                        await pilot.press("enter")
                        await TuiTests.until(self, pilot, lambda: len(captured) == 4 and not app.busy)
                        self.assertEqual(report(app.messages)["findings"], "Found value")
                finally:
                    app.close()
