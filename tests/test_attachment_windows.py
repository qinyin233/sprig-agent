"""Explicit source excerpts stay bounded even when hidden lines dwarf the request."""

from dataclasses import replace
import io
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

from sprig_agent import attachments, cli
from sprig_agent.attachment_windows import selected_text
from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.tools import Tools
from tests.test_attachment_snapshots import frames


MIB = 1024 * 1024


class WindowSnapshots(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.path = self.root / "build output.txt"
        self.config = Config(self.root, "fixture", max_context_bytes=32768)
        self.saved = []

    def agent(self, **kwargs):
        config = replace(self.config, **kwargs)
        tools = Tools(config, self.fail)
        self.addCleanup(tools.close)
        return Agent(config, None, tools, self.fail, self.saved.append)

    def test_line_range_and_tail_share_one_bounded_scan_of_a_large_file(self):
        size = 10 * MIB
        with self.path.open("wb") as file:
            file.write("头🙂\r\n".encode())
            for _ in range(9):
                file.write(b"x" * MIB)
            file.write("\nfirst\r\n末尾🙂\rfinal".encode())
        first = attachments.LineSelection(self.path.name, 1, 1)
        with self.assertRaisesRegex(ValueError, "8 MiB source scan"):
            self.agent().attach_files([first])
        agent = self.agent(attachment_scan_bytes=size)
        with patch.object(agent.tools, "_read_validated", side_effect=AssertionError("no whole-file buffer")):
            history, result = agent.attach_files([first, attachments.TailSelection(self.path.name, 2),
                                                  attachments.LineSelection(self.path.name, 3, 4),
                                                  attachments.TailSelection(self.path.name, 1)])
        output = frames(history)
        self.assertEqual([row["content"] for row in output], ["头🙂\r\n", "末尾🙂\rfinal", "first\r\n末尾🙂\r", "final"])
        self.assertEqual([row["lines"] for row in output], [[1, 1], [4, 5], [3, 4], [5, 5]])
        self.assertEqual(result["attached"][1], {"path": self.path.name, "lines": [4, 5], "tail": 2,
                                               "total_lines": 5, "bytes": len("末尾🙂\rfinal".encode())})
        self.assertNotIn("x" * 16, json.dumps(history))
        self.assertEqual(len(self.saved), 1)
        self.assertFalse(agent.tools.read_versions.snapshot())
        self.assertFalse(result["network_contacted"])

    def test_block_boundaries_preserve_real_line_endings_unicode_and_empty_files(self):
        rng = random.Random(1691)
        policy = self.agent().tools.policy
        for text in ("", "\r", "\r\n\n", "开🙂\n\n\r\r\n", "中\v\u2028\u2029末",
                     "".join(rng.choice(["a", "🙂", "\r", "\n", "\r\n", "\u0085"]) for _ in range(128))):
            lines = list(io.StringIO(text, newline=""))
            ranges = {(i, min(i + extra, len(lines))) for i in range(1, len(lines) + 1) for extra in (0, 2, 5)}
            tails = {1, 2, 3, 5, 2000}
            for span in (1, 2, 3, 4, 17, 65536):
                with self.subTest(span=span, length=len(text)):
                    raw = text.encode("utf-8")
                    blocks = (raw[pos:pos + span] for pos in range(0, len(raw), span))
                    parts, ends, total = selected_text(blocks, ranges, tails, policy=policy, secrets=(),
                                                      ready=lambda: None, limit=MIB, remaining=2 * MIB,
                                                      size_error="unexpected overflow")
                    self.assertEqual(total, len(lines))
                    self.assertEqual(parts, {pair: "".join(lines[pair[0] - 1:pair[1]]) for pair in ranges})
                    self.assertEqual(ends, {min(len(lines), n): "".join(lines[-n:]) for n in tails})

    def test_hidden_bytes_and_secrets_split_between_blocks_reject_entire_batch(self):
        secret = "local-fixture-" + "a" * 70 + "-end"
        agent = self.agent(api_key=secret)
        (self.root / "ok").write_bytes(b"first")
        for data, message in ((secret.encode(), "configured secret"), (b"sk-" + b"v" * 28, "credentials"),
                              (b"\0", "binary"), (b"\xf0\x80", "UTF-8")):
            with self.subTest(message=message):
                self.path.write_bytes(b" " * (65536 - 4) + data + b"\r\npublic only")
                with self.assertRaisesRegex(ValueError, message):
                    agent.attach_files(["ok", attachments.TailSelection(self.path.name, 1)])
        self.path.write_bytes(b"public only\n" + b"x" * 65536 + b"\xf0\x9f")
        with self.assertRaisesRegex(ValueError, "UTF-8"):
            agent.attach_files([attachments.LineSelection(self.path.name, 1, 1)])
        self.assertEqual(self.saved, [])
        self.assertFalse(agent.tools.read_versions.snapshot())

    def test_overlap_scanner_does_not_create_an_artificial_credential_boundary(self):
        self.path.write_bytes(b"x" * (65536 - 64) + b"sk-" + b"v" * 61 + b"\npublic")
        history, _ = self.agent().attach_files([attachments.TailSelection(self.path.name, 1)])
        self.assertEqual(frames(history)[0]["content"], "public")

    def test_tail_exact_cap_and_duplicates_are_charged_per_frame(self):
        agent = self.agent()
        one = attachments.TailSelection(self.path.name, 1)
        two = attachments.TailSelection(self.path.name, 2)
        self.path.write_bytes(b"outside\r\n" + b"x" * (MIB - 2) + b"\r\n")
        data, receipts = attachments.snapshots(agent.config, agent.tools, [one, one], lambda: None)
        self.assertEqual([len(frame["content"]) for frame in data], [MIB] * 2)
        self.assertEqual([row["bytes"] for row in receipts], [MIB] * 2)
        with self.assertRaisesRegex(ValueError, "batch byte limit"):
            agent.attach_files([one, one, one])
        with self.assertRaisesRegex(ValueError, "1 MiB"):
            agent.attach_files([two])
        self.path.write_bytes(b"previous\n" + b"x" * (MIB + 1))
        with self.assertRaisesRegex(ValueError, "1 MiB"):
            agent.attach_files([one])
        self.assertEqual(self.saved, [])

    def test_empty_and_short_files_have_honest_absolute_ranges(self):
        self.path.write_bytes(b"")
        agent = self.agent()
        some = attachments.TailSelection(self.path.name, 2000)
        history, result = agent.attach_files([some])
        self.assertEqual(frames(history)[0]["content"], "")
        self.assertEqual(result["attached"][0]["lines"], [])
        self.path.write_bytes(b"a\r\nb\r")
        history, result = agent.attach_files([some])
        self.assertEqual(frames(history)[0]["content"], "a\r\nb\r")
        self.assertEqual(result["attached"][0]["lines"], [1, 2])
        for count in (0, 2001, -2, True, 2.5, "1"):
            with self.assertRaises(ValueError):
                attachments.TailSelection(self.path.name, count)

    def test_cancel_at_first_scan_cannot_read_a_second_block_or_checkpoint(self):
        self.path.write_bytes(b"z" * 200000)
        agent = self.agent()
        scanned = []

        def guard(text, **kwargs):
            scanned.append(len(text))

        def cancel():
            if scanned:
                raise KeyboardInterrupt()

        with patch.object(agent.tools.policy, "check_text", guard), patch.object(agent, "_check_cancelled", cancel):
            with self.assertRaises(KeyboardInterrupt):
                agent.attach_files([attachments.TailSelection(self.path.name, 5)])
        self.assertEqual(scanned, [65536])
        self.assertEqual(self.saved, [])

    def test_second_file_can_invalidate_earlier_selection(self):
        (self.root / "other").write_bytes(b"end")
        for revoke, message in ((False, "changed"), (True, "excluded")):
            with self.subTest(revoke=revoke):
                self.path.write_bytes(b"public\nlast")
                agent = self.agent()
                original = agent.tools._parts
                touched = []

                def parts(path):
                    if path == "other" and not touched:
                        touched.append(True)
                        if revoke:
                            (self.root / ".sprigignore").write_text(self.path.name + "\n", encoding="utf-8")
                        else:
                            self.path.write_bytes(b"replacement with different length")
                    return original(path)

                with patch.object(agent.tools, "_parts", parts), self.assertRaisesRegex(ValueError, message):
                    agent.attach_files([attachments.TailSelection(self.path.name, 1), "other"])
                self.assertEqual(self.saved, [])
                self.assertFalse(agent.tools.read_versions.snapshot())

    def test_line_chat_adds_explicit_ranges_and_tails_without_network_or_path_guessing(self):
        self.path.write_bytes(b"skip\r\nmiddle\nlast")
        (self.root / "--tail 3").write_bytes(b"literal")
        agent = self.agent()
        output = []
        inputs = ["/add --tail 1 " + self.path.name, "/add --lines 2 2 " + self.path.name, "/add -- --tail 3", "/exit"]
        with patch("builtins.input", side_effect=inputs):
            status = cli.chat(agent, None, [], output.append, autostart=False)
        self.assertEqual(status, 0)
        self.assertEqual([frame["content"] for frame in frames(self.saved[-1])], ["last", "middle\n", "literal"])
        self.assertNotIn("skip", "\n".join(output))
        self.assertFalse(agent.tools.read_versions.snapshot())
