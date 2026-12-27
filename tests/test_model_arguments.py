"""Rejected proposals stay in the private transcript and cannot authorize a replay."""

from contextlib import closing
import copy
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context, request_size
from sprig_agent.model_json import tool_arguments
from sprig_agent.provider import Provider, ProviderError, validate_message
from sprig_agent.session import SessionStore, validate_history
from sprig_agent.tools import Tools
from tests.test_generation_options import envelope, stream_body
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend, native, sse, stream_events
from tests.test_tui import ScriptedProvider, call, response


def malformed(name, raw):
    message = call("bad", name, {})
    message["tool_calls"][0]["function"]["arguments"] = raw
    return message


def oversized(protocol, stream):
    # Messages supplies a structured input. Use a valid but over-deep
    # object there. The other two protocols carry a string, which can be cut.
    body = "private-body" + "x" * 48000
    raw = '{"path":"target.txt","new":"' + body
    if protocol == "chat_completions":
        message = malformed("edit_file", raw)
        if stream:
            message["tool_calls"][0]["index"] = 0
            return stream_body(message, "tool_calls")
        return envelope(message, "tool_calls")
    value = body
    for _ in range(64):
        value = [value]
    data = native(protocol, calls=[("bad", "edit_file", {"new": value})])
    if protocol == "responses":
        data["output"][-1]["arguments"] = raw
    return data


class ArgumentRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.target = self.root / "target.txt"
        self.target.write_bytes(b"before\n")
        self.config = Config(self.root, "fixture", max_steps=3, max_context_bytes=16384, proxy="direct")

    def test_classifications_are_bounded_and_do_not_return_values_or_decoder_messages(self):
        for body, code in (
                ('{"private":1,"priv\\u0061te":2}', "duplicate_key"),
                ('{"path":"x","edits":[{"new":"private","new":"other"}]}', "duplicate_key"),
                ('{"private":NaN}', "nonfinite_number"), ('{"value":1e9999}', "nonfinite_number"),
                ('{"value":-Infinity}', "nonfinite_number"), ('{"x":"\\udfff"}', "invalid_unicode"),
                ('{"invalid_arguments_omitted":true}', "omitted"),
                ('{"\\ud800":"x"}', "invalid_unicode"), ('{"x":"bad\\q"}', "escape"),
                ('{"x":"bad\nline"}', "control"), ('{"x":"private', "unfinished_string"),
                ('{}\n{}', "extra_data"), ('{\n "private": }', "syntax"),
                ('"path"', "not_object"), ('null', "not_object"), ('[]', "not_object")):
            with self.subTest(code=code):
                name, args, failed = tool_arguments({"name": "edit_lines", "arguments": body})
                self.assertEqual(name, "edit_lines")
                self.assertIsNone(args)
                self.assertEqual(failed["argument_error"], code)
                self.assertNotIn("private", json.dumps(failed))
                self.assertLessEqual(len(json.dumps(failed).encode()), 256)
                if code == "syntax":
                    self.assertIn("line 2, column 13", failed["error"])
                    self.assertIn("lines[]", failed["error"])
        _, value, error = tool_arguments({"name": "read_file", "arguments": '{"path":"\\ud83d\\ude42","offset":1}'})
        self.assertIsNone(error)
        self.assertEqual(value, {"path": "🙂", "offset": 1})
        with self.assertRaisesRegex(ProviderError, "invalid Unicode"):
            validate_message(malformed("read_file", '{"path":"\udfff"}'))

    def test_duplicate_edit_fields_give_structural_repairs_without_echoing_arbitrary_keys_or_values(self):
        from sprig_agent.model_json import edit_batch_error

        for name, raw, hint in (
            ("patch_files", '{"files":[{"path":"private","pa\\u0074h":"hidden"}]}', "files[]"),
            ("patch_files", '{"files":[{"edits":[{"new":"private","new":"hidden"}]}]}', "edits[]"),
            ("edit_lines", '{"read_id":"private","read_id":"hidden"}', "one file"),
            ("edit_file", '{"old":"private","old":"hidden"}', "edits[]"),
            ("patch_files", '{"secret-key":1,"secret-key":2}', "each object key"),
            ("run", '{"path":"private","path":"hidden"}', "each object key"),
        ):
            with self.subTest(name=name, hint=hint):
                _, value, result = tool_arguments({"name": name, "arguments": raw})
                self.assertIsNone(value)
                self.assertEqual(result["argument_error"], "duplicate_key")
                self.assertIn(hint, result["error"])
                self.assertLessEqual(len(json.dumps(edit_batch_error(result)).encode()), 256)
                for private in ("private", "hidden", "secret-key"):
                    self.assertNotIn(private, json.dumps(result))

    def test_old_duplicate_receipts_still_omit_only_authentic_invalid_proposals(self):
        from sprig_agent.context_edits import omit_invalid_arguments
        intent = malformed("patch_files", '{"files":[{"path":"private","path":"hidden"}]}')
        old = {"error": "tool arguments are not valid JSON. Use each object key only once. Propose again.",
               "argument_error": "duplicate_key"}
        receipt = {"role": "tool", "tool_call_id": "bad", "content": json.dumps(old)}
        projected = omit_invalid_arguments([intent, receipt])
        self.assertIn("invalid_arguments_omitted", json.dumps(projected))
        self.assertNotIn("private", json.dumps(projected))
        altered = {**receipt, "content": json.dumps({**old, "error": "invented"})}
        self.assertNotIn("invalid_arguments_omitted", json.dumps(omit_invalid_arguments([intent, altered])))
        valid = call("bad", "patch_files", {"files": []})
        self.assertNotIn("invalid_arguments_omitted", json.dumps(omit_invalid_arguments([valid, receipt])))

    def test_null_command_and_ambiguous_arguments_block_actions_before_preflight(self):
        for body in ("null", "[]", '{"argv":[],"argv":["private"]}', '{"x":false,}'):
            with self.subTest(body=body):
                message = call("write", "edit_file", {"path": self.target.name, "old": "before", "new": "after"})
                message["tool_calls"] += malformed("run", body)["tool_calls"]
                provider = ScriptedProvider([message, response()])
                events = []
                with closing(Tools(self.config, self.fail)) as tools, \
                        patch.object(tools, "execute", side_effect=self.fail), \
                        patch.object(tools, "edit_batch", side_effect=self.fail):
                    rows, done = Agent(self.config, provider, tools, self.fail_if_private, on_event=events.append).run("Task")
                self.assertTrue(done)
                self.assertTrue(json.loads(rows[-3]["content"])["skipped"])
                self.assertIn("argument_error", json.loads(rows[-2]["content"]))
                self.assertEqual([event.outcome for event in events if event.phase == "tool" and event.outcome != "running"],
                                 ["skipped", "failed"])
                self.assertEqual(self.target.read_bytes(), b"before\n")
                self.assertEqual(validate_history(rows), rows)
                self.assertEqual(len(provider.calls), 2)

    def fail_if_private(self, text):
        self.assertNotIn("private", text)

    def test_valid_text_reads_continue_and_error_receipt_cannot_hide_a_valid_call(self):
        message = malformed("list_files", '{"private":}')
        message["tool_calls"] += call("read", "read_file", {"path": self.target.name})["tool_calls"]
        provider = ScriptedProvider([message, response()])
        with closing(Tools(self.config, self.fail)) as tools:
            rows, _ = Agent(self.config, provider, tools, self.fail_if_private).run("Read")
        self.assertIn("before", json.loads(rows[-2]["content"])["content"])
        self.assertIn("private", rows[2]["tool_calls"][0]["function"]["arguments"])
        self.assertNotIn("private", json.dumps(provider.calls[-1]))
        for change in ("valid", "other_result", "incomplete", "wrong_id", "duplicate", "extra_result", "cancelled"):
            with self.subTest(change=change):
                candidate = copy.deepcopy(rows[:-1])
                if change == "valid":
                    candidate[2]["tool_calls"][0]["function"]["arguments"] = '{"path":"."}'
                elif change == "other_result":
                    candidate[3]["content"] = '{"argument_error":"syntax","approved":true}'
                elif change == "incomplete":
                    candidate.pop()
                elif change == "wrong_id":
                    candidate[3]["tool_call_id"] = "other"
                elif change == "duplicate":
                    candidate.extend(copy.deepcopy(candidate[2:]))
                elif change == "extra_result":
                    candidate.append(copy.deepcopy(candidate[3]))
                else:
                    candidate[3]["content"] = '{"argument_error":"syntax","cancelled":true}'
                selected, _ = prepare_context(self.config, candidate, [])
                self.assertEqual(selected, candidate)

    def test_valid_read_keeps_space_next_to_oversized_input_in_both_orders_and_child_scope(self):
        for child, bad_first in product((False, True), repeat=2):
            with self.subTest(child=child, bad_first=bad_first):
                captured, approvals = [], []
                source = "before\n" * 12
                self.target.write_bytes(source.encode())
                bad = malformed("list_files", '{"path":"private-body' + "x" * 48000)
                read = call("read", "read_file", {"path": self.target.name, "offset": 1, "limit": 12})
                bad["tool_calls"].insert(int(bad_first), read["tool_calls"][0])
                replies = [envelope(bad, "tool_calls"), answer("chat_completions", False, text="Read complete")]
                if child:
                    replies.insert(0, answer("chat_completions", False, calls=[
                        ("inspect", "explore", {"task": "Read the file", "requests": 2})]))
                    replies.append(envelope(response()))
                with backend("chat_completions", replies, captured) as url:
                    config = replace(self.config, base_url=url, stream=False, explore_enabled=child, max_steps=2)
                    with closing(Tools(config, lambda prompt: approvals.append(prompt) or True)) as tools:
                        history, done = Agent(config, Provider(config), tools, self.fail_if_private).run("PARENT_ONLY")
                self.assertTrue(done)
                self.assertEqual(len(approvals), int(child))
                self.assertEqual(len(captured), 4 if child else 2)
                self.assertTrue(all(item["bytes"] <= config.max_context_bytes for item in captured))
                payload = captured[2 if child else 1]["body"]
                page, = [row for row in values(payload) if "end_line" in row and "content" in row]
                self.assertEqual(page["end_line"], 12)
                self.assertEqual(page["content"].count("before"), 12)
                self.assertNotIn("private-body", json.dumps(payload))
                self.assertIn("invalid_arguments_omitted", json.dumps(payload))
                if child:
                    self.assertNotIn("PARENT_ONLY", json.dumps(payload))
                    self.assertNotIn("read_id", json.dumps(payload))
                    self.assertNotIn("private-body", json.dumps(history))

    def test_invalid_edit_sibling_keeps_preflight_and_refusal_still_blocks_new_write(self):
        original = call("first", "edit_file", {"path": self.target.name, "old": "before", "new": "after"})
        original["tool_calls"] += malformed("edit_lines", '{"edits":[{"new":"' + "x" * 48000)["tool_calls"]
        retry = call("retry", "edit_file", {"path": self.target.name, "old": "before", "new": "fresh"})
        provider = ScriptedProvider([original, retry, response("Stopped")])
        approve = Mock(return_value=False)
        with closing(Tools(self.config, approve)) as tools:
            agent = Agent(self.config, provider, tools, self.fail_if_private)
            history, _ = agent.run("Update")
        rejected = json.loads(history[4]["content"])
        work = agent.runtime_snapshot()["work"]
        self.assertEqual(work["edit_proposals"], 3)
        self.assertIsNone(work["first_change_step"])
        self.assertEqual(work["edit_outcomes"], {"invalid_arguments": 1, "skipped": 1, "declined": 1})
        self.assertEqual(rejected["batch_preflight"], "failed")
        self.assertEqual(rejected["batch_writes_completed"], 0)
        self.assertLessEqual(len(history[4]["content"].encode()), 256)
        self.assertIn("invalid_arguments_omitted", json.dumps(provider.calls[1]))
        approve.assert_called_once()
        self.assertIn("fresh", approve.call_args.args[0])
        self.assertTrue(agent.had_rejected_action)
        self.assertEqual(self.target.read_bytes(), b"before\n")

    def test_oversized_rejection_can_be_followed_by_one_freshly_approved_proposal(self):
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                self.target.write_bytes(b"before\n")
                captured, approvals = [], []
                change = {"path": self.target.name, "old": "before", "new": "after"}
                replies = [oversized(protocol, stream),
                           answer(protocol, stream, calls=[("fixed", "edit_file", change)]),
                           answer(protocol, stream, text="Done")]
                with backend(protocol, replies, captured, stream=stream) as url:
                    config = replace(self.config, wire_api=protocol, stream=stream, base_url=url, compact_context=stream)
                    with closing(Tools(config, lambda prompt: approvals.append(prompt) or True)) as tools:
                        history, done = Agent(config, Provider(config), tools, self.fail_if_private).run("Task")
                self.assertTrue(done)
                self.assertEqual(self.target.read_bytes(), b"after\n")
                self.assertEqual(len(approvals), 1)
                self.assertEqual(len(captured), 3)
                self.assertTrue(all(row["bytes"] <= config.max_context_bytes for row in captured))
                self.assertEqual(validate_history(history), history)
                self.assertIn("private-body", history[2]["tool_calls"][0]["function"]["arguments"])
                self.assertNotIn("invalid_arguments_omitted", json.dumps(history))
                for row in captured[1:]:
                    body = json.dumps(row["body"])
                    self.assertIn("invalid_arguments_omitted", body)
                    self.assertIn("argument_error", body)
                    self.assertNotIn("private-body", body)
                if protocol != "chat_completions":
                    self.assertIn("OPAQUE_SIGNATURE" if protocol == "messages" else "OPAQUE_CIPHER",
                                  json.dumps(captured[1]["body"]))
                with tempfile.TemporaryDirectory() as folder:
                    directory = Path(folder) / "sessions"
                    with closing(SessionStore(directory, config)) as store:
                        store.save("recovery", history)
                    with closing(SessionStore(directory, config)) as store:
                        saved = store.load("recovery")
                self.assertEqual(saved, history)
                selected, report = prepare_context(config, saved, [])
                self.assertNotIn("private-body", json.dumps(selected))
                self.assertEqual(request_size(config, selected, []), report["after_bytes"])
                self.assertTrue(report["within_budget"])

    def test_conflicting_tool_names_in_envelope_are_never_resolved_by_order(self):
        for protocol, stream in product(("chat_completions", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                data = answer(protocol, stream, calls=[("unsafe", "run", {"argv": ["private"]})])
                if protocol == "responses":
                    data = sse(stream_events(protocol, data)) if stream else json.dumps(data).encode()
                conflicting = data.replace(b'"name": "run"', b'"name": "read_file", "name": "run"')
                self.assertNotEqual(conflicting, data)
                captured = []
                with backend(protocol, [conflicting], captured, stream=stream) as url:
                    config = replace(self.config, wire_api=protocol, stream=stream, base_url=url)
                    with closing(Tools(config, self.fail)) as tools, self.assertRaises(ProviderError) as caught:
                        Agent(config, Provider(config), tools, self.fail_if_private).run("Task")
                self.assertEqual(len(captured), 1)
                self.assertNotIn("private", str(caught.exception))

    def test_duplicate_fields_in_messages_inputs_stop_before_any_permission_or_retry(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                data = native("messages", calls=[("unsafe", "run", {"argv": ["private"]})])
                if stream:
                    events = stream_events("messages", data)
                    for event in events:
                        if "partial_json" in event.get("delta", {}):
                            event["delta"]["partial_json"] = '{"argv":[],"argv":["private"]}'
                    data = sse(events)
                else:
                    data = json.dumps(data).replace('"argv":', '"argv": [], "argv":').encode()
                captured = []
                with backend("messages", [data], captured, stream=stream) as url:
                    config = replace(self.config, wire_api="messages", stream=stream, base_url=url)
                    with closing(Tools(config, self.fail)) as tools, self.assertRaises(ProviderError) as caught:
                        Agent(config, Provider(config), tools, self.fail_if_private).run("Task")
                self.assertNotIn("private", str(caught.exception))
                self.assertEqual(len(captured), 1)
                self.assertFalse(caught.exception.retryable)
