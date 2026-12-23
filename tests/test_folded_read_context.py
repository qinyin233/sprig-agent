"""Native and Chat inspection history at tight budgets, with real file versions."""
from contextlib import closing
import copy
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context, request_body, request_payload
from sprig_agent.native_protocols import parse_response
from sprig_agent.provider import Provider, ProviderError
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_context_folding import projected_inspections
from tests.test_glob_protocols import answer, values
from tests.test_named_reads import call
from tests.test_native_protocols import backend, native


APIS = ("chat_completions", "messages", "responses")


def append(history, api, rows, *, reasoning=False, text=None):
    calls = [(identity, name, args) for identity, name, args, _ in rows]
    if api == "chat_completions":
        turn = call(*calls[0])
        for other in calls[1:]:
            turn["tool_calls"].extend(call(*other)["tool_calls"])
        turn["content"] = text
        if reasoning:
            turn["reasoning_content"] = "fixture"
    else:
        turn = parse_response(api, native(api, text, calls, reasoning=reasoning))
    history.append(turn)
    history.extend({"role": "tool", "tool_call_id": identity, "content": json.dumps(result, ensure_ascii=False)}
                   for identity, _, _, result in rows)


class FoldedReadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "calc.py"
        self.code = "def answer():\r\n    count = 42  # 计算结果\r\n    return typo\r\n".encode()
        self.path.write_bytes(self.code)
        (self.root / "stuff.py").write_bytes(b"# fact about the data: line ends here\n" * 300)
        check = (sys.executable, "-I", "-B", "-c", "import runpy; assert runpy.run_path('calc.py')['answer']() == 42")
        self.config = Config(self.root, "fixture", compact_context=True, checks=(check,), max_steps=1,
                             max_context_bytes=16384, context_keep_read_bytes=600, proxy="direct")
        with closing(Tools(self.config, self.fail)) as tools:
            self.rows = []
            for i in range(22):
                args = {"path": "stuff.py", "offset": i * 6 + 1, "limit": 6, "line_numbers": True}
                self.rows.append((f"prior_{i}", "read_file", args, tools.execute("read_file", args)))
            args = {"path": "calc.py", "symbol": "answer", "line_numbers": True}
            self.target = ("target", "read_file", args, tools.execute("read_file", args))
            self.tail = tools.execute("list_files", {})

    def history(self, api, *, reasoning=False, paired=False):
        history = [{"role": "system", "content": "system"},
                   {"role": "user", "content": "Fix answer. Keep existing behaviour elsewhere."}]
        width = 2 if paired else 1
        for n in range(0, len(self.rows), width):
            append(history, api, self.rows[n:n + width], reasoning=reasoning)
        append(history, api, [self.target], reasoning=reasoning)
        for i in range(3):
            append(history, api, [(f"keep_{i}", "list_files", {}, self.tail)], reasoning=reasoning)
        self.assertEqual(validate_history(history), history)
        return history

    def project(self, cfg, history):
        original = copy.deepcopy(history)
        with closing(Tools(cfg, self.fail)) as tools:
            agent = Agent(cfg, None, tools, self.fail)
            messages = list(history)
            agent._refresh_instructions(messages)
            request = agent._request_messages(messages, 1)
            selected, report = agent.project_context(request)
            self.assertEqual(report["after_bytes"], len(request_body(cfg, selected, agent.schemas)))
        self.assertEqual(validate_history(selected), selected)
        self.assertEqual(history, original)
        self.assertEqual(selected[-6:], history[-6:])
        return selected, report

    def test_named_snapshot_is_restored_after_folding_with_exact_wire_savings(self):
        for api, paired in product(APIS, (True, False)):
            with self.subTest(api=api, paired=paired):
                cfg = replace(self.config, wire_api=api)
                history = self.history(api, paired=paired)
                selected, report = self.project(cfg, history)
                self.assertTrue(report["within_budget"])
                self.assertTrue(report["folded_inspections"])
                self.assertEqual(report["before_bytes"] - report["after_bytes"],
                                 sum(c["before_bytes"] - c["after_bytes"] for c in report["changes"]))
                visible = projected_inspections(selected)
                self.assertEqual(set(visible), set(projected_inspections(history)))
                snapshot = visible["target"][2]
                self.assertEqual(snapshot["content"], self.target[-1]["content"])
                self.assertTrue(snapshot["context_retained"])
                self.assertNotIn("read_id", snapshot)
                entry, = report["retained_reads"]
                self.assertEqual(history[entry["message"]]["tool_call_id"], "target")
                self.assertEqual(report["retained_read_bytes"], entry["bytes"])
                self.assertLessEqual(entry["bytes"], cfg.context_keep_read_bytes)
                for index, name, args, result in self.rows:
                    seen_name, seen_args, observed = visible[index]
                    self.assertEqual((seen_name, seen_args), (name, args))
                    self.assertTrue(observed["context_elided"])
                    self.assertEqual(observed["range_complete"], result["range_complete"])
                    self.assertNotIn("content", observed)
                for cap in (0, entry["bytes"] - 1):
                    _, smaller = self.project(replace(cfg, context_keep_read_bytes=cap), history)
                    self.assertNotIn("target", [r["tool_call_id"] for r in smaller["retained_reads"]])
                    self.assertTrue(smaller["within_budget"])

    def test_resume_reserves_space_for_a_verified_version_before_optional_old_source(self):
        for api, count in product(APIS, (5, 14)):
            with self.subTest(api=api, count=count):
                history = self.history(api)[:2 + count * 2]
                cfg = replace(self.config, wire_api=api, context_trigger_ratio=0,
                              context_keep_read_bytes=1000, max_context_bytes=131072)
                _, preview = self.project(cfg, history)
                self.assertEqual(len(preview["retained_reads"]), 1)
                # The snapshot alone fills this budget. With enough repeated
                # omissions we can fit both it and the revalidation notice.
                cfg = replace(cfg, max_context_bytes=preview["after_bytes"])
                with closing(Tools(cfg, self.fail)) as tools:
                    agent = Agent(cfg, None, tools, self.fail)
                    agent._refresh_instructions(history)
                    request = agent._request_messages(history, 1)
                    with patch.object(tools, "revalidate_resume_reads", wraps=tools.revalidate_resume_reads) as verify:
                        projected, report = agent.project_context(request, resume_reads=True)
                        verify.assert_not_called()
                        self.assertFalse(tools.read_versions.snapshot())
                        schemas = agent._finalize_request(projected, report, step=1, resume_reads=True)
                        verify.assert_called_once()
                    self.assertIn("Revalidated source", projected[0]["content"])
                    self.assertEqual(len(report["retained_reads"]), int(count == 14))
                    self.assertEqual(report["after_bytes"], len(request_body(cfg, projected, schemas)))
                    self.assertLessEqual(report["after_bytes"], cfg.max_context_bytes)

    def test_reasoning_keeps_original_items_and_pairs_even_when_the_request_cannot_fit(self):
        for api in APIS:
            cfg = replace(self.config, wire_api=api, context_keep_read_bytes=0, context_trigger_ratio=0,
                          max_context_bytes=131072, preserve_reasoning=api == "chat_completions")
            history = self.history(api, reasoning=True)
            before, initial = self.project(cfg, history)
            for shrink, fits in ((500, True), (4000, False)):
                with self.subTest(api=api, shrink=shrink):
                    tight = replace(cfg, max_context_bytes=initial["after_bytes"] - shrink)
                    selected, report = self.project(tight, history)
                    self.assertEqual(report["within_budget"], fits)
                    self.assertFalse(report["folded_inspections"])
                    self.assertEqual(len(selected), len(history))
                    self.assertEqual(report["before_bytes"] - report["after_bytes"],
                                     sum(c["before_bytes"] - c["after_bytes"] for c in report["changes"]))
                    for old, new in zip(before, selected):
                        if old != new:
                            self.assertEqual(old["role"], "tool")
                            expected = json.loads(old["content"])
                            self.assertTrue(expected["context_elided"])
                            self.assertIn("omitted", expected.pop("note"))
                            self.assertEqual(json.loads(new["content"]), expected)
                    self.assertEqual(selected[3], before[3])
                    disabled, _ = prepare_context(tight, history, [], False)
                    self.assertEqual(disabled, history)

    def test_opaque_adjacent_turns_failures_and_partial_batches_keep_their_protocol(self):
        for api in ("messages", "responses"):
            with self.subTest(api=api):
                cfg = replace(self.config, wire_api=api, context_keep_read_bytes=0, max_context_bytes=14336)
                history = self.history(api)
                tail = history[-6:]
                del history[-6:]
                # A ledger must not introduce text before signed thinking in
                # the next Messages turn, even when its own calls are plain.
                append(history, api, [("reason", "list_files", {}, self.tail)], reasoning=True)
                append(history, api, [("text", "list_files", {}, self.tail)], text="Do not change scope")
                append(history, api, [("sibling", "list_files", {}, self.tail),
                                      ("failure", "read_file", {"path": ".env"}, {"error": "blocked"})])
                history.extend(tail)
                selected, report = self.project(cfg, history)
                self.assertTrue(report["folded_inspections"])
                for name in ("reason", "text", "sibling", "failure"):
                    self.assertIn(next(row for row in history if row.get("tool_call_id") == name), selected)
                    self.assertIn(next(row for row in history if any(c["id"] == name for c in row.get("tool_calls", []))),
                                  selected)
                if api == "messages":
                    wire = request_payload(cfg, selected, [])
                    turn, = [m for m in wire["messages"] if any(b["type"] == "thinking" for b in m["content"])]
                    self.assertEqual(turn["content"][0]["type"], "thinking")
                bad = copy.deepcopy(history)
                bad[2]["tool_calls"][0]["function"]["name"] = "edit_file"
                with self.assertRaises(ProviderError):
                    prepare_context(cfg, bad, [], True)

    def test_no_resurrection_of_superseded_file_or_invalid_read_version(self):
        for api in APIS:
            for action in ("error", "version", "incomplete"):
                with self.subTest(api=api, action=action):
                    cfg = replace(self.config, wire_api=api)
                    history = self.history(api)
                    old = self.target[-1]
                    updated = {"error": {"error": "read failed"},
                               "version": {**old, "content": "new version", "sha256": "b" * 64},
                               "incomplete": {**old, "symbol_complete": False}}[action]
                    history = history[:-6]
                    append(history, api, [("newer", "read_file", self.target[2], updated)])
                    history.extend({"role": "assistant", "content": "Checking."} for _ in range(6))
                    selected, info = self.project(cfg, history)
                    self.assertTrue(info["folded_inspections"])
                    self.assertNotIn("target", [row["tool_call_id"] for row in info["retained_reads"]])
                    self.assertNotIn("return typo", json.dumps(selected))

    def test_cancellation_in_second_projection_does_not_mutate_saved_history(self):
        import sprig_agent.context as context
        history = self.history("messages")
        original = copy.deepcopy(history)
        fold = context.fold_inspections

        def interrupt(*args, **kwargs):
            if kwargs["protected"]:
                raise KeyboardInterrupt
            return fold(*args, **kwargs)

        with patch.object(context, "fold_inspections", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.project(replace(self.config, wire_api="messages"), history)
        self.assertEqual(history, original)

    def test_summary_groups_only_elided_successes_with_original_result_numbers(self):
        for api in APIS:
            with self.subTest(api=api):
                cfg = replace(self.config, wire_api=api, preserve_reasoning=api == "chat_completions")
                history = self.history(api, paired=True, reasoning=True)
                history[4]["content"] = json.dumps({"error": "blocked", "approved": False})
                original = copy.deepcopy(history)
                with closing(Tools(cfg, self.fail)) as tools:
                    agent = Agent(cfg, None, tools, self.fail)
                    request, report = agent._summary_input(history)
                    self.assertEqual(len(request_body(agent._summary_config(), request, [])), report["input_bytes"])
                self.assertEqual(history, original)
                self.assertTrue(report["input_fits"])
                self.assertFalse(report["partial_source"])
                body = request[1]["content"]
                for token in ("reasoning_content", "native_state", "PRIVATE_REASON", "OPAQUE_SIGNATURE", "OPAQUE_CIPHER"):
                    self.assertNotIn(token, body)
                data = json.loads(body)
                self.assertEqual(data["inspection_columns"], ["result_message", "call_id", "tool", "arguments", "result"])
                self.assertIn("tool_calls", data["messages"][1])
                self.assertEqual(data["messages"][3]["content"], history[4]["content"])
                numbers = []
                for message in data["messages"]:
                    numbers.append(message["message"])
                    for number, identity, name, args, result in message.get("inspections", []):
                        numbers.append(number)
                        self.assertEqual(identity, history[number - 1]["tool_call_id"])
                        self.assertEqual(name, "read_file")
                        self.assertEqual(args, self.rows[int(identity.split("_")[1])][2])
                        self.assertEqual(result, {"truncated": True, "line_truncated": False,
                                                  "range_complete": True, "context_elided": True})
                self.assertEqual(numbers, list(range(2, report["source_end"] + 1)))

    def test_summary_redacts_escaped_credentials_after_inspection_decoding(self):
        secret = "private\u2603local"
        cfg = replace(self.config, api_key=secret)
        history = self.history("chat_completions", paired=True)
        for i, item in enumerate(history[2]["tool_calls"]):
            item["function"]["arguments"] = json.dumps({"path": secret})
            history[i + 3]["content"] = json.dumps({**self.rows[i][-1], "path": secret})
        with closing(Tools(cfg, self.fail)) as tools:
            request, _ = Agent(cfg, None, tools, self.fail)._summary_input(history)
        body = request[1]["content"]
        self.assertNotIn(secret, body)
        self.assertNotIn("u2603", body)
        calls = json.loads(body)["messages"][1]["inspections"]
        self.assertEqual([row[3]["path"] for row in calls], ["[REDACTED]", "[REDACTED]"])

    def test_one_response_resume_requires_verified_source_and_fresh_write_and_check_approvals(self):
        for api, stream, action in product(APIS, (False, True), ("approve", "reject", "changed")):
            with self.subTest(api=api, stream=stream, action=action):
                self.path.write_bytes(self.code)
                history = self.history(api)
                captured, approvals = [], []

                def respond(payload):
                    snapshot, = [row for row in values(payload) if row.get("context_retained")
                                 and row.get("path") == self.path.name]
                    self.assertEqual(snapshot["content"], self.target[-1]["content"])
                    self.assertNotIn("read_id", snapshot)
                    self.assertTrue(any(r.get("context_folded") for r in values(payload)))
                    if api == "messages":
                        system = payload["system"][0]["text"]
                    else:
                        system = payload["input" if api == "responses" else "messages"][0]["content"]
                    fresh, = json.loads(system.rsplit("\n", 1)[-1])
                    self.assertEqual(fresh["path"], self.path.name)
                    self.assertNotEqual(fresh["read_id"], self.target[-1]["read_id"])
                    if action == "changed":
                        self.path.write_bytes(b"# user edit\n")
                    return answer(api, stream, calls=[("change", "edit_lines", {
                        "path": self.path.name, "read_id": fresh["read_id"],
                        "edits": [{"start_line": 3, "end_line": 3, "lines": ["    return count"]}]})])

                def approve(text):
                    approvals.append(text.split()[0])
                    return action != "reject"

                with backend(api, [respond], captured, stream=stream) as url:
                    cfg = replace(self.config, base_url=url, wire_api=api, stream=stream)
                    with closing(Tools(cfg, approve)) as tools:
                        saved, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run(messages=copy.deepcopy(history))
                self.assertEqual(len(captured), 1)
                self.assertLessEqual(captured[0]["bytes"], cfg.max_context_bytes)
                self.assertEqual(done, action == "approve")
                self.assertEqual(approvals, {"approve": ["WRITE", "RUN"], "reject": ["WRITE"], "changed": []}[action])
                self.assertEqual(saved[1:len(history)], history[1:])
                expected = {"approve": self.code.replace(b"typo", b"count"),
                            "changed": b"# user edit\n", "reject": self.code}
                self.assertEqual(self.path.read_bytes(), expected[action])
