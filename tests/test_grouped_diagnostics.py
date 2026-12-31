"""Link only listed failures in complete, internally consistent JSON diagnostics."""
from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from sprig_agent import check_repro, check_sources
from sprig_agent.agent import Agent
from sprig_agent.check_failures import failure_list
from sprig_agent.config import Config
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import Tools
from tests.test_check_counts import counted, grouped, observed
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend


CHECK = (sys.executable, "-I", "-B", "check.py")
NAME = "test_app.py::test_total"
SOURCE = b"def test_total():\n    assert 1 + 2 == 3\n\ndef test_other():\n    assert app.ok\n"


def groups():
    return grouped(counted(NAME + "[private-parameter]", NAME + "[two]", backend="private-backend"),
                   counted("test_app.py::test_other", NAME, backend="second"))


class GroupedDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.file = self.root / "test_app.py"
        self.file.write_bytes(SOURCE)
        self.cfg = Config(self.root, "fixture", checks=(CHECK,), proxy="direct")
        self.tools = Tools(self.cfg, self.fail)
        self.addCleanup(self.tools.close)
        self.command = (CHECK, ".")

    def test_grouped_positions_keep_distinct_rows_and_one_workspace_read(self):
        result = observed(groups())
        self.assertIsNone(failure_list(result))
        with patch.object(self.tools, "_read_validated", wraps=self.tools._read_validated) as read:
            hints = next(iter(check_sources.suggestions(self.tools, self.command, result)))
        self.assertEqual(read.call_count, 1)
        self.assertEqual(hints["suggested_read_file"], [
            {"path": "test_app.py", "symbol": name} for name in ("test_total", "test_other")])
        self.assertEqual(hints["failure_sources"], [
            {"backend_case_pairs_1based": [[1, 1], [1, 2], [2, 2]], "suggestion_1based": 1},
            {"backend_case_pairs_1based": [[2, 1]], "suggestion_1based": 2}])
        self.assertNotIn("private-", json.dumps(hints))
        local = check_sources.display(self.tools, self.command, result)
        self.assertIn("第 2 组第 2 项", local)
        self.assertNotIn("private-", local)
        self.assertFalse(self.tools.read_versions.snapshot())

    def test_partial_lists_do_not_become_complete_or_renumber_unavailable_cases(self):
        result = observed(counted("missing", NAME, NAME + "[two]", "test_app.py::unknown", hidden=2))
        self.assertIsNone(failure_list(result))
        full = next(iter(check_sources.suggestions(self.tools, self.command, result)))
        self.assertEqual(full["failure_sources"], [
            {"positions_1based": [2, 3], "suggestion_1based": 1},
            {"positions_1based": [4], "status": "not_declared_in_file"}])
        self.assertEqual(full["suggested_read_file"], [{"path": "test_app.py", "symbol": "test_total"}])
        self.assertNotIn("hidden", repr(full))

    def test_groups_take_turns_and_do_not_bury_late_backends(self):
        names = [f"test_app.py::test_{i}" for i in range(10)]
        self.file.write_text("".join(f"def test_{i}(): pass\n" for i in range(10)), encoding="utf-8")
        result = observed(grouped(counted(*names[:7], backend="a"), counted(*names[7:], backend="b")))
        full = next(iter(check_sources.suggestions(self.tools, self.command, result)))
        self.assertEqual([r["symbol"] for r in full["suggested_read_file"]],
                         ["test_0", "test_7", "test_1", "test_8"])

    def test_invalid_partial_private_and_truncated_groups_never_open_files(self):
        complete = groups()
        bad = [{"valid": False}, {"collected": 14}, {"failed": [NAME]},
               {"backends": [counted(NAME, backend="a"), counted(NAME, backend="a")]}]
        cases = [observed({**complete, **key}) for key in bad]
        cases += [observed(complete, **{key: True}) for key in (
            "partial", "output_context_truncated", "skipped", "interrupted", "timed_out", "output_limited", "output_truncated")]
        cases += [observed(counted(NAME, hidden=1, skipped=1)),
                  observed(counted(NAME, hidden=1, valid=False)),
                  observed(grouped(counted(NAME, hidden=1, backend="a"))),
                  observed(grouped(counted("../test_app.py::test_total", backend="b")))]
        with patch.object(self.tools, "_read_validated", side_effect=AssertionError("unexpected read")):
            for result in cases:
                with self.subTest(result=result):
                    self.assertFalse(check_sources.locations(self.tools, self.command, result))
        (self.root / ".sprigignore").write_text("test_app.py\n", encoding="utf-8")
        self.assertFalse(check_sources.locations(self.tools, self.command, observed(complete)))

    def test_position_only_profile_handles_non_file_identifiers_without_disclosing_labels(self):
        from sprig_agent.check_failures import failure_profile
        result = observed(grouped(counted("case:one", backend="a"),
                                  counted("private:two:1", "private:two:2", "other", backend="private-backend")))
        profile = failure_profile(result)
        self.assertEqual(profile["families"], [{"backend_1based": 2, "positions_1based": [1, 2],
                                                 "match": "prefix"}])
        self.assertNotIn("private", repr(profile))
        self.assertNotIn("case", repr(profile["families"]))
        self.assertIsNone(failure_profile({**result, "output_truncated": True}))
        self.assertIsNone(failure_profile(observed(counted())))
        self.assertIsNone(failure_profile(observed(counted("item", "other"))))
        incomplete = failure_profile(observed(counted(NAME + "[1]", NAME + "[2]", hidden=3)))
        self.assertEqual(incomplete["unlisted"], 3)
        self.assertEqual(incomplete["families"], [{"positions_1based": [1, 2], "match": "test"}])
        self.assertNotIn("test_app", repr(incomplete))

    def test_profiles_restrict_positions_to_the_current_report_and_cap_group_count(self):
        from sprig_agent.check_failures import failure_profile
        names = [f"kind{i}:{j}" for i in range(10) for j in range(2)]
        result = observed(counted(*names, hidden=2, size=25))
        profile = failure_profile(result)
        self.assertEqual((len(profile["families"]), profile["omitted_families"]), (8, 2))
        self.assertEqual(profile["families"][-1]["positions_1based"], [15, 16])
        self.assertNotIn("kind", repr(profile))
        for flags in ({"partial": True}, {"output_context_truncated": True}, {"approved": False},
                      {"returncode": 0}, {"output": result["output"].replace("kind0:0", "[REDACTED]")}):
            with self.subTest(flags=tuple(flags)):
                self.assertIsNone(failure_profile({**result, **flags}))

    def test_grouped_sources_and_profiles_are_request_local_across_protocols(self):
        raw = json.dumps(groups())
        (self.root / "check.py").write_text(f"print({raw!r})\nraise SystemExit(1)\n", encoding="utf-8")
        for protocol, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(protocol=protocol, stream=stream):
                approvals, captured = [], []
                replies = [answer(protocol, stream, text="Observed")]
                with backend(protocol, replies, captured, stream=stream) as url:
                    cfg = replace(self.cfg, wire_api=protocol, stream=stream, base_url=url, max_steps=1,
                                  max_context_bytes=32768, check_before_task=True,
                                  check_source_paths=(self.file.name,) if stream else ())
                    with closing(Tools(cfg, lambda q: approvals.append(q.split()[0]) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        history, done = agent.run("Inspect the failures")
                self.assertFalse(done)
                self.assertEqual(approvals, ["RUN", "RUN"])
                self.assertEqual(history, validate_history(history))
                self.assertNotIn("failure_profile", repr(history))
                self.assertNotIn("backend_case_pairs", repr(history))
                self.assertNotIn("assert 1 + 2", repr(history))
                self.assertEqual(len(captured), 1)
                self.assertLessEqual(captured[0]["bytes"], cfg.max_context_bytes)
                reports = [v for v in values(captured[0]["body"]) if "failure_sources" in v]
                report, = reports
                self.assertIn("backend_case_pairs_1based", report["failure_sources"][0])
                self.assertEqual(report["failure_profile"]["families"][0]["positions_1based"], [1, 2])
                self.assertEqual("assert 1 + 2" in repr(report), stream)
                position = min(r["message"] for r in check_repro.catalog(cfg, history, 0)["failures"])
                card = check_repro.card(cfg, history, position)
                self.assertEqual(card["source"]["failure_profile"], report["failure_profile"])
                self.assertIn("positions_1based", check_repro.markdown(card))
