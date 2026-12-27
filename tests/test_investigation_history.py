"""Source receipts are local observations, never claims made by the model."""
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sprig_agent import cli
from sprig_agent.agent import Agent
from sprig_agent.provider import Provider
from sprig_agent.session import SessionStore
from sprig_agent.tools import Tools
from tests.test_glob_protocols import answer
from tests.test_investigation_controls import sandbox
from tests.test_native_protocols import backend
from tests.test_parallel_exploration import proposals, reports


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.cfg = sandbox(self)
        self.source = self.cfg.workdir / "unit-0" / "sample.py"
        self.source.write_bytes(b"one = 1\r\ntwo = 2\rthree = 3\n")
        (self.cfg.workdir / "unit-1" / "outside.py").write_bytes(b"never = 3")
        (self.source.parent / "long.py").write_bytes(b"a" * 5000)
        self.digest = hashlib.sha256(self.source.read_bytes()).hexdigest()

    def inspect(self, api="chat_completions", **options):
        calls = [("read", "read_file", {"path": "unit-0/sample.py", **options}),
                 ("missing", "read_file", {"path": "unit-0/missing.py"}),
                 ("outside", "read_file", {"path": "unit-1/outside.py"}),
                 ("partial", "read_file", {"path": "unit-0/long.py"})]
        captured = []
        replies = [answer(api, False, calls=proposals(1)), answer(api, False, calls=calls),
                   answer(api, False, text="Claim: invented.py:44 is interesting."),
                   answer(api, False, text="Done")]
        with backend(api, replies, captured) as url:
            cfg = replace(self.cfg, base_url=url, wire_api=api)
            with closing(Tools(cfg, lambda _: True)) as tools:
                history, done = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Inspect")
                self.assertEqual(tools.read_versions.snapshot(), ())
        self.assertTrue(done)
        self.assertEqual(len(captured), 4)
        self.assertNotIn("one = 1", json.dumps(history))
        return history, captured

    def test_actual_ranges_are_distinct_from_fabricated_citations_and_cannot_supply_an_edit_handle(self):
        for api, options, expected in (("chat_completions", {}, [[1, 3]]),
                                       ("messages", {"offset": -2}, [[2, 3]]),
                                       ("responses", {"ranges": [[1, 1], [3, 3]]}, [[1, 1], [3, 3]])):
            with self.subTest(api=api):
                history, captured = self.inspect(api, **options)
                result, = reports(history)
                self.assertIn("invented.py", result["findings"])
                self.assertEqual(result["source_reads"], [
                    {"path": "unit-0/sample.py", "lines": expected, "fingerprint": self.digest[:24]}])
                self.assertNotIn(self.digest, json.dumps(captured))
                self.assertNotIn("read_id", json.dumps(result))
                self.assertNotIn("two = 2", json.dumps(captured[-1]["body"]))

    def test_small_reports_prioritize_findings_and_list_pages_do_not_drop_the_last_id(self):
        from sprig_agent.exploration import _findings
        from sprig_agent.investigation_history import lookup

        history, _ = self.inspect()
        example, = reports(history)
        key = example["investigation_id"]
        small = replace(self.cfg, max_output=256)
        with closing(Tools(small, self.fail)) as tools:
            result = _findings(tools, example["findings"], 2, key, None, example["source_reads"])
            self.assertEqual(result["findings"], example["findings"])
            self.assertFalse(result["truncated"])
            self.assertNotIn("source_reads", result)
            rows = []
            keys = [f"{i:032x}" for i in range(14)]
            for identity in keys:
                next_report = deepcopy(history)
                for row in next_report:
                    if row["role"] == "tool":
                        row["content"] = row["content"].replace(key, identity)
                rows.extend(next_report)
            page, seen = 0, []
            while page is not None:
                listing = lookup(rows, tools, ["list", str(page)])
                self.assertLessEqual(len(json.dumps(listing, ensure_ascii=False).encode()), 256)
                self.assertTrue(listing["reports"])
                seen.extend(entry["id"] for entry in listing["reports"])
                page = listing["next_offset"]
            self.assertEqual(seen, keys[::-1])

    def test_grep_windows_record_only_returned_lines_without_forwarding_the_full_hash(self):
        api, captured = "messages", []
        query = {"pattern": "two = 2", "literal": True, "output_mode": "windows", "context": 0}
        replies = [answer(api, False, calls=proposals(1)),
                   answer(api, False, calls=[("window", "grep", query)]),
                   answer(api, False, text="Found it"), answer(api, False, text="Done")]
        with backend(api, replies, captured) as url:
            cfg = replace(self.cfg, wire_api=api, base_url=url)
            with closing(Tools(cfg, lambda _: True)) as tools:
                history, _ = Agent(cfg, Provider(cfg), tools, lambda _: None).run("Inspect")
        self.assertNotIn(self.digest, json.dumps(captured))
        self.assertEqual(reports(history)[0]["source_reads"], [
            {"path": "unit-0/sample.py", "lines": [[2, 2]], "fingerprint": self.digest[:24]}])

    def test_local_recheck_detects_changes_privacy_and_missing_files_without_read_handles(self):
        from sprig_agent.investigation_history import lookup

        history, _ = self.inspect()
        original = deepcopy(history)
        result, = reports(history)
        key = result["investigation_id"]
        with closing(Tools(self.cfg, self.fail)) as tools:
            def verify():
                return lookup(history, tools, ["verify", key[:10]])["files"][0]["status"]

            self.assertEqual(lookup(history, tools, [])["reports"][0]["id"], key)
            self.assertEqual(lookup(history, tools, ["show", key]), result)
            self.assertEqual(verify(), "same")
            self.source.write_bytes(b"one = 2\r\ntwo = 2\rthree = 3\n")
            self.assertEqual(verify(), "changed")
            (self.cfg.workdir / ".sprigignore").write_bytes(b"unit-0/sample.py\n")
            with patch.object(tools, "verification_stamp", side_effect=AssertionError("excluded path opened")):
                self.assertEqual(verify(), "unavailable")
            self.source.unlink()
            (self.cfg.workdir / ".sprigignore").unlink()
            self.assertEqual(verify(), "unavailable")
            self.assertEqual(tools.read_versions.snapshot(), ())
        self.assertEqual(history, original)

    def test_malformed_ambiguous_and_out_of_scope_history_cannot_redirect_a_verification(self):
        from sprig_agent.investigation_history import lookup

        history, _ = self.inspect()
        row = next(item for item in history if item["role"] == "tool")
        result = json.loads(row["content"])
        key = result["investigation_id"]
        with closing(Tools(self.cfg, self.fail)) as tools, patch.object(
                Tools, "verification_stamp", side_effect=AssertionError("path opened")):
            for path in ("unit-1/outside.py", "../private", "unit-0", "unit-0/../../unknown", "."):
                with self.subTest(path=path):
                    result["source_reads"][0]["path"] = path
                    row["content"] = json.dumps(result)
                    self.assertEqual(lookup(history, tools, ["verify", key])["files"][0]["status"], "unavailable")
            result["source_reads"] = [{"path": "unit-0/sample.py", "lines": [[0, True]],
                                       "fingerprint": "0" * 24}]
            row["content"] = json.dumps(result)
            with self.assertRaises(ValueError):
                lookup(history, tools, ["verify", key])
            duplicate = deepcopy(history)
            another = key[:8] + ("0" if key[8] != "0" else "1") * 24
            for item in duplicate:
                if item["role"] == "tool":
                    item["content"] = row["content"].replace(key, another)
            for arguments in (["verify", key[:7]], ["verify", key[:8]], ["verify", "x" * 32],
                              ["show", key, "arg"], ["list", "-1"]):
                with self.assertRaises(ValueError):
                    lookup(history + duplicate, tools, arguments)

    def test_cli_local_commands_do_not_send_or_save_then_current_read_permission_still_applies(self):
        history, _ = self.inspect()
        key = reports(history)[0]["investigation_id"]
        config = replace(self.cfg, disabled_tools=("read_file",))
        output = []
        with closing(Tools(config, self.fail)) as tools:
            agent = Agent(config, Provider(config), tools, output.append, checkpoint=self.fail)
            commands = ["/investigations", "/investigations show " + key,
                        "/investigations verify " + key, "/exit"]
            with patch("builtins.input", side_effect=commands), patch.object(Provider, "complete", self.fail):
                self.assertEqual(cli.chat(agent, None, history, output.append, autostart=False), 0)
        local = [json.loads(line) for line in output if line.startswith("{")]
        self.assertEqual(local[0]["reports"][0]["id"], key)
        self.assertEqual(local[1], reports(history)[0])
        self.assertEqual(local[2]["files"][0]["status"], "unavailable")


class HistoryTuiTests(unittest.IsolatedAsyncioTestCase):
    async def test_review_after_reopening_a_session_keeps_history_unchanged(self):
        from textual.widgets import TextArea
        from sprig_agent.tui import SprigApp
        from tests.test_tui import TuiTests

        cfg = sandbox(self)
        api, captured = "chat_completions", []
        folder = cfg.workdir.parent / "saved"
        source = cfg.workdir / "unit-0" / "main.py"
        source.write_bytes(b"count = 5\n")
        replies = [answer(api, False, calls=proposals(1)),
                   answer(api, False, calls=[("read", "read_file", {"path": "unit-0/main.py"})]),
                   answer(api, False, text="Found five"), answer(api, False, text="Done")]
        with backend(api, replies, captured) as url:
            cfg = replace(cfg, base_url=url)
            with closing(SessionStore(folder, cfg)) as store, closing(Tools(cfg, lambda _: True)) as tools:
                agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                history, _ = agent.run("Inspect")
                key = reports(history)[0]["investigation_id"]
                store.save("review", history, **agent.reference_save_options())
            source.write_bytes(b"count = 7\n")
            app = SprigApp(cfg, session_dir=folder, resume="review")
            try:
                async with app.run_test(size=(96, 30)) as pilot:
                    editor = app.query_one("#task", TextArea)
                    for index, command in enumerate(("", " show " + key, " verify " + key[:8]), 1):
                        editor.load_text("/investigations" + command)
                        editor.focus()
                        await pilot.press("enter")
                        await TuiTests.until(self, pilot, lambda:
                                             not app.busy and app.transcript.count("[本地调查记录") == index)
                    self.assertIn('"status": "changed"', app.transcript)
                    self.assertEqual(app.messages, history)
                    self.assertEqual(app.store.load("review"), history)
                    self.assertEqual(app.tools.read_versions.snapshot(), ())
                    self.assertEqual(len(captured), 4)
            finally:
                app.close()
