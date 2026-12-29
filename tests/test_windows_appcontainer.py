"""Windows AppContainer integration. Use only freshly created input and private sibling files."""
from contextlib import ExitStack
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


@unittest.skipUnless(os.name == "nt", "Windows AppContainer")
class AppContainerLaunchTests(unittest.TestCase):
    def setUp(self):
        from sprig_agent import windows_appcontainer as ac, windows
        self.ac = ac
        self.win = windows
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.base = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.work = self.base / "work"
        self.box = stack.enter_context(ac.profile())
        self.box.directory(self.work)
        self.env = ac.environment()
        (self.work / "sample.txt").write_bytes(b"allowed\n")
        (self.base / "other.txt").write_bytes(b"private\n")

    def command(self, script, *, seconds=12, cap=1024):
        return self.win.run_command([self.env["COMSPEC"], "/d", "/c", script], self.work, self.env,
                                    seconds, cap, container=self.box)

    def test_native_process_has_no_capabilities_and_reads_only_the_granted_fixture(self):
        read = self.command("type sample.txt")
        self.assertEqual((read["returncode"], read["output"].strip()), (0, "allowed"))
        for script in (r"type ..\other.txt", "echo modified > sample.txt", "echo modified > another.txt"):
            with self.subTest(script=script):
                result = self.command(script)
                self.assertNotEqual(result["returncode"], 0)
                self.assertNotIn("private", result["output"])
        self.assertEqual((self.work / "sample.txt").read_bytes(), b"allowed\n")
        self.assertFalse((self.work / "another.txt").exists())

    def test_token_verification_is_mandatory_before_untrusted_code(self):
        with patch.object(self.ac, "verify", side_effect=ValueError("different token")) as check:
            with self.assertRaisesRegex(ValueError, "different token"):
                self.command("echo should never start")
            check.assert_called_once()

    def test_cancel_at_verification_stops_the_suspended_child(self):
        import threading
        cancel = threading.Event()
        verify = self.ac.verify

        def revoke(*args):
            verify(*args)
            cancel.set()

        with patch.object(self.ac, "verify", side_effect=revoke), self.assertRaises(KeyboardInterrupt):
            self.win.run_command([self.env["COMSPEC"], "/d", "/c", "echo cancelled"], self.work,
                                 self.env, 8, 256, cancel, self.fail, container=self.box)

    def test_grant_cannot_modify_existing_acl_or_be_reused_after_cleanup(self):
        with self.ac.profile() as other:
            with self.assertRaises(FileExistsError):
                other.directory(self.work)
        with self.assertRaisesRegex(ValueError, "closed"):
            self.win.run_command([self.env["COMSPEC"], "/d", "/c", "echo not started"], self.work,
                                 self.env, 8, 256, container=other)

    def test_no_fallback_on_failed_attributes_and_no_unattended_shell_dispatch(self):
        with patch.object(self.ac.Container, "attributes", side_effect=ValueError("unavailable")):
            with self.assertRaisesRegex(ValueError, "unavailable"):
                self.command("echo must not launch")
        with self.assertRaises(ValueError):
            self.win.run_command(["cmd.exe", "/d", "/c", "echo denied"], self.work, self.env, 10, 1024,
                                 container=self.box)

    def test_process_tree_and_output_limits_still_apply(self):
        self.assertTrue(self.command("for /L %i in (1,1,800) do @echo line", cap=27)["output_limited"])
        # Exercise just the deadline. Redirecting VER to NUL also depends on
        # the container being able to open a device on this Windows image.
        timed = self.command("for /L %i in (1,1,200000000) do @set SPRIG_FIXTURE=%i", seconds=0.2)
        self.assertEqual(timed["output"], "")
        self.assertFalse(timed["output_limited"])
        self.assertTrue(timed["timed_out"])
        result = self.command("cmd.exe /d /c type sample.txt")
        self.assertEqual((result["returncode"], result["output"].strip()), (0, "allowed"))
        self.assertNotEqual(self.command(r"cmd.exe /d /c type ..\other.txt")["returncode"], 0)

    def test_distinct_invocations_cannot_access_the_first_explicit_grant(self):
        with self.ac.profile() as other:
            self.assertNotEqual(other.sid_text, self.box.sid_text)
            peer = self.base / "peer"
            other.directory(peer)
            result = self.win.run_command([self.env["COMSPEC"], "/d", "/c", r"type ..\work\sample.txt"],
                                          peer, self.env, 12, 1024, container=other)
            self.assertNotEqual(result["returncode"], 0)
            self.assertNotIn("allowed", result["output"])

    def test_cleanup_never_targets_an_existing_profile(self):
        with patch.object(self.ac, "create_profile", return_value=-1), patch.object(self.ac, "delete_profile") as remove:
            with self.assertRaises(OSError), self.ac.profile():
                self.fail("A failed profile creation must not be used.")
            remove.assert_not_called()

    def test_cleanup_failure_is_visible_and_cannot_turn_into_success(self):
        # Call the actual API once and only simulate the error returned to the caller.
        real = self.ac.delete_profile
        cleaned = []

        def simulated(name):
            if not cleaned:
                self.assertEqual(real(name), 0)
                cleaned.append(name)
            self.assertEqual(cleaned[0], name)
            return -1

        with patch.object(self.ac, "delete_profile", side_effect=simulated):
            with self.assertRaisesRegex(OSError, "profile cleanup"):
                with self.ac.profile():
                    pass
