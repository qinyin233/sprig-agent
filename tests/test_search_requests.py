"""Lossless, version-preserving search receipts on the provider wire."""
from contextlib import closing
import copy
from dataclasses import replace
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
from sprig_agent.json_budget import JsonBudgetExceeded
from sprig_agent.provider import Provider
from sprig_agent.revisions import recent_visible_reads
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer, values
from tests.test_named_reads import call
from tests.test_native_protocols import backend
from tests.test_request_efficiency import PROTOCOLS, receipt


def unpack(value):
    columns = value["match_columns"]
    return {**{k: v for k, v in value.items() if k != "match_columns"},
            "matches": [{"path": group["path"], **dict(zip(columns, row, strict=True))}
                        for group in value["matches"] for row in group["rows"]]}


class SearchRequestTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.config = Config(self.root, "fixture", deduplicate_reads=True)
        self.tools = Tools(self.config, self.fail)
        self.addCleanup(self.tools.close)
        self.path = "a-中文.txt"
        self.data = "".join(f'hit {i} "📄"\u2028\t\\\r\n' for i in range(55)).encode()
        for name in (self.path, "b-file.txt"):
            (self.root / name).write_bytes(self.data)
        self.history = [{"role": "system", "content": "Read carefully."},
                        {"role": "user", "content": "Find hit."}]

    def search(self, name="grep", **extra):
        args = {"pattern" if name == "grep" else "query": "hit", **extra}
        result = self.tools.execute(name, args)
        return [*self.history, call("find", name, args), receipt("find", result)], result

    def test_all_protocols_keep_paths_order_context_truncation_and_versions_with_exact_sizing(self):
        for name, context in (("grep", 0), ("search", 2)):
            messages, result = self.search(name, context=context, limit=90)
            frozen = copy.deepcopy(messages)
            self.assertTrue(result["truncated"])
            self.assertEqual(len(result["match_reads"]), 2)
            for api in PROTOCOLS:
                with self.subTest(name=name, api=api):
                    config = replace(self.config, wire_api=api)
                    plain = replace(config, deduplicate_reads=False)
                    original = request_body(plain, messages, [])
                    self.assertNotIn(b"match_columns", original)
                    body = request_body(config, messages, [])
                    self.assertLess(len(body), len(original) - 128)
                    self.assertEqual(request_size(config, messages, []), len(body))
                    self.assertEqual(request_body(config, messages, [], max_bytes=len(body)), body)
                    with self.assertRaises(JsonBudgetExceeded):
                        request_body(config, messages, [], max_bytes=len(body) - 1)
                    packed, = (r for r in values(json.loads(body)) if "match_columns" in r)
                    self.assertEqual(len(packed["matches"]), 2)
                    self.assertEqual(unpack(packed), result)
                    projected, report = prepare_context(replace(config, max_context_bytes=len(body)), messages, [])
                    self.assertEqual(projected, frozen)
                    self.assertEqual(report["after_bytes"], len(body))
                    self.assertTrue(report["within_budget"])
                    self.assertEqual(len(list(recent_visible_reads(projected, lambda: None))), 2)
                    self.assertEqual(messages, frozen)

    def test_loopback_uses_version_next_to_grouped_rows_and_requires_fresh_approval(self):
        for api in PROTOCOLS:
            for stream in (False, True):
                with self.subTest(api=api, stream=stream):
                    captured, shown = [], []
                    approve = Mock(return_value=False)

                    def edit(body):
                        data, = [item for item in values(body) if "match_columns" in item]
                        shown.append(unpack(data))
                        return answer(api, stream, calls=[("edit", "edit_lines", {
                            "path": self.path, "read_id": data["match_reads"][0]["read_id"],
                            "edits": [{"start_line": 1, "end_line": 1, "lines": ["changed"]}]})])

                    responses = [answer(api, stream, calls=[("find", "grep", {"pattern": "hit", "path": self.path})]),
                                 edit, answer(api, stream, text="Declined")]
                    with backend(api, responses, captured, stream=stream) as url:
                        config = replace(self.config, base_url=url, proxy="direct", wire_api=api, stream=stream)
                        with closing(Tools(config, approve)) as tools:
                            history, done = Agent(config, Provider(config), tools, lambda _: None).run("Modify first hit")
                    self.assertTrue(done)
                    self.assertEqual(len(captured), 3)
                    self.assertEqual(len(shown), 1)
                    receipt = next(row for row in history if row.get("tool_call_id") == "find")
                    self.assertEqual(json.loads(receipt["content"]), shown[0])
                    self.assertEqual(len(shown[0]["matches"]), 55)
                    self.assertNotIn("match_columns", json.dumps(history))
                    approve.assert_called_once()
                    self.assertEqual((self.root / self.path).read_bytes(), self.data)

    def test_context_preview_sums_only_encoded_savings_and_does_not_include_the_matches(self):
        messages, _ = self.search()
        agent = Agent(self.config, Mock(), self.tools, self.fail)
        preview = agent.context_preview(messages)
        saved = request_size(replace(self.config, deduplicate_reads=False), messages, []) - request_size(
            self.config, messages, [])
        self.assertEqual(preview["grouped_searches"], 1)
        self.assertEqual(preview["grouped_search_bytes_saved"], saved)
        self.assertEqual(preview["shared_read_bytes_saved"], 0)
        self.assertNotIn("hit 12", json.dumps(preview))
        self.assertNotIn("a-中文", json.dumps(preview, ensure_ascii=False))

    def test_grouped_recheck_measures_the_wire_when_a_new_id_has_one_more_digit(self):
        for n in range(8):
            self.tools.read_versions.remember(("earlier",), str(n))
        messages, result = self.search(path=self.path)
        previous, = result["match_reads"]
        self.assertTrue(previous["read_id"].endswith("-9"))
        self.tools.read_versions.clear()
        agent = Agent(self.config, Mock(), self.tools, self.fail)
        agent._resumed_reads = self.tools.revalidate_resume_reads(list(recent_visible_reads(messages, lambda: None)))
        current, _ = agent._resumed_reads[self.path, previous["sha256"]]
        self.assertTrue(current.endswith("-10"))
        for spare in (0, 1):
            projected, report = prepare_context(self.config, messages, agent.schemas)
            report["budget_bytes"] = report["after_bytes"] + spare
            agent._align_source_ids(projected, report, [{"path": self.path, "read_id": current}])
            self.assertEqual(report["after_bytes"], request_size(self.config, projected, agent.schemas))
            self.assertLessEqual(report["after_bytes"], report["budget_bytes"])
            reference = json.loads(provider_messages(self.config, projected)[-1]["content"])
            self.assertEqual(reference["match_reads"][0]["read_id"], current if spare else previous["read_id"])

    def test_cancel_during_grouping_and_ignore_malformed_ambiguous_masked_or_wrong_tool_results(self):
        messages, result = self.search()
        calls = 0

        def stop():
            nonlocal calls
            calls += 1
            if calls == 15:
                raise InterruptedError

        with self.assertRaises(InterruptedError):
            provider_messages(self.config, messages, check_cancelled=stop)
        def unchanged(rows, config=self.config):
            self.assertEqual(provider_messages(config, rows), rows)
        unchanged([*messages, *messages[2:]])
        unchanged([*messages, messages[-1]])
        unchanged([*messages[:3], messages[1], messages[-1]])
        unchanged(self.search(limit=1)[0])
        for name, arguments in (("read_history", {"query": "hit"}), ("grep", {"pattern": "hit", "output_mode": "count"})):
            unchanged([*messages[:2], call("find", name, arguments), messages[-1]])
        for secret in ("match_columns", "rows", "hit 12"):
            cfg = replace(self.config, api_key=secret)
            unchanged(messages, cfg)
            self.assertNotIn(secret.encode(), request_body(cfg, messages, []))
        for extra in ({"approved": False}, {"timed_out": True}, {"error": "failed"}, {"context_elided": True},
                      {"match_columns": []}, {"matches": [*result["matches"], {"path": "malformed"}]}):
            unchanged([*messages[:-1], receipt("find", {**result, **extra})])
        for field, value in (("line", True), ("path", None), ("text", "[REDACTED]"), ("other", 1), ("before", [])):
            changed = {**result, "matches": [{**hit, field: value} for hit in result["matches"]]}
            unchanged([*messages[:-1], receipt("find", changed)])
        with_duplicate = '{"matches":[],' + messages[-1]["content"][1:]
        unchanged([*messages[:-1], {**messages[-1], "content": with_duplicate}])

    def test_grouped_batch_and_compaction_never_restore_elided_edit_evidence(self):
        messages, _ = self.search()
        other = call("list", "list_files", {})
        messages[-2]["tool_calls"].extend(other["tool_calls"])
        self.assertEqual(provider_messages(self.config, messages), messages)
        messages.append(receipt("list", {"entries": []}))
        projected = provider_messages(self.config, messages)
        self.assertIn("match_columns", json.loads(projected[3]["content"]))
        self.assertEqual(projected[4], messages[4])
        messages.extend([{"role": "assistant", "content": "Done"}, {"role": "user", "content": "Next"}] * 3)
        config = replace(self.config, max_context_bytes=4096, context_keep_recent_messages=6)
        compact, report = prepare_context(config, messages, [], True, force=True)
        body = request_body(config, compact, [])
        self.assertLessEqual(len(body), 4096)
        self.assertEqual(report["after_bytes"], len(body))
        self.assertNotIn(b"match_columns", body)
        self.assertNotIn(b"match_reads", body)
        self.assertNotIn(b"hit 20", body)
