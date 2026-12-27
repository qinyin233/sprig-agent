"""Real repository/oracle and loopback protocols; scripted replies are not model scores."""

import base64
from contextlib import contextmanager
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shlex
import sys
import threading
import unittest

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("requests_integration_entry", ROOT / "scripts/benchmark-requests-task.py")
entry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entry)
from tests.test_native_protocols import native, stream_events, sse
from tests.test_generation_options import envelope, stream_body

OLD = "        InvalidJSONError.__init__(self, *self.args, **kwargs)\n"
NEW = OLD + "\n    def __reduce__(self):\n        return CompatJSONDecodeError.__reduce__(self)\n"


@contextmanager
def backend(protocol, calls, *, streamed=False):
    captured = []
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            captured.append({"path": self.path, "bytes": len(raw)})
            value = calls[len(captured) - 1]
            if protocol == "chat_completions":
                message = {"role": "assistant", "content": value if isinstance(value, str) else None}
                reason = "stop" if isinstance(value, str) else "tool_calls"
                if not isinstance(value, str):
                    identity, name, arguments = value
                    message["tool_calls"] = [{"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]
                if streamed:
                    delta = {key: item for key, item in message.items() if key != "role"}
                    for index, call in enumerate(delta.get("tool_calls", [])):
                        call["index"] = index
                    body = stream_body(delta, reason)
                else:
                    body = envelope(message, reason)
            else:
                data = native(protocol, value if isinstance(value, str) else None, () if isinstance(value, str) else [value])
                body = sse(stream_events(protocol, data)) if streamed else json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", captured
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


class RequestsTaskIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if sys.version_info[:2] != (3, 12):
            raise RuntimeError("use the locked Requests Python 3.12 environment")
        cls.fixture = Path(os.environ["SPRIG_REQUESTS_FIXTURE"])
        cls.adapter = entry.task_module.RequestsTask(cls.fixture)

    def options(self, url, protocol="chat_completions", **extra):
        return {"model": "fixture", "base_url": url, "api_key": "fixture-private-marker", "wire_api": protocol,
                "timeout": 60, "max_steps": 4, **extra}

    def repair_calls(self):
        path = "src/requests/exceptions.py"
        return [("read1", "read_file", {"path": path}), ("edit1", "edit_file", {"path": path, "old": OLD, "new": NEW}), "Done"]

    def test_comparison_environment_contains_the_complete_sprig_runtime(self):
        from importlib.metadata import requires, version
        from packaging.requirements import Requirement
        from sprig_agent.config import Config
        from sprig_agent.tools import Tools
        for value in requires("sprig-agent"):
            requirement = Requirement(value)
            if requirement.marker is None or requirement.marker.evaluate({"extra": ""}):
                self.assertIn(version(requirement.name), requirement.specifier)
        for name in ("re2", "PIL", "yaml", "jsonschema", "textual", "tree_sitter", "tree_sitter_c",
                     "tree_sitter_cpp", "tree_sitter_go", "tree_sitter_java", "tree_sitter_javascript",
                     "tree_sitter_rust", "tree_sitter_typescript"):
            importlib.import_module(name)
        with entry.bench.disposable() as parent:
            root = parent / "workspace"
            entry.bench.suite.seed(root, self.adapter.files)
            with closing(Tools(Config(root, "fixture"), lambda _: self.fail("read-only map asked approval"))) as tools:
                result = tools.project_map(path="src/requests/exceptions.py")
            self.assertNotIn("error", result)
            self.assertIn("JSONDecodeError", json.dumps(result))

    def test_missing_paths_for_every_source_module(self):
        from benchmarks.repositories.navigation_checks import check_missing_paths
        self.assertEqual(check_missing_paths(self, entry.bench, self.adapter.files), 36)

    def test_source_navigation_at_every_raise(self):
        from benchmarks.repositories.navigation_checks import check_raise_sites
        checked, first_page = check_raise_sites(self, entry.bench, self.adapter.files)
        self.assertEqual(checked, 63)
        self.assertGreaterEqual(first_page, 62)

    def test_three_protocols_json_and_sse_repair_and_run_the_real_external_acceptance(self):
        for protocol in ("chat_completions", "messages", "responses"):
            for streamed in (False, True):
                with self.subTest(protocol=protocol, streamed=streamed), backend(protocol, self.repair_calls(), streamed=streamed) as (url, captured):
                    report = entry.bench.run_case(self.adapter.case, self.options(url, protocol, stream=streamed),
                                                   case_adapter=self.adapter, confirm=lambda _: True)
                self.assertTrue(report["acceptance_passed"], report)
                self.assertTrue(report["verifier_intact"])
                self.assertEqual(len(captured), 3)
                self.assertTrue(all(row["path"] == "/v1/" + ("chat/completions" if protocol == "chat_completions" else protocol) for row in captured))
                self.assertNotIn("fixture-private-marker", json.dumps(report))

    def test_done_without_repair_cannot_pass_the_real_acceptance(self):
        approvals = []
        with backend("chat_completions", ["Done"]) as (url, captured):
            report = entry.bench.run_case(self.adapter.case, self.options(url, max_steps=1),
                                           case_adapter=self.adapter, confirm=lambda text: approvals.append(text) or True,
                                           post_check=entry.load_contract().post_check)
        self.assertFalse(report["acceptance_passed"], report)
        self.assertTrue(report["verifier_intact"])
        self.assertEqual(len(captured), 1)
        self.assertEqual(len(approvals), 2)
        self.assertEqual(report["approvals"]["requests"], 1)
        self.assertEqual(report["independent_post_check"], {
            "status": "failed", "collected": 74, "checks_passed": 20, "skipped": 0,
            "backends": {"stdlib": 10, "simplejson": 10}})

    def context_regression(self):
        # Reproduce the 2026-12-27 candidate from its edit, not an upstream patch.
        calls = self.repair_calls()
        edit = calls[1][2]
        edit["old"] = OLD + "\n"
        edit["new"] = '''
    def __reduce__(self):
        """Support pickling and copying while preserving JSON error metadata."""
        args = (self.msg, self.doc, self.pos)
        if getattr(self, "end", None) is not None:
            args = (*args, self.end)
        return self.__class__, args, self.__dict__
'''
        candidate = self.adapter.files[edit["path"]].replace(edit["old"].encode(), edit["new"].encode())
        self.assertEqual(hashlib.sha256(candidate).hexdigest(),
                         "ac37b4d4777fb6c1ff80f53ec21d56f09d5faa0cd6484965f749bd29890f13e3")
        return calls

    def test_serialization_can_pass_every_v2_check_while_losing_request_context(self):
        calls = self.context_regression()
        with backend("chat_completions", calls) as (url, captured):
            report = entry.bench.run_case(self.adapter.case, self.options(url, max_steps=3),
                                           case_adapter=self.adapter, confirm=lambda _: True,
                                           post_check=entry.load_contract().post_check)
        self.assertTrue(report["verifier_intact"])
        self.assertEqual(len(captured), 3)
        self.assertEqual(report["independent_post_check"], {
            "status": "failed", "collected": 74, "checks_passed": 66, "skipped": 0,
            "backends": {"stdlib": 29, "simplejson": 37}})
        self.assertFalse(report["acceptance_passed"])

    def test_approved_local_repair_of_serialization_candidate_restores_all_v3_checks(self):
        prompts = []
        edit = self.context_regression()[1][2]
        with entry.bench.disposable() as parent:
            workspace = parent / "workspace"
            entry.bench.suite.seed(workspace, self.adapter.files)
            argv, _, intact = self.adapter.bundle(parent, self.adapter.case)
            config = entry.Config(workspace, "offline", syntax_guard=True, timeout=60,
                                  max_output=65536, command_output_limit=65536)
            with closing(entry.Tools(config, lambda prompt: prompts.append(prompt) or intact())) as tools:
                self.assertTrue(tools.execute("edit_file", edit)["changed"])
                self.assertIn("base initializer", prompts[0].split("--- ")[0])
                self.assertTrue(tools.change_action("repair")["changed"])
                self.assertIn("+" + OLD.strip("\n"), prompts[1])
                expected = self.adapter.files[edit["path"]].replace(
                    edit["old"].encode(), (OLD + edit["new"]).encode())
                self.assertEqual((workspace / edit["path"]).read_bytes(), expected)
                result = entry.load_contract().post_check(tools.run(list(argv), timeout=60))
                self.assertTrue(intact())
                self.assertEqual(len(prompts), 3)
                self.assertEqual(result, {"status": "passed", "collected": 74, "checks_passed": 74, "skipped": 0,
                                          "backends": {"stdlib": 33, "simplejson": 41}})

    def test_three_argument_reconstruction_fails_all_eight_span_checks(self):
        # This implementation passed all 58 original checks but drops simplejson's end position.
        calls = self.repair_calls()
        partial = OLD + "\n    def __reduce__(self):\n        return self.__class__, (self.msg, self.doc, self.pos)\n"
        calls[1][2]["new"] = partial
        with backend("chat_completions", calls) as (url, captured):
            report = entry.bench.run_case(self.adapter.case, self.options(url, max_steps=3),
                                           case_adapter=self.adapter, confirm=lambda _: True,
                                           post_check=entry.load_contract().post_check)
        self.assertFalse(report["acceptance_passed"], report)
        self.assertTrue(report["verifier_intact"])
        self.assertEqual(len(captured), 3)
        self.assertEqual(report["independent_post_check"], {
            "status": "failed", "collected": 74, "checks_passed": 66, "skipped": 0,
            "backends": {"stdlib": 33, "simplejson": 33}})

    def test_last_stage_check_reaches_final_acceptance_and_independent_recheck(self):
        calls = [*self.repair_calls()[:-1], ("stage", "run_check", {"index": 1})]
        approvals = []
        with backend("chat_completions", calls) as (url, captured):
            report = entry.bench.run_case(self.adapter.case, self.options(url, max_steps=len(calls)),
                                           case_adapter=self.adapter, confirm=lambda text: approvals.append(text) or True,
                                           post_check=entry.load_contract().post_check)
        self.assertTrue(report["acceptance_passed"], report)
        self.assertEqual(len(captured), 3)
        self.assertEqual(len(approvals), 4)
        self.assertEqual(report["approvals"]["requests"], 3)
        self.assertEqual(report["independent_post_check"]["checks_passed"], 74)
        self.assertEqual(report["independent_post_check"]["skipped"], 0)

    def test_refused_actions_never_claim_acceptance(self):
        with backend("chat_completions", self.repair_calls()) as (url, _):
            report = entry.bench.run_case(self.adapter.case, self.options(url, max_steps=3),
                                           case_adapter=self.adapter, confirm=lambda _: False)
        self.assertFalse(report["acceptance_passed"], report)
        self.assertEqual(report["approvals"]["accepted"], 0)
        self.assertTrue(report["verifier_intact"])

    def test_pinned_mini_native_sdk_can_repair_the_same_task_with_its_own_loop(self):
        # Known upstream repair only as a mechanical integration fixture.
        script = "from pathlib import Path; p=Path('src/requests/exceptions.py'); s=p.read_text(); assert s.count(" + repr(OLD) + ")==1; p.write_text(s.replace(" + repr(OLD) + "," + repr(NEW) + "))"
        encoded = base64.b64encode(script.encode()).decode()
        patch_command = shlex.quote(sys.executable) + " -c " + shlex.quote("import base64; exec(base64.b64decode('" + encoded + "'))")
        commands = ["echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT", patch_command, "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"]
        calls = [("bash" + str(index), "bash", {"command": command}) for index, command in enumerate(commands)]
        with backend("chat_completions", calls) as (url, captured):
            report = entry.load_mini().run_case(self.adapter.case, self.options(url), case_adapter=self.adapter, confirm=lambda _: True,
                                               environment_lock=ROOT / "benchmarks/repositories/requests/uv.lock",
                                               post_check=entry.load_contract().post_check)
        self.assertTrue(report["acceptance_passed"], report)
        self.assertTrue(report["verifier_intact"])
        self.assertEqual(len(captured), 3)
        self.assertNotIn("fixture-private-marker", json.dumps(report))
        self.assertEqual(report["client_lock_sha256"], self.adapter.metadata["comparison_lock_sha256"])
        self.assertEqual(report["client_dependency_versions"]["mini-swe-agent"], "2.4.6")
        self.assertEqual(report["independent_post_check"], {
            "status": "passed", "collected": 74, "checks_passed": 74, "skipped": 0,
            "backends": {"stdlib": 33, "simplejson": 41}})
