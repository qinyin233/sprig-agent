"""Complete multi-file reads in a bounded request, including native HTTP protocols."""
from contextlib import closing
from dataclasses import replace
import hashlib
from itertools import permutations, product
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.exploration import _ScopedTools
from sprig_agent.json_budget import encoded_size
from sprig_agent.provider import Provider
from sprig_agent.read_budget import read_budget, read_cost_cache
from sprig_agent.tools import MAX_FILE, Tools
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import offered, tool_result
from tests.test_native_protocols import backend
from tests.test_tui import ScriptedProvider, call, response


def reads(*args):
    return [("read_file", row, None) for row in args]


class ReadBudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cfg = Config(self.root, "fixture", proxy="direct", max_steps=2, max_context_bytes=16384)
        self.reject = Mock(side_effect=AssertionError("unexpected approval"))
        self.big = self.root / "main.py"
        self.big.write_bytes(('# "甲\\乙"\r\n' * 144 + 'old = 1\r\n').encode())
        (self.root / "lib").mkdir()
        (self.root / "lib/AGENTS.md").write_bytes(b"LOCAL_RULE\n")
        self.small = self.root / "lib/util.py"
        self.small.write_bytes('def load():\r\n    return "小"\r\n'.encode())
        self.args = [{"path": "main.py", "ranges": [[1, 145]]},
                     {"path": "lib/util.py", "symbol": "load"},
                     {"path": "lib/util.py", "offset": 2, "limit": 1},
                     {"path": "lib/util.py"}]

    def test_share_only_surplus_and_measure_each_position_at_most_once(self):
        requests = reads(*self.args)
        cache = read_cost_cache(requests)
        cost = Mock(side_effect=[4500, 500, 300])
        budget = read_budget(7600, 4, 100, requests[1:], cost, cache)
        self.assertEqual(budget.equal, 2000)
        cost.assert_not_called()
        self.assertEqual(budget.expanded, 3600)
        self.assertEqual(read_budget(4100, 3, 100, requests[2:], cost, cache).expanded, 3600)
        self.assertEqual([c.args[0] for c in cost.call_args_list], self.args[1:])
        self.assertEqual(sorted(cache.values()), [300, 500, 4500])
        unknown = Mock(return_value=None)
        self.assertEqual(read_budget(7600, 4, 100, requests[1:], unknown, {}).expanded, 2000)
        unknown.assert_called_once_with(self.args[1], ahead=2)

    def test_one_remaining_byte_goes_to_the_only_read_that_needs_it(self):
        for count in range(2, 17):
            requests = reads(*([self.args[3]] * count))
            budget = read_budget(2088 * count + 1, count, 100, requests[1:],
                                 lambda args, ahead: 2188, read_cost_cache(requests))
            self.assertEqual(budget.equal, 2188)
            self.assertEqual(budget.expanded, 2189)

    def test_no_lookahead_for_other_tools_approval_byte_pages_or_oversized_batches(self):
        single = reads(self.args[0])
        for name, args, error in (("run", {}, None), ("edit_lines", {}, None), ("read_file", {}, "invalid"),
                                  ("read_file", {"cursor": "start"}, None), ("read_file", {"image": True}, None)):
            self.assertIsNone(read_cost_cache([*single, (name, args, error), *single]))
        self.assertIsNone(read_cost_cache(single))
        self.assertIsNone(read_cost_cache(single * 17))
        self.assertEqual(read_cost_cache(single * 16), {})
        with closing(Tools(self.cfg, self.reject)) as tools:
            cost = Mock(side_effect=AssertionError("unnecessary forecast"))
            with tools.limit_page("read_file", read_budget(10000, 2, 100, single, cost, {})):
                self.assertEqual(tools.read_file("lib/util.py")["content"], self.small.read_bytes().decode())

    def test_measurement_uses_wire_bytes_without_registering_versions_rules_or_symbols(self):
        with closing(Tools(self.cfg, self.reject)) as tools:
            tools.instructions.mark_served([])
            for i in range(8):
                tools.read_versions.remember((str(i),), "a" * 64)
            prior = tools.read_versions.snapshot()
            args = [*self.args, {"path": "lib/util.py", "symbol_line": 2},
                    {"path": "lib/util.py", "ranges": [[1, 20]], "clip_eof": True}]
            sizes = [tools.estimate_read_file(row, ahead=i + 1) for i, row in enumerate(args)]
            self.assertEqual(tools.read_versions.snapshot(), prior)
            self.assertEqual(tools.instructions.scopes, {()})
            self.assertEqual(tools.instructions.served, {})
            self.assertFalse(tools.index.entries)
            for row, size in zip(args, sizes):
                actual = tools.execute("read_file", row)
                self.assertIn("read_id", actual)
                self.assertEqual(size, tools._result_wire_size(actual))
        self.reject.assert_not_called()

    def test_invalid_private_or_unbounded_forecasts_fail_closed(self):
        cfg = replace(self.cfg, api_key="blocked-test-value")
        (self.root / ".sprigignore").write_bytes(b"main.py\n")
        with closing(Tools(cfg, self.reject)) as tools:
            with patch.object(tools, "_open_read", side_effect=AssertionError("unexpected open")):
                for args in (self.args[0], {"path": ".env"}, {"path": "../a"}, {"path": "a", "ranges": []},
                             {"path": "a", "symbol": "load"}, {"path": "a", "measure": False},
                             {"path": "a", "image": True}, {"path": "a", "cursor": "start"}):
                    self.assertIsNone(tools.estimate_read_file(args, ahead=2))
                self.assertIn("error", tools.execute("read_file", {"path": "a", "measure": True}))
            for content in (b"ok\nblocked-test-value\n", b"ok\n\x00", b"ok\n\xff", b"x" * (MAX_FILE + 1)):
                self.small.write_bytes(content)
                args = {"path": "lib/util.py", "ranges": [[1, 1]]}
                self.assertIsNone(tools.estimate_read_file(args, ahead=2))
            self.assertEqual(tools.read_versions.snapshot(), ())
        self.reject.assert_not_called()

    def test_past_end_estimate_requires_validated_text_and_does_not_freeze_the_file(self):
        cfg = replace(self.cfg, api_key="blocked-test-value")
        args = {"path": "lib/util.py", "offset": 2, "limit": 1}
        with closing(Tools(cfg, self.reject)) as tools:
            for data in (b"blocked-test-value\n", b"\xff", b"\x00"):
                self.small.write_bytes(data)
                self.assertIsNone(tools.estimate_read_file(args, ahead=2))
            self.small.write_bytes(b"")
            cost = tools.estimate_read_file(args, ahead=2)
            self.assertIsInstance(cost, int)
            self.assertNotIn(("lib",), tools.instructions.scopes)
            self.assertEqual(tools.read_versions.snapshot(), ())
            self.small.write_bytes(b"first\nnow visible\n")
            page = tools.execute("read_file", args)
            self.assertIn("now visible", page["content"])
            self.assertTrue(page["read_id"])
            self.assertIn(("lib",), tools.instructions.scopes)
        self.reject.assert_not_called()

    def test_policy_and_cancellation_rechecked_before_first_version(self):
        for cancel in (False, True):
            event = threading.Event()
            ignore = self.root / ".sprigignore"
            ignore.unlink(missing_ok=True)
            with closing(Tools(self.cfg, self.reject, cancel_event=event)) as tools:
                def intervene(*args, **kwargs):
                    if cancel:
                        event.set()
                    else:
                        ignore.write_bytes(b"main.py\n")
                    return 200

                budget = read_budget(5800, 2, 100, reads(self.args[1]), intervene, {})
                with tools.limit_page("read_file", budget):
                    if cancel:
                        with self.assertRaises(KeyboardInterrupt):
                            tools.execute("read_file", self.args[0])
                    else:
                        self.assertIn("excluded", tools.execute("read_file", self.args[0])["error"])
                self.assertEqual(tools.read_versions.snapshot(), ())

    def test_disabled_tool_and_child_scope_cannot_be_bypassed_by_sizing(self):
        with closing(Tools(self.cfg, self.reject)) as parent:
            with parent._command_directory(("lib",)) as (directory, _):
                with closing(_ScopedTools(self.cfg, parent, ("lib",), directory, None)) as child:
                    self.assertIsNone(child.estimate_read_file(self.args[0], ahead=2))
                    self.assertIsInstance(child.estimate_read_file(self.args[-1], ahead=2), int)
                    self.assertEqual(child.read_versions.snapshot(), ())
            parent.config = replace(self.cfg, disabled_tools=("read_file",))
            with patch.object(parent, "_open_read", side_effect=AssertionError("disabled read")):
                self.assertIsNone(parent.estimate_read_file(self.args[-1], ahead=2))
        self.reject.assert_not_called()

    def test_actual_read_reopens_after_measurement_and_steering_discards_future_work(self):
        for steer in (True, False):
            inbox = []
            calls = [call(str(i), "read_file", args)["tool_calls"][0] for i, args in enumerate(self.args)]
            provider = ScriptedProvider([{"role": "assistant", "content": None, "tool_calls": calls}, response()])
            with closing(Tools(self.cfg, self.reject)) as tools:
                def checkpoint(history):
                    if history[-1].get("tool_call_id") == "0":
                        self.assertEqual(len(tools.read_versions.snapshot()), 1)
                        self.assertNotIn(("lib",), tools.instructions.scopes)
                        if steer:
                            inbox.append("Stop inspecting other files")
                        else:
                            self.small.write_bytes(b"def load():\n    return 'NEW_VALUE'\n")

                with patch.object(tools, "estimate_read_file", wraps=tools.estimate_read_file) as measure:
                    history, done = Agent(self.cfg, provider, tools, lambda _: None, checkpoint=checkpoint,
                                          receive_input=lambda: [inbox.pop()] if inbox else []).run("Inspect")
                self.assertTrue(done)
                self.assertEqual(measure.call_count, 3)
                rows = [json.loads(m["content"]) for m in history if m["role"] == "tool"]
                self.assertTrue(rows[0]["range_complete"])
                if steer:
                    self.assertTrue(all(r["skipped"] for r in rows[1:]))
                    self.assertNotIn("LOCAL_RULE", json.dumps(provider.calls))
                    self.assertEqual(len(tools.read_versions.snapshot()), 1)
                else:
                    self.assertIn("LOCAL_RULE", json.dumps(provider.calls))
                    self.assertTrue(all("NEW_VALUE" in r["content"] for r in rows[1:]))
                    self.assertEqual({r["sha256"] for r in rows[1:]}, {hashlib.sha256(self.small.read_bytes()).hexdigest()})

    def test_optional_patch_schema_does_not_displace_the_last_read(self):
        (self.root / "small.py").write_bytes(b"ok = 1\n")
        self.big.write_bytes(('# "甲\\乙"\r\n' * 195 + 'old = 1\r\n').encode())
        args = [self.args[1], {"path": "small.py"}, {"path": "main.py", "ranges": [[1, 196]]}]
        for limit in (16384, 32768):
            cfg = replace(self.cfg, max_context_bytes=limit)
            for order in permutations(args):
                calls = [call(str(i), "read_file", row)["tool_calls"][0] for i, row in enumerate(order)]
                provider = ScriptedProvider([{"role": "assistant", "content": None, "tool_calls": calls}, response()])
                with closing(Tools(cfg, self.reject)) as tools:
                    agent = Agent(cfg, provider, tools, lambda _: None)
                    _, done = agent.run("Inspect")
                    self.assertTrue(done)
                    results = [json.loads(m["content"]) for m in provider.calls[-1] if m["role"] == "tool"]
                    self.assertEqual([r.get("path") for r in results], [row["path"] for row in order])
                    self.assertEqual(len(tools.read_versions.snapshot()), 3)
                    offered = [s["function"]["name"] for s in agent._offered_schemas]
                    self.assertEqual("patch_files" in offered, limit == 32768)

    def review_line(self, api, stream, limit, *, past_end=False, checks=()):
        requests, approvals = [], []
        calls = [("look", "read_file", {"path": "main.py", "offset": 1, "limit": 1})]
        if past_end:
            calls.append(("past", "read_file", {"path": "main.py", "offset": 50, "limit": 1}))
        replies = [answer(api, stream, calls=calls), answer(api, stream, text="Reviewed")]
        with backend(api, replies, requests, stream=stream) as url:
            cfg = replace(self.cfg, wire_api=api, stream=stream, base_url=url, max_context_bytes=limit,
                          max_steps=5, checks=checks, model_commands="checks-only")
            with closing(Tools(cfg, lambda text: approvals.append(text.split()[0]) or True)) as tools:
                history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Review the value")
        self.assertTrue(done)
        self.assertEqual(approvals, ["RUN"] if checks else [])
        self.assertEqual(len(requests), 2)
        self.assertEqual("run_check" in offered(requests[0]["body"]), bool(checks))
        self.assertTrue(all(r["bytes"] <= limit for r in requests))
        visible = list(values(requests[1]["body"]))
        if past_end:
            error = tool_result(history, "past")
            self.assertIn("beyond the end", error["error"])
            self.assertNotIn("read_id", error)
            self.assertIn(error, visible)
        row = tool_result(history, "look")
        self.assertIn(row, visible)
        return requests[1], row

    def test_exact_source_page_precedes_optional_check_schema_but_not_final_acceptance(self):
        source = 'value = "新"\r\n'
        self.big.write_bytes(source.encode())
        checks = ((sys.executable, "-I", "-B", "-c", "pass"),)

        for api, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(api=api, stream=stream):
                full, reference = self.review_line(api, stream, 16384, checks=checks)
                self.assertIn("run_check", offered(full["body"]))
                self.assertIn(source, reference["content"])
                required = [tool for tool in full["body"]["tools"]
                            if tool.get("function", tool)["name"] != "run_check"]
                boundary = encoded_size({**full["body"], "tools": required})
                for limit in (boundary, full["bytes"] - 1):
                    exact, page = self.review_line(api, stream, limit, checks=checks)
                    self.assertEqual(page.get("content"), reference["content"])
                    self.assertTrue(page["read_id"])
                    self.assertEqual(exact["bytes"], boundary)
                    self.assertEqual(exact["body"]["tools"], required)
                _, smaller = self.review_line(api, stream, boundary - 1, checks=checks)
                self.assertIn("request budget", smaller["error"])
                self.assertNotIn("read_id", smaller)
                self.assertNotIn("content", smaller)

    def test_line_and_past_end_error_share_exact_wire_budget(self):
        self.big.write_bytes(b"value = 3\r\n")
        for api, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(api=api, stream=stream):
                full, reference = self.review_line(api, stream, 16384, past_end=True)
                self.assertIn("value = 3", reference["content"])
                exact, page = self.review_line(api, stream, full["bytes"], past_end=True)
                self.assertEqual(page.get("content"), reference["content"])
                self.assertTrue(page["read_id"])
                self.assertEqual(exact["bytes"], full["bytes"])
                _, smaller = self.review_line(api, stream, full["bytes"] - 1, past_end=True)
                self.assertIn("request budget", smaller["error"])
                self.assertNotIn("read_id", smaller)

    def test_exploration_shares_space_inside_approved_directory_only(self):
        (self.root / "lib/AGENTS.md").write_bytes(b"LOCAL_RULE\n" + b"r" * 9300)
        (self.root / "lib/big.py").write_bytes(b"# abcdefghijklmnopqrs\n" * 122 + b"last = 42\n")
        captured, approvals = [], []
        api = "responses"
        ask = [("ask", "explore", {"path": "lib", "task": "inspect", "requests": 2})]
        calls = [("first", "read_file", {"path": "lib/big.py", "ranges": [[1, 123]]}),
                 ("second", "read_file", self.args[-1])]
        replies = [answer(api, True, calls=ask), answer(api, True, calls=calls),
                   answer(api, True, text="Done reading"), answer(api, True, text="Done")]
        with backend(api, replies, captured, stream=True) as url:
            cfg = replace(self.cfg, base_url=url, wire_api=api, stream=True, explore_enabled=True)
            with closing(Tools(cfg, lambda text: approvals.append(text) or True)) as tools:
                history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Check files")
                self.assertEqual(tools.read_versions.snapshot(), ())
        self.assertTrue(done)
        self.assertEqual(len(approvals), 1)
        self.assertTrue(all(c["bytes"] <= cfg.max_context_bytes for c in captured))
        child = json.dumps(captured[2]["body"])
        self.assertIn("123: last = 42", child)
        self.assertIn("def load()", child)
        self.assertNotIn("read_id", child)
        self.assertNotIn("last = 42", json.dumps(history))
        self.assertNotIn("LOCAL_RULE", json.dumps(captured[3]["body"]))

    def test_four_reads_then_approved_edit_and_check_in_two_requests(self):
        source = self.big.read_bytes()
        check = (sys.executable, "-I", "-B", "-c",
                 "from pathlib import Path; assert Path('main.py').read_bytes().endswith(b'new = 2\\r\\n')")
        for api, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(api=api, stream=stream):
                self.big.write_bytes(source)
                captured, approvals = [], []
                calls = [(str(i), "read_file", args) for i, args in enumerate(self.args)]

                def edit(body):
                    row = next(v for v in values(body) if v.get("path") == "main.py" and v.get("read_id"))
                    args = {"path": row["path"], "read_id": row["read_id"],
                            "edits": [{"start_line": 145, "end_line": 145, "lines": ["new = 2"]}]}
                    return answer(api, stream, calls=[("edit", "edit_lines", args)])

                with backend(api, [answer(api, stream, calls=calls), edit], captured, stream=stream) as url:
                    cfg = replace(self.cfg, base_url=url, wire_api=api, stream=stream, checks=(check,))
                    with closing(Tools(cfg, lambda text: approvals.append(text.split()[0]) or True)) as tools:
                        history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Change the last line")
                self.assertTrue(done)
                self.assertEqual(approvals, ["WRITE", "RUN"])
                self.assertEqual(len(captured), 2)
                self.assertLessEqual(captured[1]["bytes"], cfg.max_context_bytes)
                visible = list(values(captured[1]["body"]))
                rows = [json.loads(m["content"]) for m in history if m.get("tool_call_id") in {"0", "1", "2", "3"}]
                self.assertEqual(len(rows), 4)
                self.assertTrue(all(r in visible and r.get("read_id") for r in rows))
                self.assertTrue(rows[0]["content"].endswith("145: old = 1\r\n"))
                self.assertTrue(rows[1]["symbol_complete"])
                self.assertTrue(rows[2]["range_complete"])
                self.assertFalse(rows[3]["truncated"])
                self.assertEqual(self.big.read_bytes(), source.replace(b"old = 1", b"new = 2"))
