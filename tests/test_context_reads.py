"""Bounded historical source retention; snapshots confer no fresh authority."""
from contextlib import closing
import copy
from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import distinct_read_prefix, prepare_context, request_body
from sprig_agent.provider import Provider
from sprig_agent.revisions import recent_visible_reads
from sprig_agent.session import validate_history
from sprig_agent.tools import TOOL_SCHEMAS, Tools
from tests.test_context_checks import call, replies
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


class ReadRetentionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        # Exercise elision mechanics even for small histories; the adaptive
        # default is covered separately in test_adaptive_context.
        self.config = Config(self.root, "fixture", compact_context=True, max_context_bytes=32768, context_trigger_ratio=0)

    def append(self, history, identity, path, result=None, **arguments):
        history.append(call(identity, "read_file", {"path": path, **arguments}))
        history.append({"role": "tool", "tool_call_id": identity, "content": json.dumps(result or {
            "path": path, "content": "中文🙂 \\\"\t\n" * 80, "sha256": "a" * 64,
            "read_id": "r0123456789ab-1", "offset": 1, "end_line": 80, "total_lines": 100,
            "truncated": True, "line_truncated": False, "range_complete": True,
        }, ensure_ascii=False)})

    def history(self):
        history = [{"role": "system", "content": "system"}, {"role": "user", "content": "keep all files"}]
        self.append(history, "old", "a.py", limit=80)
        history.extend({"role": "user", "content": f"constraint {n}"} for n in range(6))
        return history

    def compact(self, history, config=None, **kwargs):
        return prepare_context(config or self.config, history, TOOL_SCHEMAS, True, **kwargs)

    def test_complete_window_retained_with_exact_two_byte_caps_and_no_history_mutation(self):
        history = self.history()
        original = copy.deepcopy(history)
        selected, report = self.compact(history)
        result = json.loads(selected[3]["content"])
        self.assertEqual(result["content"], json.loads(history[3]["content"])["content"])
        self.assertTrue(result["context_retained"] and result["range_complete"] and result["truncated"])
        self.assertNotIn("read_id", result)
        self.assertIn("may be stale", result["note"])
        self.assertEqual(selected[-6:], history[-6:])
        self.assertEqual(selected[:3], history[:3])
        self.assertEqual(history, original)
        self.assertEqual(validate_history(selected), selected)
        self.assertEqual(report["after_bytes"], len(request_body(self.config, selected, TOOL_SCHEMAS)))
        used = report["retained_read_bytes"]
        self.assertGreater(used, len(result["content"].encode("utf-8")))
        exact, info = self.compact(history, replace(self.config, context_keep_read_bytes=used))
        self.assertEqual(exact, selected)
        self.assertEqual(info["retained_read_bytes"], used)
        for cap in (0, used - 1):
            omitted, info = self.compact(history, replace(self.config, context_keep_read_bytes=cap))
            self.assertTrue(json.loads(omitted[3]["content"])["context_elided"])
            self.assertEqual(info["retained_reads"], [])
        cap = report["after_bytes"]
        self.assertEqual(self.compact(history, replace(self.config, max_context_bytes=cap))[0], selected)
        omitted, info = self.compact(history, replace(self.config, max_context_bytes=cap - 1))
        self.assertTrue(json.loads(omitted[3]["content"])["context_elided"])
        self.assertTrue(info["within_budget"])

    def test_unreliable_or_incomplete_latest_attempt_suppresses_older_windows(self):
        for recent in (False, True):
            for result in ({"error": "excluded"}, {"approved": False}, None):
                history = self.history()[:4]
                self.append(history, "new", "a.py", result, offset=81, limit=80)
                history.extend({"role": "user", "content": "constraint"} for _ in range(4 if recent else 6))
                original = copy.deepcopy(history)
                selected, info = self.compact(history)
                self.assertTrue(json.loads(selected[3]["content"])["context_elided"])
                self.assertNotIn("old", [item["tool_call_id"] for item in info["retained_reads"]])
                if recent or result:
                    self.assertEqual(selected[5], history[5])
                self.assertEqual(history, original)

    def test_disjoint_read_preserves_its_ranges_without_claiming_gap_coverage(self):
        history = self.history()[:2]
        ranges = [[1, 1], [10, 10]]
        content = "1: " + "long selected line " * 20 + "\n10: last\n"
        self.append(history, "ranges", "a.py", {"path": "a.py", "content": content,
                    "ranges": ranges, "line_numbers": True, "range_complete": True, "truncated": False,
                    "read_id": "r0123456789ab-1", "sha256": "a" * 64}, ranges=[[10, 10], [1, 1], [1, 1]])
        base = json.loads(self.history()[3]["content"])
        self.append(history, "gap", "a.py", {**base, "offset": 5, "end_line": 5}, offset=5, limit=1)
        history.extend({"role": "user", "content": "constraint"} for _ in range(6))
        selected, info = self.compact(history)
        result = json.loads(selected[3]["content"])
        self.assertTrue(result["context_retained"])
        self.assertNotIn("read_id", result)
        self.assertEqual(result["content"], content)
        self.assertEqual(result["ranges"], ranges)
        self.assertEqual({row["tool_call_id"] for row in info["retained_reads"]}, {"ranges", "gap"})

        for replacement in ({"ranges": [[1, 10]]}, {"range_complete": False}, {"ranges": [[1, 3], [2, 3]]}):
            history[3]["content"] = json.dumps({**result, **replacement, "read_id": base["read_id"]})
            selected, info = self.compact(history)
            self.assertTrue(json.loads(selected[3]["content"])["context_elided"])
            self.assertNotIn("ranges", {row["tool_call_id"] for row in info["retained_reads"]})

    def test_eof_clipped_history_retains_only_actual_ranges_with_explicit_opt_in(self):
        base = json.loads(self.history()[3]["content"])
        result = {name: base[name] for name in ("read_id", "sha256")}
        result.update(path="a.py", content="1: first\n5: last\n", ranges=[[1, 1], [5, 5]],
                      line_numbers=True, range_complete=True, eof_clipped=True, total_lines=5)
        for opt_in, claimed, expected in (
            (True, result, True),
            (False, result, False),
            (True, {**result, "total_lines": 6}, False),
            (True, {**result, "ranges": [[1, 5]]}, False),
        ):
            with self.subTest(opt_in=opt_in, claimed_total=claimed["total_lines"], claimed_ranges=claimed["ranges"]):
                history = self.history()[:2]
                self.append(history, "ranges", "a.py", claimed, ranges=[[1, 1], [5, 9]], clip_eof=opt_in)
                history.extend({"role": "user", "content": "constraint"} for _ in range(6))
                selected, report = self.compact(history)
                retained = json.loads(selected[3]["content"])
                self.assertEqual(bool(report["retained_reads"]), expected)
                if expected:
                    self.assertEqual(retained["ranges"], [[1, 1], [5, 5]])
                    self.assertTrue(retained["eof_clipped"])
                    self.assertNotIn("read_id", retained)
                else:
                    self.assertTrue(retained["context_elided"])

    def test_disjoint_and_partially_overlapping_windows_of_the_same_version_survive_a_recent_read(self):
        for old_start, old_end, new_start, new_end, restored in (
            (1, 20, 21, 40, True), (1, 20, 10, 30, True), (5, 15, 1, 20, False),
        ):
            history = self.history()[:2]
            base = json.loads(self.history()[3]["content"])
            old = {**base, "offset": old_start, "end_line": old_end}
            new = {**base, "offset": new_start, "end_line": new_end}
            self.append(history, "old", "a.py", old, offset=old_start, limit=old_end-old_start+1)
            self.append(history, "recent", "a.py", new, offset=new_start, limit=new_end-new_start+1)
            history.extend({"role": "user", "content": "constraint"} for _ in range(4))
            original = copy.deepcopy(history)
            selected, info = self.compact(history)
            shown = json.loads(selected[3]["content"])
            self.assertEqual(bool(shown.get("context_retained")), restored)
            self.assertEqual(selected[-6:], original[-6:])
            self.assertEqual(history, original)
            self.assertEqual(info["after_bytes"], len(request_body(self.config, selected, TOOL_SCHEMAS)))
            if restored:
                self.assertEqual(shown["content"], old["content"])
                self.assertNotIn("read_id", shown)

    def test_new_versions_or_full_file_coverage_cannot_resurrect_obsolete_or_redundant_windows(self):
        base = json.loads(self.history()[3]["content"])
        for new in ({**base, "sha256": "b" * 64},
                    {"path": "a.py", "content": base["content"], "sha256": "a" * 64,
                     "read_id": base["read_id"], "truncated": False}):
            history = self.history()[:4]
            self.append(history, "recent", "a.py", new, limit=80)
            history.extend({"role": "user", "content": "constraint"} for _ in range(4))
            selected, report = self.compact(history)
            self.assertTrue(json.loads(selected[3]["content"])["context_elided"])
            self.assertFalse(report["retained_reads"])
            self.assertEqual(selected[-6:], history[-6:])

    def test_complete_named_units_take_priority_without_discarding_other_files(self):
        history = self.history()[:2]
        base = json.loads(self.history()[3]["content"])
        named = {**base, "symbol": "Example", "symbol_complete": True,
                 "symbol_start_line": 1, "symbol_end_line": 80}
        self.append(history, "old", "a.py", named, symbol="Example")
        self.append(history, "other", "b.py", limit=80)
        self.append(history, "focus", "a.py", {**base, "offset": 81, "end_line": 100}, offset=81, limit=20)
        history.extend({"role": "user", "content": "constraint"} for _ in range(4))
        selected, report = self.compact(history)
        self.assertEqual([r["tool_call_id"] for r in report["retained_reads"]], ["old", "other"])
        self.assertEqual(selected[-6:], history[-6:])
        cap = report["retained_reads"][0]["bytes"]
        selected, report = self.compact(history, replace(self.config, context_keep_read_bytes=cap))
        self.assertEqual([r["tool_call_id"] for r in report["retained_reads"]], ["old"])

    def test_recent_adjacent_windows_cover_an_older_window_without_restoring_its_body(self):
        history = self.history()[:2]
        base = json.loads(self.history()[3]["content"])
        for identity, start, end in (("old", 10, 30), ("left", 1, 15), ("right", 16, 40)):
            self.append(history, identity, "a.py", {**base, "offset": start, "end_line": end},
                        offset=start, limit=end-start+1)
        history.extend({"role": "user", "content": "constraint"} for _ in range(2))
        selected, report = self.compact(history)
        self.assertTrue(json.loads(selected[3]["content"])["context_elided"])
        self.assertFalse(report["retained_reads"])
        self.assertEqual(selected[-6:], history[-6:])

    def test_disjoint_window_precedes_partially_overlapping_text_when_only_one_fits(self):
        history = self.history()[:2]
        base = json.loads(self.history()[3]["content"])
        for identity, start, end in (("far", 70, 80), ("near", 20, 40), ("header", 1, 30)):
            self.append(history, identity, "a.py", {**base, "offset": start, "end_line": end},
                        offset=start, limit=end-start+1)
        history.extend({"role": "user", "content": "constraint"} for _ in range(4))
        _, report = self.compact(history)
        self.assertEqual([r["tool_call_id"] for r in report["retained_reads"]], ["far", "near"])
        cap = report["retained_reads"][0]["bytes"]
        selected, report = self.compact(history, replace(self.config, context_keep_read_bytes=cap))
        self.assertEqual([r["tool_call_id"] for r in report["retained_reads"]], ["far"])
        self.assertEqual(selected[-6:], history[-6:])

    def test_protected_large_latest_body_is_not_decoded_to_infer_a_version(self):
        history = self.history()[:4]
        base = json.loads(history[3]["content"])
        self.append(history, "large", "a.py", {**base, "content": "x" * 100000}, limit=80)
        history.extend({"role": "user", "content": "constraint"} for _ in range(4))
        body = history[5]["content"]
        decode = json.loads
        def bounded(value, *args, **kwargs):
            self.assertNotEqual(value, body, "large protected body was decoded")
            return decode(value, *args, **kwargs)
        with patch("sprig_agent.context.json.loads", side_effect=bounded):
            selected, report = self.compact(history, replace(self.config, max_context_bytes=1048576))
        self.assertFalse(report["retained_reads"])
        self.assertEqual(selected[-6:], history[-6:])

    def test_incomplete_mismatched_unversioned_or_ambiguous_reads_are_never_restored(self):
        base = json.loads(self.history()[3]["content"])
        variants = [{"line_truncated": True}, {"range_complete": False}, {"end_line": 79},
                    {"offset": True}, {"sha256": "invalid"}, {"read_id": None},
                    {"path": "different.py"}, {"error": "blocked"}, {"output_limited": True},
                    {"cancelled": True}, {"content": ""}]
        for variant in variants:
            history = self.history()
            history[3]["content"] = json.dumps({**base, **variant})
            selected, info = self.compact(history)
            self.assertFalse(info["retained_reads"], variant)
            if "error" in variant or variant.get("cancelled") or variant.get("output_limited"):
                self.assertEqual(selected[3], history[3])
        history = self.history()
        history.insert(4, copy.deepcopy(history[2]))  # Duplicate call ID cannot select a snapshot.
        selected, info = self.compact(history)
        self.assertEqual(selected, history)
        self.assertFalse(info["retained_reads"])
        history = self.history()[:4]
        self.append(history, "duplicate", "a.py", limit=80)
        history.append(copy.deepcopy(history[4]))
        history.extend({"role": "user", "content": "constraint"} for _ in range(6))
        selected, info = self.compact(history)
        self.assertTrue(json.loads(selected[3]["content"])["context_elided"])
        self.assertFalse(info["retained_reads"])

    def test_legacy_windows_named_reads_and_plain_complete_reads_have_explicit_completeness(self):
        base = json.loads(self.history()[3]["content"])
        legacy = {key: value for key, value in base.items() if key != "range_complete"}
        anchored = {**base, "symbol_complete": True, "symbol": "Example", "symbol_line": 2,
                    "symbol_start_line": 1, "symbol_end_line": 80}
        cases = [(legacy, {"limit": 80}, True), (legacy, {"limit": 81}, False),
                 (anchored, {"symbol": "Example", "symbol_line": 2}, True),
                 (anchored, {"symbol_line": 2}, True),
                 (anchored, {"symbol": "Example", "symbol_line": 3}, False),
                 (anchored, {"symbol": "Example"}, False),
                 ({**anchored, "symbol_line": 81}, {"symbol": "Example", "symbol_line": 81}, False),
                 ({**anchored, "symbol_line": True}, {"symbol": "Example", "symbol_line": 1}, False),
                 (base, {"symbol_line": 2, "limit": 80}, False),
                 (anchored, {"symbol_line": 2, "limit": 80}, True),
                 (anchored, {"symbol_line": 2, "limit": 79}, False),
                 (anchored, {"symbol_line": 2, "limit": True}, False),
                 ({**anchored, "symbol_complete": False}, {"symbol_line": 2, "limit": 80}, False),
                 ({**base, "symbol_complete": True, "symbol": "Example",
                   "symbol_start_line": 1, "symbol_end_line": 80}, {"symbol": "Example"}, True),
                 ({**base, "symbol_complete": False}, {"symbol": "Example"}, False),
                 ({**base, "symbol_complete": True}, {"symbol": "Example"}, False),
                 ({**base, "symbol_complete": True, "offset": True}, {"symbol": "Example"}, False),
                 ({k: v for k, v in base.items() if k not in {"offset", "end_line", "total_lines"}}, {}, False),
                 ({"path": "a.py", "content": base["content"], "sha256": "a" * 64,
                   "read_id": base["read_id"], "truncated": False}, {}, True),
                 (base, {"cursor": "start"}, False)]
        for result, arguments, expected in cases:
            history = self.history()[:2]
            self.append(history, "old", "a.py", result, **arguments)
            history.extend({"role": "user", "content": "constraint"} for _ in range(6))
            self.assertEqual(bool(self.compact(history)[1]["retained_reads"]), expected)

    def test_newest_files_win_retention_budget_and_large_body_is_not_reserialized(self):
        history = self.history()[:2]
        for n in range(35):
            self.append(history, str(n), f"{n}.py", limit=80)
        history.extend({"role": "user", "content": "constraint"} for _ in range(6))
        selected, info = self.compact(history, replace(self.config, max_context_bytes=131072))
        ids = [item["tool_call_id"] for item in info["retained_reads"]]
        self.assertEqual(ids[0], "34")
        self.assertLess(info["retained_read_bytes"], self.config.context_keep_read_bytes + 1)
        self.assertLessEqual(len(ids), 32)
        history = self.history()
        value = json.loads(history[3]["content"])
        value["content"] = "large-source" * 100000
        history[3]["content"] = json.dumps(value)
        serialize = json.dumps
        def bounded(value, *args, **kwargs):
            if isinstance(value, dict) and value.get("context_retained"):
                self.fail("oversized read was serialized instead of being rejected by its lower bound")
            return serialize(value, *args, **kwargs)
        with patch("sprig_agent.context.json.dumps", side_effect=bounded):
            self.assertFalse(self.compact(history)[1]["retained_reads"])
        value["content"] = "value\n" * 80
        value["extra_metadata"] = "m" * 300000
        history[3]["content"] = json.dumps(value)
        with patch("sprig_agent.context.json.dumps", side_effect=bounded):
            self.assertFalse(self.compact(history, replace(self.config, max_context_bytes=2097152))[1]["retained_reads"])

    def test_redaction_cancellation_threshold_and_disabled_mode_remain_independent(self):
        history = self.history()
        original = copy.deepcopy(history)
        config = replace(self.config, api_key="中文🙂")
        selected, report = self.compact(history, config)
        body = request_body(config, selected, TOOL_SCHEMAS)
        self.assertNotIn("中文🙂".encode(), body)
        self.assertEqual(report["after_bytes"], len(body))
        disabled, info = prepare_context(self.config, history, TOOL_SCHEMAS, False)
        self.assertEqual(disabled, history)
        self.assertFalse(info["retained_reads"])
        high = replace(self.config, context_trigger_ratio=1)
        self.assertEqual(self.compact(history, high)[0], history)
        self.assertTrue(self.compact(history, high, force=True)[1]["retained_reads"])
        def cancelled():
            raise RuntimeError("cancelled")
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            self.compact(history, check_cancelled=cancelled)
        self.assertEqual(history, original)
        for invalid in (True, -1, 262145, 1.5, "8192"):
            with self.assertRaises(ValueError):
                replace(self.config, context_keep_read_bytes=invalid)

    def test_pending_read_takes_priority_over_optional_snapshots_on_all_protocols(self):
        # The first read leaves the six-message tail when the fourth result arrives.
        # Either large file fits alone. Together they exceed the request budget.
        old = "previous_value = 1234567890\n" * 140
        target = 'current_value = "源代码"\n' * 70
        paths = ("old.py", "a.py", "b.py", "target.py")
        for path, source in zip(paths, (old, "a = 1\n", "b = 2\n", target)):
            (self.root / path).write_bytes(source.encode())
        for api in ("chat_completions", "messages", "responses"):
            with self.subTest(api=api):
                captured = []
                responses = [answer(api, False, calls=[(f"r{i}", "read_file",
                             {"path": path, "limit": 150, "line_numbers": False})]) for i, path in enumerate(paths)]
                responses.append(answer(api, False, text="Reviewed"))
                with backend(api, responses * 2, captured) as url:
                    for keep in (0, 8192):
                        captured.clear()
                        cfg = replace(self.config, wire_api=api, base_url=url, proxy="direct", stream=False,
                                      max_steps=5, context_trigger_ratio=0.8, max_context_bytes=16384,
                                      context_keep_read_bytes=keep)
                        with closing(Tools(cfg, self.fail)) as tools:
                            history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Review source")
                        self.assertTrue(done)
                        self.assertEqual(len(captured), cfg.max_steps)
                        self.assertTrue(all(row["bytes"] <= cfg.max_context_bytes for row in captured))
                        saved = [json.loads(row["content"]) for row in history if row["role"] == "tool"]
                        self.assertEqual(saved[0]["content"], old)
                        self.assertIn("read_id", saved[0])
                        self.assertEqual(saved[-1].get("end_line"), 70, f"keep_read_bytes={keep}")
                        self.assertEqual(saved[-1]["content"], target)
                        self.assertIn("read_id", saved[-1])
                        final = list(values(captured[-1]["body"]))
                        for result in saved[1:]:
                            self.assertIn(result, final)
                        self.assertFalse(any(row.get("content") == old for row in final))
                        self.assertEqual(history, validate_history(history))

    def test_compaction_threshold_uses_the_page_not_its_error_placeholder(self):
        # The placeholder fits under the trigger. The requested pair of reads
        # only fits with the oldest body omitted. A small page fits with both.
        names = ("old.py", "a.py", "b.py", "target.py")
        for path, source in zip(names[:3], ("previous_value = 1234567890\n" * 110, "a = 1\n", "b = 2\n")):
            (self.root / path).write_bytes(source.encode())
        (self.root / "sibling.py").write_bytes(b"second = True\n" * 8)
        for api in ("chat_completions", "messages", "responses"):
            for mode in ("pair", "small", "disabled"):
                with self.subTest(api=api, mode=mode):
                    (self.root / "target.py").write_bytes(('current_value = "源代码"\n' *
                                                          (10 if mode == "small" else 94)).encode())
                    cfg = replace(self.config, wire_api=api, stream=True, max_steps=5, max_context_bytes=16384,
                                  context_trigger_ratio=0.8 if mode == "small" else 1,
                                  compact_context=mode != "disabled")
                    calls = [call(str(i), "read_file", {"path": path, "limit": count})
                             for i, (path, count) in enumerate(zip(names, (150, 3, 3, 150)))]
                    if mode == "pair":
                        sibling = call("more", "read_file", {"path": "sibling.py", "limit": 10})
                        calls[-1]["tool_calls"].extend(sibling["tool_calls"])
                    provider = Mock()
                    provider.complete.side_effect = [*calls, {"role": "assistant", "content": "Reviewed"}]
                    with closing(Tools(cfg, self.fail)) as tools:
                        history, done = Agent(cfg, provider, tools, lambda _: None).run("Review source")
                    self.assertTrue(done)
                    final, schemas = provider.complete.call_args.args[:2]
                    self.assertLessEqual(len(request_body(cfg, final, schemas)), cfg.max_context_bytes)
                    sent = [json.loads(row["content"]) for row in final if row["role"] == "tool"]
                    saved = [json.loads(row["content"]) for row in history if row["role"] == "tool"]
                    self.assertEqual(sent[1:], saved[1:])
                    if mode == "pair":
                        self.assertTrue(sent[0]["context_elided"])
                        self.assertEqual([row["end_line"] for row in sent[3:]], [94, 8])
                    elif mode == "small":
                        self.assertTrue(sent[0]["context_retained"])
                        self.assertEqual(sent[0]["content"], saved[0]["content"])
                        self.assertNotIn("read_id", sent[0])
                        self.assertEqual(sent[3]["end_line"], 10)
                    else:
                        self.assertEqual(sent[0], saved[0])
                        self.assertLess(sent[3]["end_line"], 94)

    def test_clipped_repeated_suffix_makes_space_for_older_evidence_and_a_multi_file_edit(self):
        calls = [("one.py", 1, 10), ("two.py", 1, 10), ("two.py", 20, 32), ("three.py", 1, 18),
                 ("target.py", 11, 40), ("four.py", 1, 15), ("target.py", 1, 50)]
        for name in {row[0] for row in calls}:
            width = 30 if name == "target.py" else 36
            (self.root / name).write_bytes(b"".join(
                f"{i:03} ".encode() + b"x" * width + b"\r\n" for i in range(1, 71)))
        for api in ("chat_completions", "messages", "responses"):
            for budget, steer in ((16384, False), (32768, False), (16384, True)):
                with self.subTest(api=api, budget=budget, steer=steer):
                    cfg = Config(self.root, "offline", max_steps=8, max_tokens=4096, max_context_bytes=budget,
                                 compact_context=True, preserve_reasoning=True, wire_api=api, stream=False)
                    replies = [call(f"s{i}", "read_file", {"path": path, "offset": offset, "limit": count})
                               for i, (path, offset, count) in enumerate(calls)]
                    client = Mock()
                    client.complete.side_effect = [*replies, {"role": "assistant", "content": "Reviewed"}]
                    saved, pending = [], []

                    def checkpoint(history):
                        if history[-1].get("tool_call_id") == "s6" and not saved:
                            saved.append(copy.deepcopy(history[-1]))
                            if steer:
                                pending.extend(["Continue review.", "Explain 11-50."])

                    def receive():
                        tasks = pending.copy()
                        pending.clear()
                        return tasks

                    with closing(Tools(cfg, self.fail)) as tools:
                        agent = Agent(cfg, client, tools, lambda _: None, checkpoint=checkpoint, receive_input=receive)
                        history, done = agent.run("Read the requested source windows")
                    self.assertTrue(done)
                    final, schemas = client.complete.call_args.args[:2]
                    self.assertLessEqual(len(request_body(cfg, final, schemas)), budget)
                    sent = [json.loads(m["content"]) for m in final if m["role"] == "tool"]
                    recent, page = sent[-3], sent[-1]
                    original = json.loads(saved[0]["content"])
                    self.assertIn(saved[0], history)
                    self.assertNotIn("previous_read_range", original)
                    self.assertGreater(original["end_line"], 10)
                    if steer:
                        self.assertIn("Explain 11-50.", json.dumps(final))
                        self.assertTrue(recent.get("context_elided"))
                        self.assertEqual(original, page)
                        continue
                    self.assertEqual(final[-6:-1], history[-7:-2])
                    self.assertIn("patch_files", {s["function"]["name"] for s in schemas})
                    self.assertEqual(page["read_id"], recent["read_id"])
                    if budget == 32768:
                        self.assertTrue(page["range_complete"])
                        self.assertEqual(page["end_line"], 50)
                        self.assertNotIn("previous_read_range", page)
                        continue
                    self.assertTrue(any(row.get("context_retained") for row in sent))
                    self.assertEqual(page["previous_read_range"], [11, 50])
                    self.assertEqual((page["end_line"], page["next_offset"]), (10, 11))
                    self.assertFalse(page["range_complete"])
                    self.assertTrue(page["truncated"])
                    self.assertEqual(len((page["content"] + recent["content"]).split("\r\n")), 51)
                    self.assertEqual(history, validate_history(history))

    def test_shorter_page_needs_an_exact_protected_suffix_of_the_current_read(self):
        original = {"path": "target.py", "sha256": "a" * 64, "read_id": "r0123456789ab-1",
                    "offset": 3, "end_line": 5, "total_lines": 6, "content": "c\rd\u2028d\ne\r\n",
                    "truncated": True, "line_truncated": False, "range_complete": True}
        page = {**original, "offset": 1, "end_line": 4, "content": "a\r\nb\nc\rd\u2028d\n",
                "range_complete": False, "next_offset": 5}

        def prefix(changes, *, limit=5, more=()):
            recent = [call("r", "read_file", {"path": original["path"], "offset": 3, "limit": 3}),
                      {"role": "tool", "tool_call_id": "r", "content": json.dumps({**original, **changes})}]
            return distinct_read_prefix([*recent, *more], page, limit, lambda: None)

        self.assertEqual(prefix({})["content"], "a\r\nb\n")
        self.assertIsNone(prefix({}, limit=6))
        self.assertIsNone(prefix({}, more=[{"role": "user", "content": "New request"}]))
        for changes in ({"sha256": "e" * 64}, {"read_id": "r0123456789ab-2"}, {"line_numbers": True},
                        {"range_complete": False}, {"content": "c\rd\u2028x\ne\r\n"}, {"line_truncated": True}):
            self.assertIsNone(prefix(changes))

    def test_http_snapshot_cannot_replay_old_read_id_and_fresh_read_edit_and_final_check_work(self):
        (self.root / "source.py").write_text("old\n" * 80)
        approve = Mock(return_value=True)
        history = self.history()[:2]
        args = {"path": "source.py", "offset": 1, "limit": 80, "line_numbers": True}
        with closing(Tools(self.config, approve)) as tools:
            observed = tools.execute("read_file", args)
            header = tools.execute("read_file", {**args, "limit": 10})
        self.append(history, "past", "source.py", observed, **{k: v for k, v in args.items() if k != "path"})
        self.append(history, "header", "source.py", header, offset=1, limit=10, line_numbers=True)
        history.extend({"role": "user", "content": "keep every line but change first to new"} for _ in range(4))
        original = copy.deepcopy(history)
        edit = {"path": "source.py", "read_id": observed["read_id"],
                "edits": [{"start_line": 1, "end_line": 1, "new": "new\n"}]}
        def stale(payload):
            snapshot = json.loads(next(m["content"] for m in payload["messages"] if m.get("tool_call_id") == "past"))
            self.assertEqual(snapshot["content"], observed["content"])
            self.assertTrue(snapshot["context_retained"])
            self.assertNotIn("read_id", snapshot)
            return call("stale", "edit_lines", edit)
        def reread(payload):
            self.assertIn("error", json.loads(payload["messages"][-1]["content"]))
            approve.assert_not_called()
            return call("fresh", "read_file", args)
        def fresh(payload):
            result = json.loads(payload["messages"][-1]["content"])
            self.assertNotEqual(result["read_id"], observed["read_id"])
            return call("edit", "edit_lines", {**edit, "read_id": result["read_id"]})
        captured = []
        with replies([stale, reread, fresh, {"role": "assistant", "content": "done"}], captured) as url:
            config = replace(self.config, base_url=url, proxy="direct", max_steps=4,
                checks=((sys.executable, "-I", "-B", "-c", "from pathlib import Path; assert Path('source.py').read_text().startswith('new\\n')"),))
            with closing(Tools(config, approve)) as tools:
                saved, complete = Agent(config, Provider(config), tools, lambda _: None).run(messages=copy.deepcopy(history))
        self.assertTrue(complete)
        self.assertEqual(len(captured), 4)
        self.assertEqual(approve.call_count, 2)  # fresh edit and independent final command
        self.assertEqual(saved[3], original[3])
        self.assertEqual(history, original)
        self.assertTrue((self.root / "source.py").read_text().startswith("new\n"))

    def test_resume_edits_retained_single_file_search_without_another_model_read(self):
        source = self.root / "source.txt"
        source.write_bytes(b"target " + b"left " * 100 + b"\r\nother\r\ntarget " + b"right " * 100 + b"\r\n")
        arguments = {"path": source.name, "pattern": "target", "output_mode": "read", "limit": 1}
        approve = Mock(return_value=True)
        with closing(Tools(self.config, approve)) as tools:
            result = tools.execute("grep", arguments)
            self.assertIn("next_cursor", result)
        history = self.history()[:2]
        history.extend([call("find", "grep", arguments),
                        {"role": "tool", "tool_call_id": "find", "content": json.dumps(result)}])
        history.extend({"role": "assistant", "content": "Inspection complete."} for _ in range(7))
        captured = []

        def edit(payload):
            snapshot = json.loads(next(row["content"] for row in payload["messages"] if row.get("tool_call_id") == "find"))
            self.assertEqual(snapshot["ranges"], [[1, 1]])
            self.assertEqual(snapshot["content"], result["content"])
            self.assertTrue(snapshot["context_retained"])
            self.assertNotIn("read_id", snapshot)
            self.assertNotIn("next_cursor", snapshot)
            rows = json.loads(payload["messages"][0]["content"].rsplit("\n", 1)[-1])
            self.assertEqual(len(rows), 1)
            self.assertNotEqual(rows[0]["read_id"], result["read_id"])
            approve.assert_not_called()
            return call("edit", "edit_lines", {"path": source.name, "read_id": rows[0]["read_id"],
                        "edits": [{"start_line": 1, "end_line": 1, "lines": ["fixed"]}]})

        with replies([edit, {"role": "assistant", "content": "done"}], captured) as url:
            config = replace(self.config, base_url=url, proxy="direct", max_steps=2)
            with closing(Tools(config, approve)) as tools:
                saved, complete = Agent(config, Provider(config), tools, lambda _: None).run(messages=history)
        self.assertTrue(complete)
        self.assertEqual(len(captured), 2)
        approve.assert_called_once()
        self.assertTrue(source.read_bytes().startswith(b"fixed\r\nother\r\n"))
        self.assertEqual(json.loads(saved[3]["content"]), result)

    def test_resume_uses_only_retained_snapshots_with_matching_current_source(self):
        path = self.root / "source.txt"
        path.write_text("old\n" * 500, encoding="utf-8")
        arguments = {"path": path.name, "ranges": [[1, 80], [100, 120]]}
        with closing(Tools(self.config, Mock())) as tools:
            observed = tools.execute("read_file", arguments)
        history = self.history()[:2]
        self.append(history, "ranges", path.name, observed, ranges=arguments["ranges"])
        history.extend({"role": "assistant", "content": "Inspected."} for _ in range(7))
        compacted, report = self.compact(history)
        self.assertTrue(report["retained_reads"])
        for case, supplied, expected in (("retained", history, True), ("marker only", compacted, False),
                                         ("changed", history, False), ("hidden", history, False)):
            with self.subTest(case=case):
                if case == "changed":
                    path.write_text("new\n" * 500, encoding="utf-8")
                if case == "hidden":
                    path.write_text("old\n" * 500, encoding="utf-8")
                    (self.root / ".sprigignore").write_text("source.txt\n", encoding="utf-8")
                provider, approve = Mock(), Mock()
                provider.complete.return_value = {"role": "assistant", "content": "Done"}
                with closing(Tools(self.config, approve)) as tools:
                    Agent(self.config, provider, tools, lambda _: None).run(messages=copy.deepcopy(supplied))
                system = provider.complete.call_args.args[0][0]["content"]
                self.assertEqual("Revalidated source" in system, expected)
                approve.assert_not_called()

    def test_cross_file_windows_keep_only_complete_useful_rows_with_exact_budget(self):
        for name in ("a.txt", "b.txt", "c.txt"):
            (self.root / name).write_bytes(b"target " + b"word " * 100 + b"\r\nother\r\ntarget\r\n")
        arguments = {"path": ".", "pattern": "target", "output_mode": "windows"}
        with closing(Tools(self.config, Mock())) as tools:
            result = tools.execute("grep", arguments)
        self.assertEqual(len(result["files"]), 3)
        history = self.history()[:2]
        history.extend([call("find", "grep", arguments),
                        {"role": "tool", "tool_call_id": "find", "content": json.dumps(result)}])
        history.extend({"role": "assistant", "content": "Inspected."} for _ in range(7))
        original = copy.deepcopy(history)
        compacted, report = self.compact(history)
        snapshot = json.loads(compacted[3]["content"])
        self.assertEqual(len(snapshot["files"]), 3)
        self.assertFalse(snapshot["truncated"])
        for observed, kept in zip(result["files"], snapshot["files"]):
            self.assertEqual(kept["content"], observed["content"])
            self.assertEqual(kept["ranges"], observed["ranges"])
            self.assertTrue(kept["context_retained"])
            self.assertNotIn("read_id", kept)
            self.assertNotIn("next_cursor", kept)
        self.assertEqual(report["after_bytes"], len(request_body(self.config, compacted, TOOL_SCHEMAS)))
        self.assertEqual(report["retained_read_bytes"], report["retained_reads"][0]["bytes"])
        self.assertEqual(report["retained_reads"][0]["windows"], 3)
        tighter = replace(self.config, context_keep_read_bytes=report["retained_read_bytes"] - 1)
        partial, report = self.compact(history, tighter)
        partial = json.loads(partial[3]["content"])
        self.assertEqual(len(partial["files"]), 2)
        self.assertTrue(partial["truncated"])
        self.assertLessEqual(report["retained_read_bytes"], tighter.context_keep_read_bytes)
        self.assertEqual(history, original)

        # A newer result for a.txt supersedes that row only. No historical
        # version or body from the old a.txt is needed for the current request.
        (self.root / "a.txt").write_bytes(b"target changed\r\n")
        with closing(Tools(self.config, Mock())) as tools:
            newer = tools.execute("grep", arguments)
        history.insert(4, call("later", "grep", arguments))
        history.insert(5, {"role": "tool", "tool_call_id": "later", "content": json.dumps(newer)})
        compacted, report = self.compact(history)
        old_rows = json.loads(compacted[3]["content"]).get("files", [])
        self.assertFalse(any(row["path"] == "a.txt" for row in old_rows))

    def test_continue_after_compaction_uses_cross_file_windows_with_fresh_approval(self):
        for name in ("a.txt", "b.txt"):
            (self.root / name).write_bytes(b"target " + b"word " * 100 + b"\r\n")
        arguments = {"pattern": "target", "output_mode": "windows"}
        with closing(Tools(self.config, Mock())) as tools:
            result = tools.execute("grep", arguments)
        history = self.history()[:2]
        history.extend([call("find", "grep", arguments),
                        {"role": "tool", "tool_call_id": "find", "content": json.dumps(result)}])
        history.extend({"role": "assistant", "content": "Inspected."} for _ in range(7))
        (self.root / "b.txt").write_bytes(b"changed\r\n")
        approve, captured = Mock(return_value=True), []

        def edit(payload):
            snapshot = json.loads(next(row["content"] for row in payload["messages"] if row.get("tool_call_id") == "find"))
            self.assertEqual({row["path"] for row in snapshot["files"]}, {"a.txt", "b.txt"})
            rows = json.loads(payload["messages"][0]["content"].rsplit("\n", 1)[-1])
            self.assertEqual([row["path"] for row in rows], ["a.txt"])
            approve.assert_not_called()
            return call("edit", "edit_lines", {**rows[0],
                        "edits": [{"start_line": 1, "end_line": 1, "lines": ["fixed"]}]})

        with replies([edit, {"role": "assistant", "content": "done"}], captured) as url:
            config = replace(self.config, base_url=url, proxy="direct", max_steps=2)
            with closing(Tools(config, approve)) as tools:
                saved, complete = Agent(config, Provider(config), tools, lambda _: None).run(messages=history)
        self.assertTrue(complete)
        self.assertEqual(len(captured), 2)
        approve.assert_called_once()
        self.assertEqual((self.root / "a.txt").read_bytes(), b"fixed\r\n")
        self.assertEqual((self.root / "b.txt").read_bytes(), b"changed\r\n")
        self.assertEqual(json.loads(saved[3]["content"]), result)

    def test_grep_symbols_retain_the_displayed_range_and_revalidate_only_unchanged_content(self):
        source = self.root / "service.py"
        source.write_bytes(b"def load():\n    return target()\n\ndef other(): return target()\n")
        args = {"pattern": "target", "output_mode": "symbols"}
        with closing(Tools(self.config, self.fail)) as tools:
            result = tools.execute("grep", args)
        original, = result["files"]
        self.assertIn("next_cursor", original)
        history = self.history()[:2] + [call("find", "grep", args),
                  {"role": "tool", "tool_call_id": "find", "content": json.dumps(result)}]
        history.extend({"role": "assistant", "content": "Inspected."} for _ in range(7))
        visible = (source.name, original["sha256"], original["read_id"])
        self.assertEqual(list(recent_visible_reads(history, lambda: None)), [visible])
        compacted, _ = self.compact(history)
        snapshot, = json.loads(compacted[3]["content"])["files"]
        self.assertEqual(snapshot["hits"], original["hits"])
        self.assertEqual(snapshot["content"], "1: def load():\n2:     return target()\n")
        self.assertNotIn("read_id", snapshot)
        self.assertNotIn("next_cursor", snapshot)
        retained = list(recent_visible_reads(compacted, lambda: None, retained={"find"}))
        self.assertEqual(retained, [(source.name, original["sha256"], None)])
        with closing(Tools(self.config, self.fail)) as tools:
            refreshed = tools.revalidate_resume_reads(retained)
            self.assertNotEqual(refreshed[visible[:2]], original["read_id"])
            source.write_bytes(source.read_bytes() + b"# changed outside the returned window\n")
            self.assertFalse(tools.revalidate_resume_reads(retained))
        for wrong in ({"output_mode": "windows"}, {"path": "other"}):
            history[2] = call("find", "grep", {**args, **wrong})
            self.assertEqual(list(recent_visible_reads(history, lambda: None)), [])

    def test_map_source_windows_are_scoped_observations_and_compact_without_old_handles(self):
        source = self.root / "source.py"
        source.write_text("def target():\n return 1\n", encoding="utf-8")
        (self.root / "caller.py").write_text("target()\n", encoding="utf-8")
        arguments = {"query": "target", "include_calls": True, "include_source": True}
        with closing(Tools(self.config, Mock())) as tools:
            result = tools.execute("project_map", arguments)
        records = result["files"]
        self.assertEqual([row["path"] for row in records], [source.name, "caller.py"])
        history = self.history()[:2] + [call("map", "project_map", arguments),
                  {"role": "tool", "tool_call_id": "map", "content": json.dumps(result)}]
        history.extend({"role": "assistant", "content": "Inspected."} for _ in range(7))
        observed = list(recent_visible_reads(history, lambda: None))
        self.assertEqual(observed, [(row["path"], row["sha256"], row["read_id"]) for row in records])

        compacted, report = self.compact(history)
        snapshot = json.loads(compacted[3]["content"])["files"]
        self.assertEqual([row["content"] for row in snapshot], [row["content"] for row in records])
        self.assertFalse(any("read_id" in row for row in snapshot))
        self.assertEqual(report["retained_reads"][0]["tool_call_id"], "map")
        retained = list(recent_visible_reads(compacted, lambda: None, retained={"map"}))
        self.assertEqual(retained, [(row["path"], row["sha256"], None) for row in records])
        with closing(Tools(self.config, self.fail)) as tools:
            refreshed = tools.revalidate_resume_reads(retained)
            self.assertEqual({path for path, _ in refreshed}, {"source.py", "caller.py"})
            for row in records:
                self.assertNotEqual(refreshed[row["path"], row["sha256"]][0], row["read_id"])
        (self.root / "caller.py").write_bytes(b"target(changed=True)")
        with closing(Tools(self.config, self.fail)) as tools:
            self.assertEqual(list(tools.revalidate_resume_reads(retained)), [(source.name, records[0]["sha256"])])

        for wrong in ({**arguments, "include_source": False}, {**arguments, "path": "other"}):
            history[2] = call("map", "project_map", wrong)
            self.assertEqual(list(recent_visible_reads(history, lambda: None)), [])


if __name__ == "__main__":
    unittest.main()
