"""Recover the exact earlier read from several intact observations on each wire."""
from contextlib import closing
import copy
from dataclasses import replace
from itertools import combinations
import json
import unittest
from unittest.mock import Mock

from sprig_agent.agent import Agent
from sprig_agent.context import prepare_context, request_body
from sprig_agent.context_sharing import _cover
from sprig_agent.provider import Provider
from sprig_agent.revisions import recent_visible_reads
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests import test_request_efficiency as fixture
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


class SharedRangeTests(unittest.TestCase):
    setUp = fixture.RequestEfficiencyTests.setUp
    read = fixture.RequestEfficiencyTests.read

    def split_reads(self, ranges, *, numbered=True):
        del self.history[2:]
        self.read("first", offset=2, limit=27, line_numbers=numbered)
        for index, (start, end) in enumerate(ranges):
            self.read(f"later_{index}", offset=start, limit=end - start + 1, line_numbers=numbered)

    def reassemble(self, selected):
        early = json.loads(selected[3]["content"])
        self.assertNotIn("read_id", early)
        targets = {m["tool_call_id"]: json.loads(m["content"]) for m in selected[4:] if m["role"] == "tool"}
        segments = []
        for ref in early["shared_ranges"]:
            target = targets[ref["tool_call_id"]]
            start = ref["start_line"] - target["offset"]
            end = ref["end_line"] - target["offset"] + 1
            self.assertGreaterEqual(start, 0)
            lines = fixture.lines(target["content"])
            self.assertLessEqual(end, len(lines))
            segments.append((ref["start_line"], "".join(lines[start:end])))
        for extra in early.get("unique_lines", []):
            segments.append((extra["start_line"], extra["content"]))
        self.assertEqual("".join(text for _, text in sorted(segments)), json.loads(self.history[3]["content"])["content"])
        return early

    def test_reconstruct_overlapping_out_of_order_pages_in_all_bodies(self):
        for numbered in (True, False):
            self.split_reads([(18, 30), (1, 13), (11, 19)], numbered=numbered)
            original = copy.deepcopy(self.history)
            for api in fixture.PROTOCOLS:
                for stream in (True, False):
                    with self.subTest(numbered=numbered, api=api, stream=stream):
                        cfg = replace(self.config, wire_api=api, stream=stream)
                        selected, report = prepare_context(cfg, self.history, [])
                        marker = self.reassemble(selected)
                        self.assertEqual([(s["start_line"], s["end_line"]) for s in marker["shared_ranges"]],
                                         [(2, 13), (14, 19), (20, 28)])
                        self.assertNotIn("unique_lines", marker)
                        self.assertEqual(self.history, original)
                        self.assertEqual(validate_history(selected), selected)
                        self.assertEqual(selected[4:], original[4:])
                        self.assertEqual(len(list(recent_visible_reads(selected, lambda: None))), 3)
                        body = request_body(cfg, selected, [])
                        self.assertIn(marker, list(values(json.loads(body))))
                        self.assertEqual(report["after_bytes"], len(body))
                        self.assertGreater(len(request_body(cfg, original, [])) - len(body), 128)

    def test_gaps_and_mixed_newlines_round_trip(self):
        self.split_reads([(17, 20), (6, 12), (22, 26)], numbered=False)
        selected, _ = prepare_context(self.config, self.history, [])
        early = self.reassemble(selected)
        self.assertEqual([(s["start_line"], s["end_line"]) for s in early["unique_lines"]],
                         [(2, 5), (13, 16), (21, 21), (27, 28)])

    def test_prefer_one_intact_page_over_multiple_references(self):
        self.split_reads([(2, 12), (13, 28), (1, 30)])
        selected, _ = prepare_context(self.config, self.history, [])
        early = json.loads(selected[3]["content"])
        self.assertEqual(early["shared_lines"]["tool_call_id"], "later_2")
        self.assertNotIn("shared_ranges", early)

    def test_no_cross_version_or_cross_guidance_merge(self):
        self.split_reads([(1, 10), (11, 20), (21, 30)])
        for field, replacement in (("read_id", "r123456789abc-1"), ("sha256", "a" * 64),
                                   ("content", "different"), ("range_complete", False)):
            history = copy.deepcopy(self.history)
            body = json.loads(history[7]["content"])
            history[7] = fixture.receipt("later_1", {**body, field: replacement})
            selected, _ = prepare_context(self.config, history, [])
            self.assertNotIn("shared_ranges", json.dumps(selected))
        self.history.insert(4, {"role": "user", "content": "change direction"})
        self.assertEqual(prepare_context(self.config, self.history, [])[0], self.history)

    def test_only_substitute_when_enabled_and_final_budget_allows(self):
        self.split_reads([(1, 10), (11, 20), (21, 30)])
        selected, report = prepare_context(self.config, self.history, [])
        self.assertIn("shared_ranges", selected[3]["content"])
        for cfg in (replace(self.config, deduplicate_reads=False), replace(self.config, context_keep_recent_messages=8),
                    replace(self.config, max_context_bytes=report["after_bytes"] - 1)):
            self.assertEqual(prepare_context(cfg, self.history, [])[0], self.history)

    def test_interval_union_is_exact_and_never_repeats_a_line(self):
        intervals = [(a, b, (a, b)) for a in range(1, 6) for b in range(a, 6)]
        for group in combinations(intervals, 3):
            expected = sorted({n for a, b, _ in group for n in range(a, b + 1)})
            actual = []
            for start, end, (a, b) in _cover(group[::-1]):
                self.assertTrue(a <= start <= end <= b)
                actual.extend(range(start, end + 1))
            self.assertEqual(actual, expected)

    def test_too_many_targets_or_a_masked_marker_fall_back_to_a_single_page(self):
        self.split_reads([(i, i + 2) for i in range(2, 29, 3)])
        selected, _ = prepare_context(self.config, self.history, [])
        self.assertIn("shared_lines", json.loads(selected[3]["content"]))
        self.split_reads([(1, 10), (11, 20), (21, 30)])
        selected, _ = prepare_context(replace(self.config, api_key="shared_ranges"), self.history, [])
        self.assertIn("shared_lines", json.loads(selected[3]["content"]))

    def test_loopback_json_and_streaming_edits_still_need_approval(self):
        path = self.root / "main.py"
        original = path.read_bytes()
        for api in fixture.PROTOCOLS:
            for stream in (False, True):
                with self.subTest(api=api, stream=stream):
                    calls = [(f"part_{i}", "read_file", {"path": "main.py", "offset": start, "limit": count})
                             for i, (start, count) in enumerate(((1, 30), (1, 10), (11, 10), (21, 10)))]

                    def proposal(body):
                        targets = [x for x in values(body) if x.get("read_id") and x.get("end_line") == 30]
                        return answer(api, stream, calls=[("edit", "edit_lines", {
                            "path": "main.py", "read_id": targets[-1]["read_id"],
                            "edits": [{"start_line": 30, "end_line": 30, "new": "changed"}]})])

                    replies = [answer(api, stream, calls=[call]) for call in calls]
                    replies.extend([proposal, answer(api, stream, text="Declined")])
                    captured = []
                    approve = Mock(return_value=False)
                    with backend(api, replies, captured, stream=stream) as url:
                        cfg = replace(self.config, base_url=url, wire_api=api, stream=stream,
                                      stable_prefix=True, max_steps=9)
                        with closing(Tools(cfg, approve)) as tools:
                            history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run(
                                "Review and change line 30 of main.py")
                    self.assertTrue(done)
                    self.assertEqual(len(captured), 6)
                    marker, = [x for x in values(captured[4]["body"]) if x.get("shared_ranges")]
                    self.assertEqual([s["tool_call_id"] for s in marker["shared_ranges"]],
                                     ["part_1", "part_2", "part_3"])
                    self.assertNotIn("shared_ranges", json.dumps(history))
                    self.assertTrue(all(row["bytes"] <= cfg.max_context_bytes for row in captured))
                    approve.assert_called_once()
                    self.assertEqual(path.read_bytes(), original)
