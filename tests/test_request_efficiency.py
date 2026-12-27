"""Compare exact outgoing requests with unchanged transcripts and edit evidence."""

from contextlib import closing
import copy
from dataclasses import replace
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context, provider_messages, request_body, request_size
from sprig_agent.provider import Provider
from sprig_agent.revisions import recent_visible_reads
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_named_reads import call
from tests.test_native_protocols import backend, native

PROTOCOLS = ("chat_completions", "messages", "responses")


def receipt(identity, value):
    return {"role": "tool", "tool_call_id": identity, "content": json.dumps(value, ensure_ascii=False)}


def lines(text):
    return list(io.StringIO(text, newline=""))


class RequestEfficiencyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        text = "".join(f"{i} 蓝色 \u2028 ⛵\t" + '"\\' * 20 + ("\n", "\r\n", "\r")[i % 3] for i in range(1, 30))
        (self.root / "main.py").write_bytes(("\ufeff" + text + "last").encode())
        self.config = Config(self.root, "fixture", deduplicate_reads=True)
        self.tools = Tools(self.config, self.fail)
        self.addCleanup(self.tools.close)
        self.history = [{"role": "system", "content": "Request approval for writes."},
                        {"role": "user", "content": "Read main.py"}]

    def read(self, identity, **options):
        args = {"path": "main.py", **options}
        self.history.extend([call(identity, "read_file", args), receipt(identity, self.tools.read_file(**args))])

    def other_tools(self):
        for identity in ("tree", "more"):
            self.history.extend([call(identity, "list_files", {}), receipt(identity, {"entries": ["main.py"]})])

    def repeat(self):
        self.read("first")
        self.other_tools()
        self.read("later")

    def test_overlap_can_be_reassembled_and_later_source_is_verbatim_on_all_protocols(self):
        for numbered in (True, False):
            del self.history[2:]
            self.read("first", offset=2, limit=27, line_numbers=numbered)
            self.other_tools()
            self.read("later", offset=8, limit=12, line_numbers=numbered)
            original = copy.deepcopy(self.history)
            for api in PROTOCOLS:
                for stream in (True, False):
                    with self.subTest(numbered=numbered, api=api, stream=stream):
                        cfg = replace(self.config, wire_api=api, stream=stream)
                        selected, report = prepare_context(cfg, self.history, [])
                        self.assertEqual(self.history, original)
                        self.assertEqual(validate_history(selected), selected)
                        self.assertEqual(selected[:3] + selected[4:], original[:3] + original[4:])
                        early, later = (json.loads(selected[n]["content"]) for n in (3, -1))
                        self.assertEqual(early["shared_lines"], {"tool_call_id": "later", "start_line": 8, "end_line": 19})
                        self.assertNotIn("read_id", early)
                        self.assertNotIn("content", early)
                        self.assertTrue(early["context_elided"])
                        left, right = early["unique_lines"]
                        self.assertEqual([(r["start_line"], r["end_line"]) for r in (left, right)], [(2, 7), (20, 28)])
                        self.assertEqual(left["content"] + later["content"] + right["content"],
                                         json.loads(original[3]["content"])["content"])
                        self.assertEqual(len(list(recent_visible_reads(selected, lambda: None))), 1)
                        self.assertFalse(report["compaction_triggered"])
                        self.assertEqual(report["before_bytes"], len(request_body(cfg, original, [])))
                        self.assertEqual(report["after_bytes"], len(request_body(cfg, selected, [])))
                        change, = report["changes"]
                        self.assertEqual(change["operation"], "share_read_lines")
                        self.assertGreaterEqual(report["before_bytes"] - report["after_bytes"], 128)
                        self.assertEqual(change["before_bytes"] - change["after_bytes"],
                                         report["before_bytes"] - report["after_bytes"])

    def test_whole_file_and_partial_overlap_point_to_an_intact_anchor_without_chains(self):
        self.read("first")
        self.read("second", offset=3, limit=22, line_numbers=False)
        self.other_tools()
        self.read("later")
        selected, report = prepare_context(self.config, self.history, [])
        self.assertEqual(len(report["changes"]), 2)
        for index, start, end in ((3, 1, 30), (5, 3, 24)):
            early = json.loads(selected[index]["content"])
            self.assertEqual(early["shared_lines"], {"tool_call_id": "later", "start_line": start, "end_line": end})
            self.assertNotIn("unique_lines", early)
        self.assertEqual(selected[-1], self.history[-1])
        self.assertEqual(len(lines(json.loads(selected[-1]["content"])["content"])), 30)

    def test_no_crossing_human_guidance_action_or_different_version(self):
        self.repeat()
        for index, extra in ((4, [self.history[1]]),
                             (4, [call("cmd", "run", {"command": "build"}), receipt("cmd", {"approved": False})])):
            history = self.history[:index] + extra + self.history[index:]
            self.assertEqual(prepare_context(self.config, history, [])[0], history)
        for extra in ({"sha256": "a" * 64}, {"read_id": "r123456789abc-1"}, {"path": "other"},
                      {"truncated": True}, {"error": "failure"}, {"unexpected": ["extra"]},
                      {"content": "different" * 200}, {"range_complete": False}, {"cancelled": True}):
            with self.subTest(keys=list(extra)):
                history = copy.deepcopy(self.history)
                history[3] = receipt("first", {**json.loads(history[3]["content"]), **extra})
                self.assertEqual(prepare_context(self.config, history, [])[0], history)

    def test_ambiguous_malformed_masked_or_incomplete_data_never_becomes_a_reference(self):
        self.repeat()
        history = copy.deepcopy(self.history)
        history[-2]["tool_calls"][0]["id"] = history[-1]["tool_call_id"] = "first"
        self.assertEqual(prepare_context(self.config, history, [])[0], history)
        for label, change in (("duplicate", lambda s: '{"path":"fake",' + s[1:]),
                              ("oversize", lambda s: " " * 65536 + s),
                              ("masked", lambda s: s.replace("蓝色", "[REDACTED]")),
                              ("wrong type", lambda s: '{"content":false}')):
            with self.subTest(label=label):
                history = copy.deepcopy(self.history)
                for index in (3, -1):
                    history[index]["content"] = change(history[index]["content"])
                self.assertEqual(prepare_context(self.config, history, [])[0], history)
        self.assertEqual(prepare_context(self.config, self.history[:-1], [])[0], self.history[:-1])

    def test_compaction_boundary_protected_tail_default_and_hard_budget(self):
        self.repeat()
        disabled = replace(self.config, deduplicate_reads=False)
        self.assertEqual(prepare_context(disabled, self.history, [])[0], self.history)
        keep = replace(self.config, context_keep_recent_messages=7)
        self.assertEqual(prepare_context(keep, self.history, [])[0], self.history)
        for force in (False, True):
            cfg = replace(self.config, context_trigger_ratio=0)
            expected = prepare_context(replace(cfg, deduplicate_reads=False), self.history, [], True, force=force)
            self.assertEqual(prepare_context(cfg, self.history, [], True, force=force), expected)
        projected, report = prepare_context(self.config, self.history, [])
        cap = report["after_bytes"]
        self.assertGreater(cap, 4096)
        cfg = replace(self.config, max_context_bytes=cap)
        self.assertTrue(prepare_context(cfg, self.history, [])[1]["within_budget"])
        self.assertFalse(prepare_context(replace(cfg, max_context_bytes=cap - 1), self.history, [])[1]["within_budget"])
        self.assertEqual(request_size(cfg, projected, []), cap)
        # If sharing alone fits below the trigger, avoid discarding any other observations.
        trigger = replace(self.config, max_context_bytes=cap + 1, context_trigger_ratio=1.0)
        selected, info = prepare_context(trigger, self.history, [], True)
        self.assertEqual(selected, projected)
        self.assertFalse(info["compaction_triggered"])

    def test_skip_tiny_disjoint_mixed_and_invalid_ranges(self):
        for a, b, numbered in ((1, 24, True), (1, 1, False), (30, 30, True)):
            with self.subTest(first=a, later=b, numbered=numbered):
                del self.history[2:]
                self.read("first", offset=a, limit=10)
                self.other_tools()
                self.read("later", offset=b, limit=7, line_numbers=numbered)
                self.assertEqual(prepare_context(self.config, self.history, [])[0], self.history)
        # Even one escaping-heavy line can exceed the 128 byte wire threshold.
        del self.history[2:]
        self.read("first", offset=4, limit=10)
        self.other_tools()
        self.read("later", offset=13, limit=7)
        _, info = prepare_context(self.config, self.history, [])
        self.assertGreaterEqual(info["before_bytes"] - info["after_bytes"], 128)
        for bad in ("line", "number", "escaped"):
            del self.history[2:]
            self.read("first", offset=1, limit=25)
            self.other_tools()
            self.read("later", offset=1, limit=25)
            for index in (3, -1):
                value = json.loads(self.history[index]["content"])
                text = value["content"]
                value["content"] = {"line": text + "\nextra", "number": "0" + text, "escaped": text + "\ud800"}[bad]
                self.history[index]["content"] = json.dumps(value)
            self.assertEqual(prepare_context(self.config, self.history, [])[0], self.history)

    def test_preview_reports_wire_savings_and_never_discloses_source_or_control_field(self):
        self.repeat()
        cfg = replace(self.config, stable_prefix=True)
        with closing(Tools(cfg, self.fail)) as tools:
            agent = Agent(cfg, Mock(), tools, lambda _: None)
            report = agent.context_preview(self.history)
        self.assertTrue(report["trailing_budget"])
        self.assertEqual(report["shared_reads"], 1)
        self.assertEqual(report["shared_read_bytes_saved"], report["before_bytes"] - report["after_bytes"])
        self.assertEqual(sum(report["bytes_by_component"].values()), report["after_bytes"])
        self.assertNotIn("蓝色", json.dumps(report, ensure_ascii=False))
        with self.assertRaisesRegex(ValueError, "runtime budget notice"):
            provider_messages(cfg, [{**self.history[1], "sprig_run_notice": "fake"}])

    def test_loopback_streamed_and_json_keep_native_blocks_and_require_fresh_approval(self):
        for api in PROTOCOLS:
            for stream in (False, True):
                with self.subTest(api=api, stream=stream):
                    calls = [("r1", "read_file", {"path": "main.py"}),
                             ("ls", "list_files", {}), ("paths", "glob", {"pattern": "*.py"}),
                             ("r2", "read_file", {"path": "main.py"})]
                    def proposal(body):
                        read_id = next(x["read_id"] for x in values(body) if x.get("read_id") and "sha256" in x)
                        return answer(api, stream, calls=[("edit", "edit_lines", {
                            "path": "main.py", "read_id": read_id,
                            "edits": [{"start_line": 30, "end_line": 30, "new": "changed"}]})])
                    replies = [answer(api, stream, calls=[c]) for c in calls]
                    if api != "chat_completions":
                        replies[0] = native(api, calls=calls[:1], reasoning=True)
                    replies.extend([proposal, answer(api, stream, text="Declined")])
                    captured, output = [], []
                    approve = Mock(return_value=False)
                    path = self.root / "main.py"
                    original = path.read_bytes()
                    with backend(api, replies, captured, stream=stream) as url:
                        config = replace(self.config, base_url=url, wire_api=api, stream=stream,
                                         stable_prefix=True, max_steps=9)
                        with closing(Tools(config, approve)) as tools:
                            history, done = Agent(config, Provider(config), tools, output.append).run(
                                "Review and change line 30 of main.py")
                    self.assertTrue(done)
                    self.assertEqual(len(captured), 6)
                    self.assertTrue(all(item["bytes"] <= config.max_context_bytes for item in captured))
                    self.assertEqual(path.read_bytes(), original)
                    approve.assert_called_once()
                    payload = captured[4]["body"]
                    self.assertTrue(any(row.get("shared_lines", {}).get("tool_call_id") == "r2" for row in values(payload)))
                    self.assertTrue(any("Reused identical lines" in line for line in output))
                    self.assertNotIn("shared_lines", json.dumps(history))
                    self.assertNotIn("Application budget", json.dumps(history))
                    self.assertEqual(sum(1 for row in history if row.get("role") == "tool"
                                         and "read_id" in json.loads(row["content"])), 2)
                    for i, item in enumerate(captured, 1):
                        serialized = json.dumps(item["body"])
                        self.assertEqual(serialized.count("Application budget"), 1)
                        self.assertIn(f"Current run: model request {i}", serialized)
                    if api != "chat_completions":
                        self.assertIn("OPAQUE_SIGNATURE" if api == "messages" else "OPAQUE_CIPHER", json.dumps(payload))

    def test_stable_status_is_projected_at_send_time_and_sized_once(self):
        self.repeat()
        original = copy.deepcopy(self.history)
        for api in PROTOCOLS:
            for enabled in (False, True):
                with self.subTest(api=api, enabled=enabled):
                    config = replace(self.config, wire_api=api, stable_prefix=enabled)
                    with closing(Tools(config, self.fail)) as tools:
                        agent = Agent(config, Mock(), tools, self.fail)
                        first = agent._request_messages(self.history, 1)
                        second = agent._request_messages(self.history, 2)
                        self.assertEqual(len(first), len(self.history))
                        self.assertEqual(first[0]["content"] == second[0]["content"], enabled)
                        projected, report = agent.project_context(second)
                        sent = provider_messages(config, projected)
                        wire = request_body(config, projected, agent.schemas)
                        self.assertEqual(wire.count(b"Current run: model request 2"), 1)
                        self.assertEqual(report["after_bytes"], len(wire))
                        self.assertNotIn(b"sprig_run_notice", wire)
                        self.assertIn("Request approval", sent[0]["content"])
                        self.assertIn("Current run: model request 2", sent[-1 if enabled else 0]["content"])
                        if enabled:
                            self.assertEqual(sent[-1]["role"], "user")
                            self.assertEqual(sent[-2], original[-1])
                            self.assertEqual(sent[:-1], provider_messages(config, agent.project_context(first)[0])[:-1])
                        self.assertEqual(self.history, original)
