"""One-off document consent, protocol bytes and isolation from saved sessions."""
import base64
from contextlib import redirect_stderr, redirect_stdout
import copy
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from sprig_agent import cli
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.context import request_body
from sprig_agent.pdf_inputs import PDF_KEY, PdfSelection, parse_pdf_command
from sprig_agent.provider import Provider, ProviderError
from sprig_agent.session import SessionError, validate_history
from sprig_agent.tools import Tools
from tests.test_attachment_snapshots import chat_stream
from tests.test_generation_options import envelope
from tests.test_mcp_stdio import wire
from tests.test_native_protocols import backend
from tests.test_provider_retry import transient
from tests.test_tui import call, response


def sample_pdf(comment=b"PRIVATE_DOCUMENT_METADATA"):
    """Three solid-color pages, no font or runtime dependencies."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [3 0 R 5 0 R 7 0 R] /Count 3 >>"]
    for i, color in enumerate((b"1 0 0", b"0 1 0", b"0 0 1")):
        body = color + b" rg 0 0 60 40 re f\n"
        objects.extend([b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 60 40] /Resources << >> /Contents %d 0 R >>"
                        % (4 + 2*i), b"<< /Length %d >>\nstream\n" % len(body) + body + b"endstream"])
    data = b"%PDF-1.7\n%" + comment + b"\n"
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += b"%d 0 obj\n" % number + obj + b"\nendobj\n"
    trailer = b"xref\n0 9\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % i for i in offsets)
    return data + trailer + b"trailer\n<< /Size 9 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % len(data)


def documents(value):
    if isinstance(value, list):
        return [block for child in value for block in documents(child)]
    if not isinstance(value, dict):
        return []
    if value.get("type") in ("document", "input_file", "file"):
        return [value]
    return [block for child in value.values() for block in documents(child)]


class DocumentFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = Config(self.root, "fixture", api_key="dummy-credential", max_output=2048, max_context_bytes=131072)
        self.file = self.root / "说明 v1.pdf"
        self.src = sample_pdf()
        self.file.write_bytes(self.src)
        self.selection = PdfSelection(self.file.name)
        self.provider = Mock()
        self.provider.complete.side_effect = AssertionError("unexpected model request")
        self.history, self.events, self.prompts = [], [], []

    def agent(self, config=None, provider=None, approve=None, **options):
        config = config or self.config
        tools = Tools(config, approve or (lambda text: self.prompts.append(text) or True))
        self.addCleanup(tools.close)
        return Agent(config, provider or self.provider, tools, self.events.append,
                     checkpoint=lambda rows: self.history.append(copy.deepcopy(rows)), **options)

    def run_doc(self, agent):
        return agent.run("Describe the colors", context_files=[self.selection])


class PdfInputTests(DocumentFixture):
    def test_retryable_http_error_cannot_replay_consent(self):
        config = replace(self.config, retry_attempts=5)
        provider = Provider(config)
        provider.opener = Mock(open=Mock(side_effect=transient()))
        agent = self.agent(config, provider)
        with self.assertRaises(ProviderError), patch.object(provider, "_wait_retry", side_effect=self.fail):
            self.run_doc(agent)
        provider.opener.open.assert_called_once()
        self.assertFalse(agent.retry_steps)
        self.assertIsNone(agent._context_pdf)

    def test_policy_changes_after_checkpoint_cancel_outgoing_transfer(self):
        def revoke():
            (self.root / ".sprigignore").write_text("*.pdf\n")

        with self.assertRaisesRegex(ValueError, "excluded"):
            self.run_doc(self.agent(on_request_ready=revoke))
        self.provider.complete.assert_not_called()
        self.assertNotIn(PDF_KEY, json.dumps(self.history))

    def test_cancel_during_approval_does_not_submit_or_save_the_question(self):
        def decline(_):
            raise KeyboardInterrupt

        agent = self.agent(approve=decline)
        with self.assertRaises(KeyboardInterrupt):
            self.run_doc(agent)
        self.provider.complete.assert_not_called()
        self.assertEqual(self.history, [])
        self.assertIsNone(agent._context_pdf)

    def test_renamed_pdf_is_never_an_implicit_snapshot_even_as_utf8(self):
        from sprig_agent.attachments import LineSelection, TailSelection
        (self.root / "renamed").write_bytes(self.src)
        for item in ("renamed", LineSelection("renamed", 1, 2), TailSelection("renamed", 1)):
            with self.subTest(path=item), self.assertRaisesRegex(ValueError, "PDF"):
                self.agent().attach_files([item])
        self.assertEqual(self.prompts, [])

    def test_model_tools_cannot_recover_plain_ascii_pdf_through_text_fallback(self):
        (self.root / "renamed.txt").write_bytes(self.src)
        agent = self.agent(replace(self.config, max_output=256))
        for arguments in ({}, {"cursor": "start"}, {"offset": 1, "limit": 2}, {"ranges": [[1, 2]]}):
            with self.subTest(arguments=arguments):
                result = agent.tools.execute("read_file", {"path": "renamed.txt", **arguments})
                self.assertIn("error", result)
                self.assertNotIn("PRIVATE_DOCUMENT_METADATA", json.dumps(result))
        result = agent.tools.execute("grep", {"pattern": "DOCUMENT_METADATA"})
        self.assertNotIn("PRIVATE_DOCUMENT_METADATA", json.dumps(result))
        self.assertEqual(self.prompts, [])

    def test_path_privacy_is_enforced_even_for_pdf(self):
        excluded = replace(self.config, excluded_paths=("*.pdf",))
        with self.assertRaisesRegex(ValueError, "excluded"):
            self.run_doc(self.agent(excluded))
        for path in ("../outside.pdf", "/unsafe.pdf", ".git/unsafe.pdf", "a\\b.pdf"):
            with self.assertRaises(ValueError):
                self.agent().run("read", context_files=[PdfSelection(path)])
        self.assertEqual(self.prompts, [])

    def test_limits_and_secrets_include_the_source_and_wire_encoding(self):
        encoded = base64.b64encode(self.src).decode("ascii")
        for config in (replace(self.config, attachment_scan_bytes=len(self.src) - 1),
                       replace(self.config, secret_values=(encoded[90:120],))):
            with self.assertRaises(ValueError):
                self.run_doc(self.agent(config))
        for comment in (b"sk-" + b"x"*25, "dummy-credential".encode("utf-16-be")):
            self.file.write_bytes(sample_pdf(comment))
            with self.assertRaises(ValueError):
                self.run_doc(self.agent())
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.history, [])

    def test_explicit_user_upload_respects_read_only_tool_filter_and_maximum_file_size(self):
        config = replace(self.config, read_only=True, max_context_bytes=2 * 1024 * 1024, stable_prefix=True)
        padding = 1024 * 1024 - len(sample_pdf(b"x" * 1048000))
        data = sample_pdf(b"x" * (1048000 + padding))
        self.assertEqual(len(data), 1048576)
        self.file.write_bytes(data)
        self.provider.complete.side_effect = [response()]
        self.run_doc(self.agent(config))
        args = self.provider.complete.call_args.args
        body = request_body(config, *args)
        self.assertGreater(len(body), 1398100)
        self.assertLessEqual(len(body), config.max_context_bytes)
        self.assertEqual(len(documents(json.loads(body))), 1)
        self.assertFalse({"edit_file", "run", "edit_lines"} & {spec["function"]["name"] for spec in args[1]})
        self.assertEqual(len(self.prompts), 1)

    def test_cli_and_chat_take_pdf_only_with_explicit_confirmation(self):
        for mode in ("--cli", "--chat", "/pdf"):
            captured, output = [], io.StringIO()
            env = {name: value for name, value in os.environ.items()
                   if not name.upper().startswith("SPRIG_") and name.upper() not in {"OPENAI_API_KEY", "AGNES_API_KEY"}}
            args = ["--chat"] if mode == "/pdf" else [mode, "--pdf", self.file.name, "describe"]
            commands = ([f"/pdf {self.file.name} -- describe"] if mode == "/pdf" else []) + ["/exit"]
            with self.subTest(mode=mode), backend("chat_completions", [envelope(response())], captured) as url, \
                    patch.dict(os.environ, env, clear=True), redirect_stdout(output), redirect_stderr(output), \
                    patch("sys.stdin.isatty", return_value=True), \
                    patch("builtins.input", side_effect=commands), patch.object(cli, "approve", return_value=True) as approve:
                status = cli.main(["--no-config", "--model", "local", "--proxy", "direct", "--base-url", url,
                                   "--workdir", str(self.root), *args])
                self.assertEqual(status, 0, output.getvalue())
                approve.assert_called_once()
                self.assertIn("PDF", approve.call_args.args[0])
                self.assertEqual(len(documents(captured[0]["body"])), 1)
                self.assertNotIn("JVBERi0", output.getvalue())

    def test_no_stdin_no_pdf_transfer(self):
        with patch("sys.stdin.isatty", return_value=False), redirect_stdout(io.StringIO()), \
                redirect_stderr(io.StringIO()), patch.object(Provider, "complete", side_effect=self.fail):
            self.assertNotEqual(cli.main(["--no-config", "--cli", "--model", "fixture", "--base-url", "http://localhost/v1",
                                         "--workdir", str(self.root), "--pdf", self.file.name, "look"]), 0)

    def test_first_request_only_all_three_protocols_both_transports(self):
        data = base64.b64encode(self.src).decode()
        uri = "data:application/pdf;base64," + data
        expected = {
            "chat_completions": {"type": "file", "file": {"filename": "document.pdf", "file_data": uri}},
            "responses": {"type": "input_file", "filename": "document.pdf", "file_data": uri},
            "messages": {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": data}},
        }
        for protocol in expected:
            for stream in (True, False):
                with self.subTest(protocol=protocol, stream=stream):
                    captured, deltas = [], []
                    reply = (chat_stream() if stream else envelope(response())) if protocol == "chat_completions" else wire(protocol, response())
                    with backend(protocol, [reply], captured, stream=stream and protocol != "chat_completions") as url:
                        config = replace(self.config, wire_api=protocol, base_url=url, proxy="direct", stream=stream)
                        agent = self.agent(config, Provider(config), emit_delta=deltas.append)
                        history, complete = self.run_doc(agent)
                    self.assertTrue(complete)
                    self.assertEqual(len(captured), 1)
                    self.assertEqual(documents(captured[0]["body"]), [expected[protocol]])
                    self.assertLessEqual(captured[0]["bytes"], config.max_context_bytes)
                    serialized = json.dumps(captured[0]["body"], ensure_ascii=False)
                    self.assertNotIn(PDF_KEY, serialized)
                    self.assertNotIn(self.file.name, serialized)
                    self.assertTrue(validate_history(history))
                    self.assertNotIn(data, json.dumps([history, self.history, self.events, deltas, self.prompts]))
                    self.assertIsNone(agent._context_pdf)
                    self.assertEqual(bool(deltas), stream)
        self.assertEqual(len(self.prompts), 6)
        for prompt in self.prompts:
            self.assertIn(hashlib.sha256(self.src).hexdigest(), prompt)
            self.assertIn(str(len(self.src)), prompt)
            self.assertIn("hidden", prompt)
            self.assertIn("127.0.0.1", prompt)

    def test_tool_step_and_new_user_turn_never_resend_document(self):
        self.provider.complete.side_effect = [call("one", "list_files", {}), response(), response()]
        agent = self.agent()
        history, _ = self.run_doc(agent)
        agent.run("Follow up", history)
        rows = [arg.args[0] for arg in self.provider.complete.call_args_list]
        self.assertEqual([len(documents(json.loads(request_body(self.config, item, [])))) for item in rows], [1, 0, 0])
        with self.assertRaises(SessionError):
            validate_history(rows[0])
        self.assertEqual(len(self.prompts), 1)

    def test_explicit_command_and_file_picker_are_separate(self):
        self.assertEqual(parse_pdf_command("/pdf 说明 v1.pdf -- Review this"), (self.selection, "Review this"))
        for text in ("/pdf", "/pdf a.pdf", "/pdf a.pdf -- ", "/pdf -- a.pdf -- look",
                     "/pdf a.pdf\n-- look", "/pdf a.pdf -- look\n/continue"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_pdf_command(text)
        for path in (self.file.name, self.selection):
            with self.assertRaises(ValueError):
                self.agent().attach_files([path])
        with self.assertRaises(ValueError):
            self.agent().run("look", context_files=[self.file.name])
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.history, [])

    def test_denial_and_revocation_leave_history_unchanged(self):
        def mutate(_):
            self.file.write_bytes(sample_pdf(b"newer"))
            return True

        def exclude(_):
            (self.root / ".sprigignore").write_text("*.pdf\n")
            return True

        for approval in (lambda _: False, lambda _: 1, mutate, exclude):
            with self.subTest(approval=approval), self.assertRaises(ValueError):
                self.run_doc(self.agent(approve=approval))
        self.assertEqual(self.history, [])
        self.provider.complete.assert_not_called()

    def test_truncated_encrypted_secret_and_oversized_documents_fail_closed(self):
        for value in (b"text", b"%PDF-1.4\n", b"prefix"+self.src, self.src+b"sneak", sample_pdf(b"/Encrypt 8 0 R"),
                      sample_pdf(b"dummy-credential"), sample_pdf(b"x" * 1048576)):
            self.file.write_bytes(value)
            with self.subTest(size=len(value)), self.assertRaises(ValueError):
                self.run_doc(self.agent())
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.history, [])

    def test_request_wire_budget_accounts_for_uri_and_envelope_before_approval(self):
        self.file.write_bytes(sample_pdf(b"x" * 108000))
        with self.assertRaises(ProviderError) as caught:
            self.run_doc(self.agent())
        self.assertEqual(caught.exception.code, "request_budget")
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.history, [])

    def test_history_marker_injection_fails_in_session_and_on_wire(self):
        row = {"role": "user", "content": "document", PDF_KEY: base64.b64encode(self.src).decode()}
        history = [{"role": "system", "content": "test"}, row]
        with self.assertRaises(SessionError):
            validate_history(history)
        for protocol in ("chat_completions", "messages", "responses"):
            with self.assertRaises(ValueError):
                request_body(replace(self.config, wire_api=protocol), history, [])

    def test_reject_missing_question_batch_resume_and_disabled_read_tool(self):
        for args in ((None, [self.selection]), ("what", [self.selection, self.file.name]), ("what", [self.selection] * 2)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.agent().run(args[0], context_files=args[1])
        with self.assertRaises(ValueError):
            self.run_doc(self.agent(replace(self.config, disabled_tools=("read_file",))))
        self.assertEqual(self.prompts, [])
        self.assertEqual(self.history, [])
