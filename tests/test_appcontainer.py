"""Policy, snapshot and native command coverage for opt-in Windows checks."""
from contextlib import closing
from dataclasses import replace
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from sprig_agent.agent import Agent
from sprig_agent.config import Config
from sprig_agent.filesystem import Directory
from sprig_agent.settings import load_settings, public_config
from sprig_agent.tools import Tools

MODE = {"command_sandbox": "appcontainer", "sandbox_sources": ("src", "check.py")}


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name).resolve()
        self.root = self.parent / "project"
        (self.root / "src").mkdir(parents=True)
        self.code = self.root / "src" / "sample.py"
        self.code.write_bytes(b"value = 12\n")
        self.check = self.root / "check.py"
        self.check.write_bytes(b"from src.sample import value\nassert value == 12\nprint('verified')\n")
        (self.root / "excluded.txt").write_bytes(b"not selected")
        self.config = Config(self.root, "fixture", **MODE)
        self.ask = []
        self.cancel = threading.Event()
        self.tools = Tools(self.config, lambda text: self.ask.append(text) or True, self.cancel)
        self.addCleanup(self.tools.close)


class AppContainerSettingsTests(Fixture):
    def test_trusted_profile_and_session_binding_no_new_project_authority(self):
        with Directory(self.parent) as directory:
            directory.write_new("config.toml", b'''
[profiles.safe.execution]
command_sandbox = "appcontainer"
sandbox_sources = ["src", "check.py"]
''', private=True)
        settings = load_settings(self.parent / "config.toml")
        cfg, _ = settings.resolve({"workdir": str(self.root), "profile": "safe", "model": "fixture"}, {})
        self.assertEqual(cfg.sandbox_sources, MODE["sandbox_sources"])
        self.assertEqual(public_config(cfg, {})["execution"]["sandbox_sources"], ["src", "check.py"])
        self.assertEqual(cfg.binding()["sandbox_sources"], ["src", "check.py"])
        self.assertNotEqual(cfg.binding(), replace(cfg, sandbox_sources=("src",)).binding())
        self.assertNotIn("sandbox_sources", Config(self.root, "fixture").binding())
        with Directory(self.root) as directory:
            directory.write_new("project.toml", b'[execution]\ncommand_sandbox = "appcontainer"\nsandbox_sources = ["docs"]\n', private=True)
        with self.assertRaisesRegex(ValueError, "project configuration cannot change execution"):
            settings.with_project(self.root / "project.toml")
        agent = Agent(cfg, None, self.tools, self.fail)
        self.assertIn("AppContainer", agent._prompt())
        self.assertNotIn("run is NOT sandboxed", agent._prompt())
        run = next(row["function"] for row in agent.schemas if row["function"]["name"] == "run")
        self.assertNotIn("backup", run["parameters"]["properties"])
        self.assertIn("AppContainer", run["description"])

    def test_disallow_ambiguous_roots_and_unsupported_execution_settings(self):
        for paths in ((), [], (".",), ("..",), ("src/../file",), ("c:/a",), ("c:a",), ("/foo",), ("src/",),
                      ("a//b",), ("a\\b",), ("src", "SRC"), ("src", "SRC/file"), ("a\0b",), (False,),
                      tuple(str(i) for i in range(33))):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                replace(self.config, sandbox_sources=paths)
        for extra in ({"background_enabled": True}, {"inherit_env": True}, {"command_env": (("ALLOWED", "text"),)},
                      {"env_allowlist": ("HOME",)}, {"sandbox_read_dirs": ("src",)}, {"command_sandbox": "off"},
                      {"command_sandbox": "bubblewrap"}, {"secret_values": ("src",)}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                replace(self.config, **extra)

    def test_foreground_only_and_unsupported_platform_refuse_before_approval(self):
        for extra in ({"backup": ["check.py"]}, {"background": True}):
            self.assertIn("error", self.tools.execute("run", {"argv": ["python", "check.py"], **extra}))
        with patch("sprig_agent.appcontainer.sys.platform", "unsupported"):
            result = self.tools.execute("run", {"argv": ["python", "check.py"]})
        self.assertIn("Windows", result["error"])
        self.assertFalse(self.ask)


class SnapshotTests(Fixture):
    def test_exact_checkout_and_scope_include_empty_folders_but_no_private_cache(self):
        from sprig_agent.appcontainer import snapshot
        (self.root / "src" / "sub").mkdir()
        cache = self.root / "src" / "__pycache__"
        cache.mkdir()
        (cache / "binary.pyc").write_bytes(b"\0")
        expected = snapshot(self.tools)
        self.assertEqual(expected.file_count, 2)
        self.assertEqual(expected.byte_count, len(self.check.read_bytes()) + len(self.code.read_bytes()))
        self.assertNotIn("verified", repr(expected))
        (self.root / "excluded.txt").write_bytes(b"changed")
        self.assertEqual(expected, snapshot(self.tools))
        (self.root / "src" / "sub").rmdir()
        self.assertNotEqual(expected, snapshot(self.tools))
        self.code.write_bytes(b"value = 13\n")
        self.assertNotEqual(expected, snapshot(self.tools))
        self.cancel.set()
        with self.assertRaises(KeyboardInterrupt):
            snapshot(self.tools)
        self.assertFalse(self.ask)

    def test_invalid_entries_abort_the_whole_snapshot(self):
        from sprig_agent.appcontainer import snapshot
        from sprig_agent.tools import ToolError
        for name, data in ((".env", b"secret"), ("other", b"sk-" + b"z" * 32), ("binary", b"\0"),
                           ("invalid", b"\xff"), (".git", b"do not include")):
            path = self.root / "src" / name
            path.write_bytes(data)
            with self.subTest(name=name), self.assertRaises((ValueError, ToolError)):
                snapshot(self.tools)
            path.unlink()
        (self.root / ".sprigignore").write_bytes(b"src/sample.py\n")
        with self.assertRaises((ValueError, ToolError)):
            snapshot(self.tools)

    def test_version_checks_budgets_hardlinks_and_read_policies(self):
        from sprig_agent.appcontainer import snapshot
        from sprig_agent.tools import ToolError
        for extra in ({"disabled_tools": ("read_file",)}, {"disabled_tools": ("list_files",)},
                      {"secret_values": ("value = 12",)}, {"config_path": self.code},
                      {"command_log_dir": self.root / "src"}, {"session_dir": self.root / "src"}):
            with self.subTest(extra=extra), closing(Tools(replace(self.config, **extra), self.fail)) as tools:
                with self.assertRaises((ValueError, ToolError)):
                    snapshot(tools)
        for name in ("MAX_SNAPSHOT_BYTES", "MAX_ENTRIES", "MAX_DEPTH"):
            with self.subTest(limit=name), patch("sprig_agent.appcontainer." + name, 1):
                with self.assertRaises(ValueError):
                    snapshot(self.tools)
        os.link(self.root / "excluded.txt", self.root / "src" / "link")
        with self.assertRaises(ValueError):
            snapshot(self.tools)


@unittest.skipUnless(os.name == "nt", "real Windows AppContainer checks")
class AppContainerCommandTests(Fixture):
    def assert_python_output(self, result, expected):
        # Some Windows runners deny CPython's optional realpath lookup.
        # Allow only that exact, path-redacted warning, at most once per process.
        warning = r"Failed to find real location of [REDACTED]\python\python.exe"
        rows = result["output"].splitlines()
        self.assertLessEqual(rows.count(warning), len(expected))
        self.assertEqual([row for row in rows if row != warning], expected)

    def test_mapped_drive_rejected_before_any_launcher_probe_or_approval(self):
        from sprig_agent import windows_appcontainer
        def drive(anchor):
            return 4 if anchor == "X:\\" else 3

        with (patch.object(windows_appcontainer, "drive_type", side_effect=drive),
              patch("sprig_agent.windows.check_command_launcher") as probe):
            result = self.tools.execute("run", {"argv": [r"X:\Tools\checker.exe"]})
        probe.assert_not_called()
        self.assertIn("local", result["error"])
        self.assertFalse(self.ask)

    def test_real_check_output_cannot_certify_a_file_changed_during_the_run(self):
        from sprig_agent import windows
        run = windows.run_command
        copies = []

        def changed(argv, cwd, *args, **kwargs):
            result = run(argv, cwd, *args, **kwargs)
            self.assertEqual(result["returncode"], 0)
            self.code.write_bytes(b"updated after launch")
            copies.append(cwd.parent)
            return result

        with patch.object(windows, "run_command", side_effect=changed):
            result = self.tools.execute("run", {"argv": ["cmd", "/d", "/c", "echo verified"]})
        self.assertEqual(len(copies), 1)
        self.assertFalse(copies[0].exists())
        self.assertIn("changed", result["error"])
        self.assertNotIn("returncode", result)
        self.assertEqual(self.code.read_bytes(), b"updated after launch")

    def test_staging_failure_never_starts_a_host_command(self):
        with (patch("sprig_agent.windows_runtime.stage_python", side_effect=OSError("no runtime")),
              patch("sprig_agent.windows.run_command") as run):
            result = self.tools.execute("run", {"argv": ["python", "check.py"]})
        self.assertIn("no runtime", result["error"])
        self.assertEqual(len(self.ask), 1)
        run.assert_not_called()

    def test_staging_path_is_private_in_stream_result_and_retained_log(self):
        self.check.write_bytes(
            b"from pathlib import Path\nimport sys, time\n"
            b"raw = sys.executable.encode('utf8')\n"
            b"out = sys.stdout.buffer\n"
            b"out.write(b'diagnostic: ' + raw[:12])\nout.flush()\ntime.sleep(.05)\n"
            b"out.write(raw[12:] + b'\\n')\n"
            b"out.write(Path.cwd().as_posix().encode('utf8') + b'\\n')\n"
            b"out.write(repr(sys.executable).encode('utf8') + b'\\n')\n"
            b"sys.exit(7)\n")
        for cap in (None, 65536):
            cfg = replace(self.config, command_log_dir=self.parent / f"logs-{cap}", command_output_limit=cap)
            output = []
            with self.subTest(cap=cap), closing(Tools(cfg, lambda prompt: self.ask.append(prompt) or True,
                                                       emit_output=output.append)) as tools:
                result = tools.execute("run", {"argv": ["python", "check.py"]})
                self.assertEqual(result.get("returncode"), 7)
                self.assertTrue(result["log"]["saved"])
                page = tools.execute("read_log", {"log_id": result["log"]["log_id"]})
                for view in ("".join(output), result["output"], page["text"]):
                    self.assertNotIn("sprig-check-", view)
                    self.assertIn(r"diagnostic: [REDACTED]\python\python.exe", view)
                    self.assertIn("[REDACTED]/workspace", view)
                    self.assertIn(r"[REDACTED]\\python\\python.exe", view)
        self.assertEqual(len(self.ask), 2)

    def test_approved_standard_library_script_and_separate_fixed_check_use_a_read_only_copy(self):
        from sprig_agent import windows_appcontainer
        prepare = windows_appcontainer.staging
        with patch.object(windows_appcontainer, "staging", wraps=prepare) as stage:
            result = self.tools.execute("run", {"argv": ["python", "check.py"]})
            stage.assert_called_once_with(self.root)
        self.assertEqual(result.get("returncode"), 0, result)
        self.assert_python_output(result, ["verified"])
        self.assertEqual(len(self.ask), 1)
        self.assertIn("AppContainer", self.ask[0])
        self.assertIn("Read-only", self.ask[0])
        self.assertIn("check.py", self.ask[0])
        self.assertNotIn("verified", self.ask[0])
        self.assertFalse((self.root / "src" / "__pycache__").exists())
        cfg = replace(self.config, checks=((sys.executable, "-B", "check.py"),), model_commands="checks-only")
        with closing(Tools(cfg, lambda text: self.ask.append(text) or True)) as tools:
            result = tools.execute("run_check", {"index": 1})
        self.assertEqual(result.get("returncode"), 0, result)
        self.assertEqual(len(self.ask), 2)

    def test_denied_revoked_and_stale_inputs_create_neither_profile_nor_copy(self):
        from sprig_agent import windows_appcontainer
        self.assertFalse(self.ask)
        with patch.object(windows_appcontainer, "profile") as profile:
            for scenario in ("denied", "content", "scope", "ignore", "cancel"):
                def decide(prompt):
                    if scenario == "content":
                        self.code.write_bytes(b"value = 13\n")
                    if scenario == "scope":
                        (self.root / "src" / "extra.py").write_bytes(b"pass\n")
                    if scenario == "ignore":
                        (self.root / ".sprigignore").write_bytes(b"src/sample.py\n")
                    if scenario == "cancel":
                        self.cancel.set()
                    return scenario != "denied"

                with self.subTest(scenario=scenario), closing(Tools(self.config, decide, self.cancel)) as tools:
                    if scenario == "cancel":
                        with self.assertRaises(KeyboardInterrupt):
                            tools.execute("run", {"argv": ["python", "check.py"]})
                    else:
                        result = tools.execute("run", {"argv": ["python", "check.py"]})
                        if scenario == "denied":
                            self.assertIs(result.get("approved"), False)
                        else:
                            self.assertIn("error", result)
                (self.root / ".sprigignore").unlink(missing_ok=True)
            profile.assert_not_called()

    def test_foreground_program_paths_cwd_output_and_excluded_inputs(self):
        for args in ({"argv": ["./unknown.exe"]}, {"argv": ["bad.bat"]},
                     {"argv": ["cmd"], "cwd": "not-selected"}, {"argv": [r"\\server\share\program.exe"]}):
            self.assertIn("error", self.tools.execute("run", args))
        self.assertFalse(self.ask)
        for path in ("sample.py", r"..\excluded.txt"):
            result = self.tools.execute("run", {"argv": ["cmd", "/d", "/c", "type " + path], "cwd": "src"})
            if path == "sample.py":
                self.assertEqual(result.get("returncode"), 0, result)
                self.assertEqual(result["output"].strip(), "value = 12")
            else:
                self.assertNotEqual(result.get("returncode"), 0)
                self.assertNotIn("not selected", repr(result))
        self.assertEqual(len(self.ask), 2)

    def test_parent_and_child_have_no_inherited_secret_network_or_workspace_write(self):
        import socket
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]
            with socket.create_connection(("127.0.0.1", port), timeout=3):
                listener.accept()[0].close()
            code = (
                "import os,sys,socket,subprocess\n"
                "from pathlib import Path\n"
                "assert 'SPRIG_ISOLATION_TEST' not in os.environ\n"
                "assert not Path('excluded.txt').exists()\n"
                "assert Path('src/sample.py').read_text().startswith('value')\n"
                "for target in (Path('check.py'),Path('new.txt')):\n"
                "    try: target.write_bytes(b'change')\n"
                "    except PermissionError: pass\n"
                "    else: raise RuntimeError('write succeeded')\n"
                "with socket.socket() as sock:\n"
                "    sock.settimeout(0.7)\n"
                f"    assert sock.connect_ex(('127.0.0.1', {port})) != 0\n"
                "if len(sys.argv) == 1: subprocess.run([sys.executable, 'check.py', 'child'], check=True)\n"
                "print('isolated')\n")
            self.check.write_bytes(code.encode())
            with patch.dict(os.environ, {"SPRIG_ISOLATION_TEST": "local-only"}):
                result = self.tools.execute("run", {"argv": ["python", "check.py"]})
            self.assertEqual(result.get("returncode"), 0, result)
            self.assert_python_output(result, ["isolated", "isolated"])
            listener.setblocking(False)
            with self.assertRaises(BlockingIOError):
                listener.accept()
            self.assertEqual(self.check.read_bytes(), code.encode())
            self.assertFalse((self.root / "new.txt").exists())
