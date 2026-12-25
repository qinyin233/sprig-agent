"""Ephemeral source supplied by the application can support a reviewed repair."""

from contextlib import closing
from dataclasses import replace
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import request_size
from sprig_agent.provider import Provider
from sprig_agent.session import validate_history
from sprig_agent.tools import PATCH_FILES_SCHEMA, Tools
from tests.test_check_failures import result
from tests.test_glob_protocols import answer, values
from tests.test_multi_patch import offered
from tests.test_named_reads import call
from tests.test_native_protocols import backend
from tests.test_references import reference_frames


PATHS = ("lib/alpha.py", "pkg/beta.py")
CHECK = (sys.executable, "-I", "-B", "-c",
         "from pathlib import Path\n"
         "bad = [p for p in ('lib/alpha.py', 'pkg/beta.py') if b'value = 42' not in Path(p).read_bytes()]\n"
         "for p in bad: print(p + ':2: wrong value')\n"
         "raise SystemExit(bool(bad))")


def excerpts(payload):
    return [item for row in values(payload) for item in row.get("source_excerpts", ())]


def files(rows):
    return [{"path": row["path"], "read_id": row["read_id"], "patch": "@@\n-value = 0\n+value = 42\n"}
            for row in rows]


class RequestEditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for path in PATHS:
            folder = (self.root / path).parent
            folder.mkdir()
            (folder / "AGENTS.md").write_bytes(f"RULE_{folder.name}\n".encode())
        self.original = b"# PRIVATE_FIXTURE\nvalue = 0\n"
        self.original_numbered = "1: # PRIVATE_FIXTURE\n2: value = 0\n"
        self.reset_files()
        self.config = Config(self.root, "offline", proxy="direct", max_steps=1, max_context_bytes=16384,
                             checks=(CHECK,), check_before_task=True, check_source_paths=PATHS)

    def reset_files(self):
        for path in PATHS:
            (self.root / path).write_bytes(self.original)

    def test_first_request_can_patch_two_files_using_each_source_kind(self):
        for api, stream, count in product(("chat_completions", "messages", "responses"), (False, True), range(3)):
            with self.subTest(api=api, stream=stream, references=count):
                self.reset_files()
                captured, approvals = [], []

                def repair(payload):
                    if "patch_files" not in offered(payload):
                        return answer(api, stream, text="Missing patch tool")
                    rows = list(reference_frames(payload)) + excerpts(payload)
                    return answer(api, stream, calls=[("fix", "patch_files", {"files": files(rows)})])

                with backend(api, [repair], captured, stream=stream) as url:
                    cfg = replace(self.config, wire_api=api, base_url=url, stream=stream,
                                  check_history_format="observations" if stream else "tool_calls",
                                  check_before_task=count < 2, reference_files=PATHS[:count],
                                  check_source_paths=PATHS[count:])
                    with closing(Tools(cfg, lambda msg: approvals.append(msg.split()[0]) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        history, done = agent.run("Repair both values")
                self.assertEqual(len(captured), 1)
                payload = captured[0]["body"]
                self.assertLessEqual(captured[0]["bytes"], cfg.max_context_bytes)
                self.assertEqual([row["path"] for row in reference_frames(payload)], list(PATHS[:count]))
                self.assertEqual([row["path"] for row in excerpts(payload)], list(PATHS[count:]))
                for path in PATHS:
                    self.assertEqual(json.dumps(payload).count("RULE_" + path.split("/")[0]), 1)
                self.assertIn("patch_files", offered(payload))
                self.assertTrue(done)
                baseline = ["RUN"] if count < 2 else []
                self.assertEqual(approvals, baseline + ["WRITE", "WRITE", "RUN"])
                self.assertEqual(history, validate_history(history))
                self.assertNotIn("PRIVATE_FIXTURE", json.dumps([history, agent.reference_state()]))
                for path in PATHS:
                    self.assertEqual((self.root / path).read_bytes(), self.original.replace(b"0", b"42"))

    def project(self, cfg, *, ceiling=None, paths=PATHS, prepare=None):
        with closing(Tools(cfg, self.fail)) as tools:
            agent = Agent(cfg, None, tools, self.fail)
            history = [{"role": "system", "content": agent._prompt()}, {"role": "user", "content": "Repair"}]
            if prepare:
                prepare(tools, history)
            if paths:
                data = result("\n".join(f"{p}:2: wrong value" for p in paths), check=1, overall_acceptance=False)
                history.extend([call("check", "run_check", {"index": 1}),
                                {"role": "tool", "tool_call_id": "check", "content": json.dumps(data)}])
            request, records, reads = agent._prepare_request(history, 1)
            messages, stats = agent.project_context(request)
            if ceiling is not None:
                stats["budget_bytes"] = ceiling
            schemas = agent._finalize_request(messages, stats, step=1, records=records, reference_reads=reads)
            self.assertEqual(request_size(cfg, messages, schemas), stats["after_bytes"])
            self.assertLessEqual(stats["after_bytes"], stats["budget_bytes"])
            self.assertFalse(excerpts([row for row in history if row["role"] == "tool"]))
            self.assertLessEqual(sum(row == PATCH_FILES_SCHEMA for row in schemas), 1)
            return messages, schemas

    def test_optional_patch_never_displaces_source_or_rules_at_the_byte_boundary(self):
        for api in ("chat_completions", "messages", "responses"):
            with self.subTest(api=api):
                cfg = replace(self.config, wire_api=api, model_commands="checks-only")
                request, schemas = self.project(cfg)
                self.assertIn(PATCH_FILES_SCHEMA, schemas)
                self.assertIn("already inspected", request[0]["content"])
                bare = [row for row in schemas if row != PATCH_FILES_SCHEMA]
                short, schemas = self.project(cfg, ceiling=request_size(cfg, request, bare))
                self.assertNotIn(PATCH_FILES_SCHEMA, schemas)
                self.assertEqual(len(excerpts(short)), 2)
                for folder in ("lib", "pkg"):
                    self.assertIn("RULE_" + folder, short[0]["content"])
                # Fit only the two excerpts, then allow exactly one more schema.
                minimal, base = self.project(cfg, ceiling=request_size(cfg, short, schemas) - 1)
                exact = request_size(cfg, minimal, [*base, PATCH_FILES_SCHEMA])
                for gap in (0, 1):
                    messages, schemas = self.project(cfg, ceiling=exact - gap)
                    self.assertEqual(PATCH_FILES_SCHEMA in schemas, not gap)
                    self.assertEqual([row["content"] for row in excerpts(messages)], [self.original_numbered] * 2)

    def test_only_distinct_delivered_reads_count_toward_a_patch(self):
        def prior(tools, history):
            read = tools.execute("read_file", {"path": PATHS[0]})
            history.extend([call("prior", "read_file", {"path": PATHS[0]}),
                            {"role": "tool", "tool_call_id": "prior", "content": json.dumps(read)}])

        def hidden(tools, history):
            # A live but invisible ID and a user-provided lookalike do not count.
            read = tools.execute("read_file", {"path": PATHS[0]})
            history[-1]["content"] += json.dumps({"source_excerpts": [read]})

        for prepare, shown in ((prior, True), (hidden, False)):
            _, schemas = self.project(self.config, paths=PATHS[1:], prepare=prepare)
            self.assertEqual(PATCH_FILES_SCHEMA in schemas, shown)
        cfg = replace(self.config, reference_files=PATHS[:1])
        _, schemas = self.project(cfg, paths=PATHS[:1])
        self.assertNotIn(PATCH_FILES_SCHEMA, schemas)
        _, schemas = self.project(cfg, prepare=prior)
        self.assertIn(PATCH_FILES_SCHEMA, schemas)
        (self.root / PATHS[0]).write_bytes(b"x" * 33000)
        request, schemas = self.project(cfg, paths=PATHS[1:])
        self.assertFalse(next(reference_frames(request))["content_attached"])
        self.assertNotIn(PATCH_FILES_SCHEMA, schemas)

    def test_body_dropped_for_wire_budget_cannot_enable_patch_even_with_a_cached_id(self):
        (self.root / PATHS[-1]).write_bytes(b"x" * 12000)
        cfg = Config(self.root, "offline", reference_files=PATHS, max_context_bytes=16384, max_output=16000,
                     reference_budget_fallback=True)

        def earlier(tools, history):
            self.assertIn("read_id", tools.execute("read_file", {"path": PATHS[-1]}))

        request, schemas = self.project(cfg, paths=(), prepare=earlier)
        first, second = reference_frames(request)
        self.assertTrue(first["content_attached"])
        self.assertFalse(second["content_attached"])
        self.assertNotIn("read_id", second)
        self.assertNotIn(PATCH_FILES_SCHEMA, schemas)

    def test_disabled_prerequisites_and_read_only_never_offer_a_patch(self):
        for disabled in ("read_file", "edit_file", "edit_lines", "patch_files"):
            with self.subTest(disabled=disabled):
                request, schemas = self.project(replace(self.config, disabled_tools=(disabled,)))
                self.assertNotIn(PATCH_FILES_SCHEMA, schemas)
                if disabled != "patch_files":
                    self.assertNotIn("already inspected", request[0]["content"])
        cfg = Config(self.root, "offline", read_only=True, reference_files=PATHS)
        request, schemas = self.project(cfg, paths=())
        self.assertNotIn(PATCH_FILES_SCHEMA, schemas)
        self.assertNotIn("already inspected", request[0]["content"])

    def test_reference_preview_matches_current_source_tools_and_nested_rules(self):
        cfg = Config(self.root, "offline", reference_files=PATHS)
        provider = Mock()
        provider.complete.return_value = {"role": "assistant", "content": "Read"}
        with closing(Tools(cfg, self.fail)) as tools:
            agent = Agent(cfg, provider, tools, lambda _: None)
            preview = agent.context_preview([{"role": "system", "content": "system"},
                                             {"role": "user", "content": "Inspect"}])
            agent.run("Inspect")
            request, schemas = provider.complete.call_args.args
            self.assertIn(PATCH_FILES_SCHEMA, schemas)
            self.assertEqual(preview["after_bytes"], request_size(cfg, request, schemas))
            self.assertNotIn("PRIVATE_FIXTURE", json.dumps(preview))

    def test_preflight_rechecks_both_files_and_can_decline_the_second_diff(self):
        cfg = replace(self.config, reference_files=PATHS, check_before_task=False)
        for event in ("file", "rules", "decline"):
            with self.subTest(event=event):
                self.reset_files()
                approvals = []

                def propose(messages, schemas):
                    self.assertIn(PATCH_FILES_SCHEMA, schemas)
                    if event == "file":
                        (self.root / PATHS[1]).write_bytes(b"# newer\n" + self.original)
                    if event == "rules":
                        (self.root / "pkg/AGENTS.md").write_bytes(b"NEW_RULE\n")
                    return call("change", "patch_files", {"files": files(reference_frames(messages))})

                def approve(text):
                    approvals.append(text.split()[0])
                    return len(approvals) == 1

                with closing(Tools(cfg, approve)) as tools:
                    agent = Agent(cfg, Mock(complete=propose), tools, lambda _: None)
                    history, done = agent.run("Repair")
                self.assertFalse(done)
                self.assertEqual(approvals, ["WRITE", "WRITE"] if event == "decline" else [])
                self.assertEqual((self.root / PATHS[0]).read_bytes(),
                                 self.original.replace(b"0", b"42") if event == "decline" else self.original)
                self.assertTrue((self.root / PATHS[1]).read_bytes().endswith(self.original))
                self.assertEqual(history, validate_history(history))

    def test_last_checked_response_can_repair_or_report_without_an_unusable_read(self):
        for api, stream in product(("chat_completions", "messages", "responses"), (False, True)):
            with self.subTest(api=api, stream=stream):
                self.reset_files()
                captured, approvals = [], []

                def repair(payload):
                    if "read_file" in offered(payload):
                        return answer(api, stream, calls=[("read", "read_file", {"path": PATHS[0]})])
                    return answer(api, stream, calls=[("fix", "patch_files", {"files": files(excerpts(payload))})])

                with backend(api, [repair], captured, stream=stream) as url:
                    cfg = replace(self.config, wire_api=api, base_url=url, stream=stream, check_after_edit=True,
                                  check_history_format="observations" if stream else "tool_calls")
                    with closing(Tools(cfg, lambda msg: approvals.append(msg.split()[0]) or True)) as tools:
                        agent = Agent(cfg, Provider(cfg), tools, lambda _: None)
                        history, done = agent.run("Repair both values")
                self.assertEqual(len(captured), 1)
                self.assertEqual(offered(captured[0]["body"]), {"edit_file", "edit_lines", "patch_files"})
                self.assertTrue(done)
                self.assertEqual(approvals, ["RUN", "WRITE", "WRITE", "RUN"])
                self.assertEqual(history, validate_history(history))
                self.assertNotIn("PRIVATE_FIXTURE", json.dumps(history))

    def test_final_check_focus_does_not_accept_mixed_calls_or_require_a_write(self):
        for review in (True, False):
            def reply(request, schemas):
                self.assertNotIn("read_file", offered({"tools": schemas}))
                self.assertIn("specific gaps", request[0]["content"])
                if review:
                    return {"role": "assistant", "content": "I need more evidence."}
                message = call("fix", "patch_files", {"files": files(excerpts(request))})
                message["tool_calls"].extend(call("inspect", "read_file", {"path": PATHS[0]})["tool_calls"])
                return message

            approvals = []
            cfg = replace(self.config, check_after_edit=True)
            with closing(Tools(cfg, lambda prompt: approvals.append(prompt.split()[0]) or True)) as tools:
                agent = Agent(cfg, Mock(complete=reply), tools, lambda _: None)
                history, done = agent.run("Review" if review else "Repair")
            self.assertFalse(done)
            self.assertEqual(approvals, ["RUN", "RUN"] if review else ["RUN"])
            if not review:
                self.assertTrue(all(json.loads(m["content"])["skipped"] for m in history[-2:]))
            for path in PATHS:
                self.assertEqual((self.root / path).read_bytes(), self.original)

    def test_focus_needs_current_versions_and_source_for_every_failed_check(self):
        cfg = replace(self.config, check_after_edit=True)
        second = (sys.executable, "-I", "-B", "-c", "print('no location'); raise SystemExit(1)")
        for scenario in ("partial", "stale", "more_time", "no_excerpts", "disabled"):
            with self.subTest(scenario=scenario):
                self.reset_files()
                options = {"partial": {"checks": (CHECK, second)}, "stale": {}, "more_time": {"max_steps": 2},
                           "no_excerpts": {"check_source_paths": ()}, "disabled": {"disabled_tools": ("edit_lines",)}}
                config = replace(cfg, **options[scenario])
                provider = Mock()
                provider.complete.return_value = {"role": "assistant", "content": "More context needed."}
                with closing(Tools(config, lambda msg: msg.startswith("RUN"))) as tools:
                    original = tools.verified_read_sources

                    def verify(sources):
                        if scenario == "stale":
                            (self.root / PATHS[-1]).write_bytes(self.original + b"# changed\n")
                        return original(sources)

                    with patch.object(tools, "verified_read_sources", side_effect=verify) as verified:
                        Agent(config, provider, tools, lambda _: None).run("Check")
                        if scenario == "stale":
                            verified.assert_called_once()
                for request in provider.complete.call_args_list:
                    self.assertIn("read_file", offered({"tools": request.args[1]}))
