"""Real, permission-bound rendering of selected pages with an ephemeral worker."""
import base64
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import importlib.metadata
import io
import json
import os
from pathlib import Path
import struct
import time
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from sprig_agent import cli, pdf_pages
from sprig_agent.context import request_body
from sprig_agent.pdf_inputs import PDF_KEY, PdfSelection, parse_pdf_command
from sprig_agent.provider import Provider, ProviderError
from tests.test_image_inputs import native_images
from tests.test_pdf_inputs import DocumentFixture, documents, sample_pdf
from tests.test_mcp_stdio import wire
from tests.test_native_protocols import backend
from tests.test_tui import response, call
from tests.test_generation_options import envelope


class RendererLimitTests(unittest.TestCase):
    def setUp(self):
        # Exercise the actual child code without changing this process's limits.
        namespace = {"os": os, "struct": struct}
        exec(pdf_pages._POSIX_LIMITS, namespace)
        self.apply = namespace["apply_limits"]
        self.resource = Mock(RLIMIT_CORE=1, RLIMIT_DATA=2, RLIMIT_AS=5, RLIM_INFINITY=-1)
        self.resource.getrlimit.return_value = (-1, -1)

    def test_darwin_limits_growth_above_existing_mappings_and_respects_lower_limits(self):
        virtual, resident = 400 * 1024**3, 24 * 1024**2
        budget = pdf_pages.MEMORY_LIMIT

        def task_info(pid, flavor, arg, buffer, size):
            self.assertEqual((pid, flavor, arg, size), (os.getpid(), 4, 0, 96))
            struct.pack_into("=QQ", buffer, 0, virtual, resident)
            return size

        with patch("ctypes.CDLL") as library:
            library.return_value.proc_pidinfo.side_effect = task_info
            self.apply(self.resource, "darwin", budget)
            cap = virtual + budget - resident
            self.resource.setrlimit.assert_called_with(2, (cap, cap))
            self.resource.setrlimit.assert_any_call(1, (0, 0))
            self.resource.getrlimit.return_value = (virtual + 4096, virtual + 8192)
            self.apply(self.resource, "darwin", budget)
            self.resource.setrlimit.assert_called_with(2, (virtual + 4096, virtual + 4096))

    def test_bad_task_info_aborts_and_other_posix_processes_keep_absolute_limit(self):
        budget = pdf_pages.MEMORY_LIMIT
        with patch("ctypes.CDLL") as library:
            for count, virtual, resident in ((95, 2048, 1024), (96, 1, 2), (96, 2, 0), (96, budget, budget)):
                def task_info(pid, flavor, arg, buffer, size):
                    struct.pack_into("=QQ", buffer, 0, virtual, resident)
                    return count
                library.return_value.proc_pidinfo.side_effect = task_info
                with self.subTest(count=count, resident=resident), self.assertRaises(ValueError):
                    self.apply(self.resource, "darwin", budget)
            self.resource.getrlimit.assert_not_called()
            library.reset_mock()
            self.apply(self.resource, "linux", budget)
            library.assert_not_called()
            self.resource.setrlimit.assert_called_with(5, (budget, budget))


class PdfPageTests(DocumentFixture):
    def setUp(self):
        super().setUp()
        self.selection = PdfSelection(self.file.name, (2, 3))

    def test_renderer_process_does_not_inherit_the_workspace_or_credentials(self):
        self.provider.complete.side_effect = [response()]
        with patch.dict(os.environ, {"SPRIG_TEST_DO_NOT_COPY": "credential-canary"}), \
                patch.object(pdf_pages, "Process", wraps=pdf_pages.Process) as process:
            config = replace(self.config, inherit_env=True, command_env=(("EXTRA", "protected-value"),))
            self.run_doc(self.agent(config))
        process.assert_called_once()
        argv, directory, env = process.call_args.args
        self.assertNotIn(str(self.root), json.dumps([argv, env]))
        self.assertNotIn(self.file.name, json.dumps(argv, ensure_ascii=False))
        self.assertTrue(set(("-I", "-B", "-S", "-c")) <= set(argv))
        self.assertFalse({"OPENAI_API_KEY", "AGNES_API_KEY", "SPRIG_TEST_DO_NOT_COPY", "EXTRA", "PYTHONPATH"} & env.keys())
        self.assertFalse(Path(directory).exists())
        self.assertEqual(process.call_args.kwargs["windows_job_memory"], 512*1024**2)

    def test_renderer_presence_and_revision_are_checked_before_launch(self):
        missing = importlib.metadata.PackageNotFoundError("pypdfium2")
        with patch("sprig_agent.pdf_pages.importlib.metadata.distribution", side_effect=missing), \
                patch.object(pdf_pages, "Process", side_effect=self.fail), self.assertRaisesRegex(ValueError, "pdf extra"):
            self.run_doc(self.agent())
        self.assertFalse(self.prompts)
        with patch.object(pdf_pages, "_libraries", side_effect=[((), "one"), ((), "two")]), \
                patch.object(pdf_pages, "Process", side_effect=self.fail), self.assertRaisesRegex(ValueError, "changed"):
            self.run_doc(self.agent())
        self.assertEqual(len(self.prompts), 1)

    def test_selected_page_budget_and_protected_source_fail_before_transfer(self):
        self.file.write_bytes(sample_pdf(b"x" * (8 * 1024 * 1024)))
        with self.assertRaisesRegex(ValueError, "limit"):
            self.run_doc(self.agent())
        self.file.write_bytes(sample_pdf(b"dummy-credential"))
        with self.assertRaisesRegex(ValueError, "secret"):
            self.run_doc(self.agent())
        self.assertEqual(self.prompts, [])
        self.file.write_bytes(self.src)
        with self.assertRaises(ProviderError):
            self.run_doc(self.agent(replace(self.config, max_context_bytes=4096)))
        self.assertEqual(len(self.prompts), 1)
        self.assertFalse(self.history)

    def test_timeout_malformed_pages_or_child_stderr_never_include_private_output(self):
        child = Mock()
        with self.assertRaisesRegex(ValueError, "time limit"):
            pdf_pages._exchange(child, b"x", time.monotonic() - 1, lambda: None)
        child.read.side_effect = [None, b"do not display file contents"]
        with self.assertRaisesRegex(ValueError, "renderer") as raised, patch.object(pdf_pages, "Process", return_value=child):
            self.run_doc(self.agent())
        self.assertNotIn("do not display", str(raised.exception))
        child.close.assert_called_once()
        for value in (b"", b"short", struct.pack(">I", 9) + b"text", struct.pack(">I", 1024**2+1)):
            with self.assertRaises(ValueError):
                pdf_pages._collect(value, 1, 1, lambda: None)

    def test_cli_rejects_ambiguous_transfer_and_uses_only_single_requested_page(self):
        env = {key: value for key, value in os.environ.items()
               if not key.upper().startswith("SPRIG_") and key.upper() not in {"OPENAI_API_KEY", "AGNES_API_KEY"}}
        captured, output = [], io.StringIO()
        with backend("chat_completions", [envelope(response())], captured) as url, \
                patch.dict(os.environ, env, clear=True), redirect_stdout(output), redirect_stderr(output), \
                patch.object(cli, "approve", return_value=True) as approve:
            args = ["--no-config", "--cli", "describe", "--model", "local", "--proxy", "direct", "--base-url", url,
                    "--workdir", str(self.root), "--pdf-pages", self.file.name, "3", "3"]
            self.assertNotEqual(cli.main(args + ["--pdf", self.file.name]), 0)
            approve.assert_not_called()
            self.assertEqual(cli.main(args), 0, output.getvalue())
        self.assertEqual(approve.call_count, 2)
        self.assertEqual(len(native_images(captured[0]["body"])), 1)
        self.assertNotIn("JVBERi0", output.getvalue())
        self.assertNotIn("iVBOR", output.getvalue())

    def test_real_worker_sends_only_selected_pixels_and_no_source_for_three_protocols(self):
        for protocol in ("chat_completions", "responses", "messages"):
            captured = []
            reply = envelope(response()) if protocol == "chat_completions" else wire(protocol, response())
            with self.subTest(protocol=protocol), backend(protocol, [reply], captured) as url:
                config = replace(self.config, wire_api=protocol, base_url=url, proxy="direct", stream=False)
                agent = self.agent(config, Provider(config))
                history, complete = self.run_doc(agent)
                self.assertTrue(complete)
                self.assertIsNone(agent._context_pdf)
                body = captured[0]["body"]
                self.assertNotIn("JVBERi0", json.dumps(body))
                self.assertEqual(documents(body), [])
                self.assertNotIn(self.file.name, json.dumps(body, ensure_ascii=False))
                pages = native_images(body)
                self.assertEqual(len(pages), 2)
                for page, color in zip(pages, [(0, 255, 0), (0, 0, 255)]):
                    with Image.open(io.BytesIO(page)) as raster:
                        self.assertEqual(raster.mode, "RGB")
                        self.assertEqual(raster.getpixel((10, 10)), color)
                        self.assertEqual(raster.info, {})
                    self.assertNotIn(base64.b64encode(page).decode(), json.dumps([self.prompts, self.history, history]))
        self.assertEqual(len(self.prompts), 6)
        for review, upload in zip(self.prompts[::2], self.prompts[1::2]):
            self.assertIn("RUN", review)
            self.assertIn("pypdfium2", review)
            self.assertIn("2-3", review)
            self.assertIn("NOT SANDBOXED", review)
            self.assertIn("SEND", upload)
            self.assertIn("page 2", upload)
            self.assertIn("page 3", upload)
            self.assertNotIn("ENTIRE PDF", upload)

    def test_one_selected_page_large_source_only_sent_on_first_turn(self):
        self.file.write_bytes(sample_pdf(b"x" * 1100000))
        self.selection = PdfSelection(self.file.name, (1, 1))
        self.provider.complete.side_effect = [call("list", "list_files", {}), response()]
        agent = self.agent()
        self.run_doc(agent)
        first, second = self.provider.complete.call_args_list
        self.assertEqual(len(native_images(json.loads(request_body(self.config, *first.args)))), 1)
        self.assertEqual(len(native_images(json.loads(request_body(self.config, *second.args)))), 0)
        document = next(row[PDF_KEY] for row in first.args[0] if PDF_KEY in row)
        self.assertIsNone(document.data)
        self.assertNotIn("PRIVATE_DOCUMENT_METADATA", repr(document))
        self.assertEqual(len(self.prompts), 2)

    def test_validation_and_closing_the_range_at_page_four(self):
        self.assertEqual(parse_pdf_command("/pdf --pages 2 3 说明 v1.pdf -- what"), (self.selection, "what"))
        self.assertEqual(PdfSelection("x.pdf", (21, 24)).pages, (21, 24))
        for pages in ((-1, 1), (True, 2), (1, 5), (5, 4), [], (), [1, 2], (10**12, 10**12)):
            with self.subTest(pages=pages), self.assertRaises(ValueError):
                PdfSelection("x.pdf", pages)
        self.assertEqual(parse_pdf_command("/pdf --pages 1 2 3 file.pdf -- x")[0], PdfSelection("3 file.pdf", (1, 2)))
        for value in ("", "a b", "1", "1 9", "1.0 3", "1 -3", "0 1", "四 五"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_pdf_command(f"/pdf --pages {value} file.pdf -- look")

    def test_no_launch_without_command_permission(self):
        for config in (replace(self.config, read_only=True), replace(self.config, disabled_tools=("run",)),
                       replace(self.config, command_sandbox="bubblewrap")):
            with self.subTest(mode=config.command_sandbox), patch("sprig_agent.pdf_pages.Process", side_effect=self.fail), \
                    self.assertRaises(ValueError):
                self.run_doc(self.agent(config))
        self.assertFalse(self.prompts)
        self.assertFalse(self.history)

    def test_denial_or_change_in_either_approval_does_not_send(self):
        for fail_at in (1, 2):
            for action in ("deny", "change"):
                seen = []

                def approve(description):
                    seen.append(description)
                    if len(seen) == fail_at:
                        if action == "deny":
                            return False
                        self.file.write_bytes(sample_pdf(b"changed"))
                    return True

                self.file.write_bytes(self.src)
                with self.subTest(stage=fail_at, action=action), self.assertRaises(ValueError):
                    self.run_doc(self.agent(approve=approve))
                self.assertEqual(len(seen), fail_at)
        self.assertFalse(self.history)
        self.provider.complete.assert_not_called()

    def test_malformed_and_out_of_range_never_fall_back_to_whole_document(self):
        for content in (self.src, b"%PDF-1.4\ninvalid\n%%EOF\n"):
            self.file.write_bytes(content)
            self.selection = PdfSelection(self.file.name, (3, 4))
            with self.assertRaises(ValueError):
                self.run_doc(self.agent())
        self.assertEqual(len(self.prompts), 2)
        self.assertFalse(self.history)
        self.provider.complete.assert_not_called()

    def test_synthetic_oversized_worker_output_is_discarded_and_worker_closed(self):
        process = Mock()
        process.read.return_value = b"x" * 2200000
        with patch("sprig_agent.pdf_pages.Process", return_value=process), self.assertRaisesRegex(ValueError, "limit"):
            self.run_doc(self.agent())
        process.close.assert_called_once()
        self.assertEqual(len(self.prompts), 1)
        self.assertFalse(self.history)

    def test_cancelled_worker_never_authorizes_upload(self):
        child = Mock()
        child.read.side_effect = KeyboardInterrupt
        with patch("sprig_agent.pdf_pages.Process", return_value=child), self.assertRaises(KeyboardInterrupt):
            self.run_doc(self.agent())
        child.close.assert_called_once()
        self.assertEqual(len(self.prompts), 1)
        self.assertFalse(self.history)

    def test_process_limit_failure_aborts_before_upload(self):
        child = Mock()
        child.read.return_value = b""
        child.write.return_value = 0
        child.poll.return_value = 8
        with patch.object(pdf_pages, "Process", return_value=child), self.assertRaisesRegex(ValueError, "process limits"):
            self.run_doc(self.agent())
        child.close.assert_called_once()
        self.assertEqual(len(self.prompts), 1)
        self.provider.complete.assert_not_called()
        self.assertFalse(self.history)
