"""Recover after a large approved edit without changing history or replaying the action."""
from contextlib import closing
import copy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent import cli
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import prepare_context, request_body
from sprig_agent.edit_batch import deferred_result
from sprig_agent.filesystem import Directory
from sprig_agent.native_protocols import parse_response
from sprig_agent.provider import Provider, ProviderError
from sprig_agent.session import SessionStore, validate_history
from sprig_agent.settings import load_settings, public_config
from sprig_agent.tools import Tools
from tests import test_tui as ui
from tests.test_glob_protocols import answer, values
from tests.test_native_protocols import backend, native
from tests.test_tui import ScriptedProvider, call, response


PROTOCOLS = ("chat_completions", "messages", "responses")
LARGE = 'a"b\\c 中文🙂\r\n' * 2200
PATH = "result.txt"
ARGS = {"path": PATH, "old": "", "new": LARGE}
RECEIPT = {"approved": True, "changed": True, "path": PATH,
           "sha256": hashlib.sha256(LARGE.encode()).hexdigest(), "read_id": "r0123456789ab-2"}


def result(identity, data):
    return {"role": "tool", "tool_call_id": identity, "content": json.dumps(data, ensure_ascii=False)}


def history(protocol="chat_completions"):
    intent = call("write", "edit_file", ARGS)
    if protocol != "chat_completions":
        intent = parse_response(protocol, native(protocol, "Keep this", [("write", "edit_file", ARGS)]))
    return [{"role": "system", "content": "system"}, {"role": "user", "content": "Retain this instruction"},
            intent, result("write", RECEIPT)]


def arguments(rows, index=2, number=0):
    return json.loads(rows[index]["tool_calls"][number]["function"]["arguments"])


class OverflowEdits(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "workspace"
        self.root.mkdir()
        self.config = Config(self.root, "fixture", max_output=100000, max_context_bytes=32768,
                             proxy="direct", compact_context=True, compact_recent_edits=True)

    def test_combined_edit_uses_only_the_same_batch_success_and_keeps_original_bodies(self):
        base = {"path": PATH, "read_id": "r0123456789ab-1"}
        first = ("early", "edit_lines", {**base, "edits": [{"start_line": 1, "end_line": 1, "new": LARGE}]})
        last = ("final", "edit_lines", {**base, "patch": "@@\n-end\n+fixed"})
        def proposal(api, final):
            if api != "chat_completions":
                return parse_response(api, native(api, "Both changes", [first, final]))
            intent = call(*first)
            intent["tool_calls"].extend(call(*final)["tool_calls"])
            return intent

        for protocol in PROTOCOLS:
            intent = proposal(protocol, last)
            for recent in (True, False):
                if not recent and protocol != "chat_completions":
                    continue  # Native blocks require the explicit overflow projection.
                cfg = replace(self.config, wire_api=protocol, context_keep_recent_messages=6,
                              compact_recent_edits=recent)
                rows = history()[:2] + [intent, result("early", deferred_result(2)), result("final", RECEIPT)]
                if not recent:
                    rows += [{"role": "user", "content": "continue"}] * 6
                original = copy.deepcopy(rows)
                projected, report = prepare_context(cfg, rows, [], True, force=True)
                self.assertTrue(report["within_budget"])
                self.assertEqual(report["after_bytes"], len(request_body(cfg, projected, [])))
                self.assertTrue(arguments(projected)["context_elided"])
                self.assertEqual(arguments(projected, number=1), last[2])
                self.assertEqual(projected[3:], rows[3:])
                self.assertEqual(rows, original)
                validate_history(projected)
                for reason in ("refused", "partial", "wrong-version", "wrong-path", "bad-index", "duplicate",
                               "out-of-order", "extra-field", "missing"):
                    failed = copy.deepcopy(rows)
                    if reason == "refused":
                        failed[4] = result("final", {"approved": False, "changed": False})
                    elif reason == "partial":
                        failed[4] = result("final", {**RECEIPT, "partial": True})
                    elif reason in ("wrong-version", "wrong-path"):
                        field = {"read_id": "r0123456789ab-9"} if reason == "wrong-version" else {"path": "other"}
                        failed[2] = proposal(protocol, (*last[:2], {**last[2], **field}))
                        failed[4] = result("final", {**RECEIPT, "path": field.get("path", PATH)})
                    elif reason == "bad-index":
                        failed[3] = result("early", deferred_result(1))
                    elif reason == "duplicate":
                        failed.append(copy.deepcopy(failed[4]))
                    elif reason == "out-of-order":
                        failed[3], failed[4] = failed[4], failed[3]
                    elif reason == "extra-field":
                        failed[3] = result("early", {**deferred_result(2), "error": "unverified"})
                    else:
                        failed.pop(4)
                    with self.subTest(protocol=protocol, recent=recent, reason=reason):
                        projected, report = prepare_context(cfg, failed, [], True, force=True)
                        self.assertEqual(projected, failed)
                        self.assertFalse(report["within_budget"])

    def test_only_explicit_overflow_can_shorten_an_edit_and_size_is_exact(self):
        for protocol in PROTOCOLS:
            cfg = replace(self.config, wire_api=protocol)
            history_rows = history(protocol)
            original = copy.deepcopy(history_rows)
            for enabled, compact, sufficient in ((False, True, False), (True, False, False),
                                                (True, True, True), (True, True, False)):
                with self.subTest(protocol=protocol, enabled=enabled, compact=compact, sufficient=sufficient):
                    config = replace(cfg, compact_recent_edits=enabled,
                                     max_context_bytes=200000 if sufficient else 32768)
                    rows, report = prepare_context(config, history_rows, [], compact, force=True)
                    self.assertEqual(report["after_bytes"], len(request_body(config, rows, [])))
                    self.assertEqual(report["before_bytes"], len(request_body(config, original, [])))
                    self.assertEqual(history_rows, original)
                    if not (enabled and compact and not sufficient):
                        self.assertEqual(rows, original)
                        self.assertEqual(report["within_budget"], sufficient)
                        continue
                    self.assertTrue(report["within_budget"])
                    self.assertTrue(arguments(rows)["context_elided"])
                    self.assertEqual(arguments(rows)["path"], PATH)
                    self.assertEqual(rows[:2], original[:2])
                    self.assertEqual(rows[3], original[3])
                    self.assertEqual(rows[2]["content"], original[2]["content"])
                    if protocol != "chat_completions":
                        self.assertEqual(rows[2]["native_state"]["output"][0], original[2]["native_state"]["output"][0])
                    change, = report["changes"]
                    self.assertEqual(change["operation"], "compact_completed_edit")
                    self.assertEqual(report["before_bytes"] - report["after_bytes"],
                                     change["before_bytes"] - change["after_bytes"])
                    validate_history(rows)
                    approve = Mock()
                    with closing(Tools(config, approve)) as tools:
                        self.assertIn("error", tools.execute("edit_file", arguments(rows)))
                    approve.assert_not_called()

    def test_ambiguous_malformed_partial_and_unfinished_receipts_never_qualify(self):
        for modification in ({"approved": False}, {"approved": 1}, {"changed": False}, {"changed": 1},
                             {"path": "wrong"}, {"error": "error"}, {"outcome": "uncertain"}, {"partial": True},
                             {"cancelled": True}, {"skipped": True}, {"interrupted": True}, {"timed_out": True},
                             {"future_state": "unknown"}):
            rows = history()
            rows[-1] = result("write", {**RECEIPT, **modification})
            with self.subTest(modification=modification):
                self.assertEqual(prepare_context(self.config, rows, [], True)[0], rows)
        for variant in ("duplicate-call", "duplicate-result", "no-result", "intervening-user",
                        "duplicate-field", "duplicate-path", "wrong-name", "invalid-body"):
            rows = history()
            function = rows[2]["tool_calls"][0]["function"]
            if variant == "duplicate-call":
                rows.append(copy.deepcopy(rows[2]))
            elif variant == "duplicate-result":
                rows.append(copy.deepcopy(rows[3]))
            elif variant == "no-result":
                rows.pop()
            elif variant == "intervening-user":
                rows.insert(3, {"role": "user", "content": "stop"})
            elif variant == "duplicate-field":
                rows[-1]["content"] = '{"approved":false,' + rows[-1]["content"][1:]
            elif variant == "duplicate-path":
                function["arguments"] = '{"path":"bad",' + function["arguments"][1:]
            elif variant == "wrong-name":
                function["name"] = "run"
            else:
                function["arguments"] = json.dumps({**ARGS, "old": 42})
            with self.subTest(variant=variant):
                projected, report = prepare_context(self.config, rows, [], True)
                self.assertEqual(projected, rows)
                self.assertFalse(report["within_budget"])

    def test_largest_savings_first_preserves_small_repair_user_guidance_and_failures(self):
        first = ("small", "edit_file", {"path": "a", "edits": [{"old": "old", "new": "a"*1000}]})
        last = ("write", "edit_file", ARGS)
        for protocol in PROTOCOLS:
            cfg = replace(self.config, wire_api=protocol)
            rows = history(protocol)[:2]
            if protocol == "chat_completions":
                intent = call(*first)
                intent["tool_calls"] += call(*last)["tool_calls"]
                intent["reasoning_content"] = "private state"
            else:
                intent = parse_response(protocol, native(protocol, "Both edits", [first, last]))
            rows.extend([intent, result("small", {**RECEIPT, "path": "a"}), result("write", RECEIPT),
                         call("check", "run", {"argv": ["check"]}),
                         result("check", {"approved": True, "returncode": 1, "output": "keep failure"}),
                         {"role": "user", "content": "Please continue the fix"}])
            with self.subTest(protocol=protocol):
                projected, report = prepare_context(cfg, rows, [], True)
                self.assertTrue(report["within_budget"])
                self.assertEqual(arguments(projected), first[2])
                self.assertTrue(arguments(projected, number=1)["context_elided"])
                self.assertEqual(projected[3:], rows[3:])
                self.assertEqual(projected[2].get("reasoning_content"), rows[2].get("reasoning_content"))
                self.assertEqual(report["after_bytes"], len(request_body(cfg, projected, [])))
                rows[-1]["content"] = "keep user text" * 5000
                projected, report = prepare_context(cfg, rows, [], True)
                self.assertFalse(report["within_budget"])
                self.assertEqual(projected, rows)

    def test_line_edits_and_multi_patch_require_complete_matching_evidence(self):
        read_id = "r0123456789ab-1"
        entries = [{"path": path, "read_id": read_id, "patch": "@@\n-old\n+" + "y"*35000 + "\n"}
                   for path in ("a", "b")]
        files = [{"file": i, "changed": True, "path": entry["path"], "read_id": f"r0123456789ab-{i+1}"}
                 for i, entry in enumerate(entries, 1)]
        receipt = {"approved": True, "changed": True, "changed_files": 2, "requested_files": 2,
                   "unchanged_files": 0, "files": files}
        for name, args, evidence in (
                ("edit_lines", entries[0], {**RECEIPT, "path": "a"}),
                ("edit_lines", {"read_id": read_id, "path": PATH,
                                "edits": [{"start_line": 1, "end_line": 2, "new": LARGE}]}, RECEIPT),
                ("patch_files", {"files": entries}, receipt)):
            rows = history()[:2] + [call("edit", name, args), result("edit", evidence)]
            projected, report = prepare_context(self.config, rows, [], True)
            self.assertTrue(report["within_budget"])
            self.assertTrue(arguments(projected)["context_elided"])
            self.assertEqual(projected[-1], rows[-1])
            with closing(Tools(self.config, Mock())) as tools:
                self.assertIn("error", tools.execute(name, arguments(projected)))
        for patch_data in ({"files": files[:1]}, {"files": list(reversed(files))}, {"files_omitted": 1},
                           {"changed_files": 1}, {"partial": True}, {"approved": False},
                           {"files": [files[0], {**files[1], "changed": False}]}):
            rows[-1] = result("edit", {**receipt, **patch_data})
            self.assertEqual(prepare_context(self.config, rows, [], True)[0], rows)

    def test_three_real_wire_encoders_under_budget_with_fresh_check_approval(self):
        for protocol in PROTOCOLS:
            for stream in (False, True):
                path = self.root / PATH
                path.unlink(missing_ok=True)
                replies = [answer(protocol, stream, calls=[("write", "edit_file", ARGS)]),
                           answer(protocol, stream, text="Done")]
                captured, saved, events = [], [], []
                verify = (sys.executable, "-I", "-c",
                          "from pathlib import Path; import hashlib; "
                          f"assert hashlib.sha256(Path('{PATH}').read_bytes()).hexdigest()=='{RECEIPT['sha256']}'")
                with self.subTest(protocol=protocol, stream=stream), backend(protocol, replies, captured, stream=stream) as url:
                    cfg = replace(self.config, base_url=url, wire_api=protocol, stream=stream, checks=(verify,))
                    approve = Mock(return_value=True)
                    with closing(Tools(cfg, approve)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, events.append,
                                      checkpoint=lambda rows: saved.append(copy.deepcopy(rows)))
                        full, ok = agent.run("Create the text file")
                    self.assertTrue(ok)
                    self.assertEqual(len(captured), 2)
                    self.assertTrue(all(r["bytes"] <= cfg.max_context_bytes for r in captured))
                    self.assertTrue(any(f"→ {captured[-1]['bytes']} bytes" in line for line in events))
                    self.assertIn("[context] Omitted text for 1 completed edit. Kept all edit results.", events)
                    self.assertEqual(approve.call_count, 2)
                    self.assertEqual(path.read_bytes(), LARGE.encode())
                    self.assertEqual(arguments(full), ARGS)
                    self.assertEqual(arguments(saved[-1]), ARGS)
                    self.assertNotIn("context_elided", json.dumps(saved))
                    wire = list(values(captured[-1]["body"]))
                    self.assertTrue(any(row.get("context_elided") and row.get("path") == PATH for row in wire))
                    self.assertTrue(any(row.get("approved") is True and row.get("changed") is True for row in wire))
                    validate_history(full)

    def test_stop_preview_reject_enable_and_continue_in_chat_does_not_rewrite_the_file(self):
        config = replace(self.config, compact_recent_edits=False)
        provider = ScriptedProvider([call("write", "edit_file", ARGS), response("Finished")])
        writes = Mock(return_value=True)
        output, saved = [], []
        with closing(Tools(config, writes)) as tools:
            agent = Agent(config, provider, tools, output.append, checkpoint=lambda rows: saved.append(copy.deepcopy(rows)))

            def commands():
                self.assertEqual(len(provider.calls), 1)
                self.assertTrue(any("context byte budget exceeded" in line for line in output))
                self.assertEqual((self.root / PATH).read_bytes(), LARGE.encode())
                yield "/compact edits"
                self.assertFalse(agent.compact_recent_edits)
                yield "/compact edits"
                self.assertTrue(agent.compact_recent_edits)
                self.assertEqual(len(provider.calls), 1)
                yield "/continue"
                self.assertEqual(len(provider.calls), 2)
                yield "/exit"

            with patch("builtins.input", side_effect=commands()), patch.object(cli, "approve", side_effect=[False, True]):
                self.assertEqual(cli.chat(agent, "Create file", None, output.append), 0)
        writes.assert_called_once()
        self.assertTrue(arguments(provider.calls[-1])["context_elided"])
        self.assertEqual(arguments(saved[-1]), ARGS)
        self.assertTrue(any("compact_completed_edit" in line for line in output))
        self.assertFalse(any(LARGE[:50] in line for line in output))

    def test_disk_resume_keeps_native_proof_and_requires_no_new_write(self):
        for protocol in PROTOCOLS:
            cfg = replace(self.config, wire_api=protocol, compact_recent_edits=False)
            archive = self.root.parent / protocol
            rows = history(protocol)
            with self.subTest(protocol=protocol), closing(SessionStore(archive, cfg)) as store:
                store.save("partial", rows)
            cfg = replace(cfg, compact_recent_edits=True)
            with closing(SessionStore(archive, cfg)) as store:
                loaded = store.load("partial")
                provider, approve = ScriptedProvider([response("Reviewed")]), Mock()
                with closing(Tools(cfg, approve)) as tools:
                    agent = Agent(cfg, provider, tools, lambda _: None)
                    restored, complete = agent.run(None, loaded, preflight=True)
                self.assertTrue(complete)
                approve.assert_not_called()
                self.assertEqual(len(provider.calls), 1)
                self.assertTrue(arguments(provider.calls[0])["context_elided"])
                self.assertFalse((self.root / PATH).exists())
                store.save("finished", restored)
                self.assertEqual(store.load("finished")[2:4], rows[2:4])
                self.assertEqual(store.load("partial"), rows)

    def test_mixed_batch_shortens_only_completed_edit_and_preserves_refusal(self):
        rows = history()
        denied = call("reject", "edit_file", {"path": "two", "old": "a", "new": "b"*1000})
        rows[2]["tool_calls"].extend(denied["tool_calls"])
        rows.append(result("reject", {"approved": False, "changed": False}))
        selected, report = prepare_context(self.config, rows, [], True)
        self.assertTrue(report["within_budget"])
        self.assertEqual(selected[2]["tool_calls"][1], denied["tool_calls"][0])
        self.assertTrue(arguments(selected)["context_elided"])
        self.assertEqual(rows[3:], selected[3:])
        self.assertEqual([change["tool_call_id"] for change in report["changes"]], ["write"])

    def test_exact_wire_boundary_keeps_entire_body_and_one_byte_over_activates_recovery(self):
        for protocol in PROTOCOLS:
            config = replace(self.config, wire_api=protocol)
            rows = history(protocol)
            exact = len(request_body(config, rows, []))
            with self.subTest(protocol=protocol):
                kept, _ = prepare_context(replace(config, max_context_bytes=exact), rows, [], True)
                self.assertEqual(kept, rows)
                fitted, report = prepare_context(replace(config, max_context_bytes=exact - 1), rows, [], True)
                self.assertTrue(report["within_budget"])
                self.assertTrue(arguments(fitted)["context_elided"])

    def test_preserve_failing_check_or_fit_its_diagnostic_tail_with_the_edit(self):
        check = (sys.executable, "-I", "check.py")
        cfg = replace(self.config, checks=(check,))
        for size in (4000, 60000):
            with self.subTest(size=size):
                output = "x"*size + "\nFAIL test_missing_option"
                rows = history() + [call("check", "run_check", {"index": 1}),
                                    result("check", {"approved": True, "returncode": 1, "output": output,
                                                     "check": 1, "overall_acceptance": False})]
                projected, report = prepare_context(cfg, rows, [], True)
                self.assertTrue(arguments(projected)["context_elided"])
                observed = json.loads(projected[-1]["content"])
                self.assertEqual(observed["returncode"], 1)
                self.assertTrue(observed["output"].endswith("FAIL test_missing_option"))
                self.assertEqual(observed["output"] == output, size == 4000)
                self.assertEqual(report["after_bytes"], len(request_body(cfg, projected, [])))
                self.assertTrue(report["within_budget"])
                self.assertEqual(json.loads(rows[-1]["content"])["output"], output)
        # An ordinary model command keeps its complete failure, even for matching argv.
        rows[-2:] = [call("command", "run", {"argv": list(check)}),
                     result("command", {"approved": True, "returncode": 1, "output": output})]
        projected, report = prepare_context(cfg, rows, [], True)
        self.assertFalse(report["within_budget"])
        self.assertEqual(projected, rows)

    def test_overflow_budget_or_cancellation_stops_before_provider_and_preserves_edits(self):
        rows = history()
        provider = ScriptedProvider([])
        with closing(Tools(self.config, Mock())) as tools:
            agent = Agent(self.config, provider, tools, lambda _: None)
            with patch("sprig_agent.context.fit_edit_bodies", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    agent.run(None, rows)
            rows.append({"role": "user", "content": "new instructions"*4000})
            with self.assertRaisesRegex(ProviderError, "context byte budget exceeded"):
                agent.run(None, rows)
            self.assertEqual(provider.calls, [])
            self.assertEqual(arguments(rows), ARGS)
            self.assertEqual(rows[-1]["content"], "new instructions"*4000)

    def test_do_not_hide_native_mismatch_or_reintroduce_a_redacted_path(self):
        for protocol in ("messages", "responses"):
            cfg = replace(self.config, wire_api=protocol)
            rows = history(protocol)
            rows[2]["tool_calls"][0]["function"]["arguments"] = '{"path":"other"}'
            with self.subTest(protocol=protocol), self.assertRaises(ProviderError):
                prepare_context(cfg, rows, [], True)
        config = replace(self.config, api_key=PATH)
        projected, report = prepare_context(config, history(), [], True)
        self.assertNotIn(PATH, json.dumps([projected, report]))
        self.assertFalse(report["within_budget"])
        self.assertFalse(report["changes"])

    def test_settings_profile_override_and_invalid_values(self):
        path = self.root / "config.toml"
        body = ('provider="test"\n[providers.test]\nmodel="fixture"\n[context]\ncompact=true\n'
                '[profiles.compact.context]\ncompact_recent_edits=true\n')
        with Directory(self.root) as directory:
            directory.write_new(path.name, body.encode(), private=True)
        settings = load_settings(path)
        options = {"workdir": str(self.root)}
        self.assertFalse(settings.resolve(options, {})[0].compact_recent_edits)
        cfg, details = settings.resolve({**options, "profile": "compact"}, {})
        public = public_config(cfg, details)
        self.assertTrue(public["context"]["compact_recent_edits"])
        self.assertEqual(public["setting_sources"]["compact_recent_edits"], "profile")
        cfg, details = settings.resolve({**options, "profile": "compact", "compact_recent_edits": False}, {})
        self.assertFalse(cfg.compact_recent_edits)
        self.assertEqual(public_config(cfg, details)["setting_sources"]["compact_recent_edits"], "CLI")
        path.write_text(body.replace("recent_edits=true", "recent_edits=1"), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_settings(path)


class OverflowTuiTests(unittest.IsolatedAsyncioTestCase):
    setUp = ui.TuiTests.setUp
    asyncSetUp = ui.TuiTests.asyncSetUp
    app = ui.TuiTests.app
    until = ui.TuiTests.until
    click = ui.TuiTests.click
    send_text = ui.TuiTests.send_text

    async def test_tui_preview_has_no_side_effect_until_approved_and_continued(self):
        self.config = replace(self.config, max_context_bytes=32768)
        provider = ScriptedProvider([response("Finished")])
        app = self.app(provider)
        async with app.run_test(size=(80, 24)) as pilot:
            app.messages = history()
            await self.send_text(pilot, "/compact edits")
            await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
            self.assertIn("compact_completed_edit", app.screen.description)
            self.assertNotIn(LARGE[:50], app.screen.description)
            await pilot.press("enter")
            await self.until(pilot, lambda: not isinstance(app.screen, ui.ApprovalScreen))
            self.assertFalse(app.agent.compact_context)
            self.assertFalse(app.agent.compact_recent_edits)
            await self.send_text(pilot, "/compact edits")
            await self.until(pilot, lambda: isinstance(app.screen, ui.ApprovalScreen))
            await self.click(pilot, "#approve")
            await self.until(pilot, lambda: app.agent.compact_recent_edits)
            self.assertEqual(provider.calls, [])
            await self.send_text(pilot, "/continue")
            await self.until(pilot, lambda: provider.calls and not app.busy)
            self.assertTrue(arguments(provider.calls[0])["context_elided"])
            self.assertEqual(arguments(app.messages), ARGS)
            self.assertFalse((self.root / PATH).exists())
