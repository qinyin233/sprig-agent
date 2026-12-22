"""Git availability belongs to the current request, not the transcript."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context, request_size
from sprig_agent.filesystem import Directory
from sprig_agent.provider import Provider
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer
from tests.test_native_protocols import backend


ABSENT = "No .git marker"
GIT = {"git_status", "git_diff"}
PROTOCOLS = ("chat_completions", "messages", "responses")


class GitContextTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "selected"
        self.root.mkdir()
        self.config = Config(self.root, "fixture", proxy="direct", max_steps=3)
        self.approve = Mock(return_value=False)

    def test_refreshes_between_requests_on_all_protocols_without_sending_paths_or_marker_contents(self):
        marker = self.root.parent / ".git"
        for protocol in PROTOCOLS:
            for stream in (False, True):
                with self.subTest(protocol=protocol, stream=stream):
                    captured, saved = [], []

                    def add_marker(_):
                        marker.write_text("gitdir: private-registration", encoding="utf-8")
                        return answer(protocol, stream, calls=[("first", "list_files", {})])

                    def remove_marker(_):
                        marker.unlink()
                        return answer(protocol, stream, calls=[("second", "list_files", {})])

                    replies = [add_marker, remove_marker, answer(protocol, stream, text="Done")]
                    with backend(protocol, replies, captured, stream=stream) as url:
                        cfg = replace(self.config, base_url=url, wire_api=protocol, stream=stream)
                        with closing(Tools(cfg, self.approve)) as tools:
                            agent = Agent(cfg, Provider(cfg), tools, lambda _: None,
                                          checkpoint=lambda rows: saved.append(json.dumps(rows)))
                            task = "Inspect the local files"
                            preview = agent.context_preview([{"role": "system", "content": "old"},
                                                             {"role": "user", "content": task}])
                            history, complete = agent.run(task)
                    self.assertTrue(complete)
                    self.assertEqual(len(captured), 3)
                    self.assertEqual(captured[0]["bytes"], preview["after_bytes"])
                    for index, request in enumerate(captured):
                        body = request["body"]
                        names = {tool.get("function", tool)["name"] for tool in body["tools"]}
                        self.assertEqual(names & GIT, GIT if index == 1 else set())
                        wire = json.dumps(body)
                        self.assertEqual(wire.count(ABSENT), int(index != 1))
                        self.assertNotIn(self.root.parent.name, wire)
                        self.assertNotIn("private-registration", wire)
                    self.assertNotIn(ABSENT, json.dumps([saved, history]))
                    self.approve.assert_not_called()

    def test_inconclusive_markers_do_not_offer_tools_or_claim_absence(self):
        with closing(Tools(self.config, self.approve)) as tools:
            agent = Agent(self.config, None, tools, lambda _: None)
            for error in (PermissionError(), OSError(), None):
                info = SimpleNamespace(st_mode=stat.S_IFLNK)
                with self.subTest(error=error), patch.object(Directory, "stat", side_effect=error, return_value=info):
                    self.assertIsNone(tools.git_checkout_marker())
                    messages, report = prepare_context(self.config, [{"role": "system", "content": "s"}], agent.schemas)
                    self.assertIs(agent._finalize_request(messages, report), agent.schemas)
                    self.assertEqual(messages[0]["content"], "s")
            with patch.object(Path, "lstat", side_effect=PermissionError()):
                self.assertIsNone(tools.git_checkout_marker())
            info = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
            with patch.object(Directory, "stat", return_value=info):
                self.assertIsNone(tools.git_checkout_marker())
        self.approve.assert_not_called()

    def test_restricted_tools_do_not_probe_and_a_single_enabled_tool_stays_independent(self):
        (self.root / ".git").mkdir()
        with patch("sprig_agent.git_status.checkout_marker", side_effect=AssertionError("unexpected probe")):
            for cfg in (replace(self.config, read_only=True), replace(self.config, disabled_tools=("run",)),
                        replace(self.config, disabled_tools=tuple(sorted(GIT)))):
                with closing(Tools(cfg, self.approve)) as tools:
                    self.assertIsNone(tools.git_checkout_marker())
        cfg = replace(self.config, disabled_tools=("git_status",))
        with closing(Tools(cfg, self.approve)) as tools:
            agent = Agent(cfg, None, tools, lambda _: None)
            messages, report = prepare_context(cfg, [{"role": "system", "content": "s"}], agent.schemas)
            offered = agent._finalize_request(messages, report)
            self.assertEqual({schema["function"]["name"] for schema in offered} & GIT, {"git_diff"})
            self.assertEqual(messages[0]["content"], "s")
        self.approve.assert_not_called()

    def test_no_hint_or_git_tools_at_request_ceiling_or_compaction_trigger(self):
        for exists in (False, True):
            if exists:
                (self.root / ".git").mkdir()
            for protocol in PROTOCOLS:
                for compact in (False, True):
                    with self.subTest(exists=exists, protocol=protocol, compact=compact):
                        cfg = replace(self.config, wire_api=protocol, compact_context=compact)
                        with closing(Tools(cfg, self.approve)) as tools:
                            agent = Agent(cfg, None, tools, lambda _: None)
                            rows = [{"role": "system", "content": "s"}, {"role": "user", "content": "inspect"}]
                            before = request_size(cfg, rows, agent.schemas)
                            if compact:
                                agent.config = replace(cfg, context_trigger_ratio=(before + 1) / cfg.max_context_bytes)
                            messages, report = prepare_context(agent.config, rows, agent.schemas, compact)
                            if not compact:
                                report["budget_bytes"] = before
                            agent._offered_schemas = agent._finalize_request(messages, report)
                            self.assertIs(agent._offered_schemas, agent.schemas)
                            self.assertEqual(messages, rows)
                            self.assertEqual(report["after_bytes"], before)
                            self.assertFalse(report["compaction_triggered"])
                            for name in GIT:
                                self.assertIn("not offered", agent._execute_model_tool(name, {})["error"])
        self.approve.assert_not_called()

    def test_requested_git_command_still_reaches_fresh_approval(self):
        calls = [("probe", "run", {"argv": ["git", "status", "--short"]})]
        captured = []
        replies = [answer("chat_completions", False, calls=calls),
                   answer("chat_completions", False, text="Declined")]
        with backend("chat_completions", replies, captured) as url:
            cfg = replace(self.config, base_url=url)
            with closing(Tools(cfg, self.approve)) as tools:
                history, _ = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Run git status --short")
        self.assertIn(ABSENT, json.dumps(captured[0]["body"]))
        self.approve.assert_called_once()
        self.assertIs(json.loads(next(row["content"] for row in history if row["role"] == "tool"))["approved"], False)
