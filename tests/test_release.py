"""Exercise distribution checks using disposable archives, without running builds or Git."""
import base64
from contextlib import redirect_stdout
import hashlib
import importlib.util
import io
from pathlib import Path
import tarfile
import tempfile
import tomllib
import unittest
import zipfile

from sprig_agent import __version__
from sprig_agent.config import Config
from sprig_agent.mcp_http import CLIENT_INFO
from sprig_agent.provider import Provider


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("release", ROOT / "scripts" / "check-release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        scope = tempfile.TemporaryDirectory()
        self.addCleanup(scope.cleanup)
        self.root = Path(scope.name)
        self.stem = "sprig_agent-1.2.3"
        self.info = self.stem + ".dist-info/"
        self.body = b"Name: sprig-agent\nVersion: 1.2.3\nLicense-Expression: MIT\nProvides-Extra: pdf\n\n"
        self.source = {"pyproject.toml": b"[project]\nversion = '1.2.3'\n", "LICENSE": b"MIT\n",
                       "tests/__init__.py": b"", "tests/fixtures/mcp_watch.py": b"# helper\n",
                       "src/sprig_agent/cli.py": b"def main():\n    pass\n"}
        for name, body in self.source.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
        self.expected = release.checked_sources([*self.source, ".github/workflows/tests.yml", ".gitignore", "AGENTS.md"])
        self.archive = {**self.source, "PKG-INFO": self.body}
        self.wheel = {self.info + name: b"" for name in release.WHEEL_INFO - {"RECORD"}}
        self.wheel.update({"sprig_agent/cli.py": self.source["src/sprig_agent/cli.py"], self.info + "METADATA": self.body,
                           self.info + "licenses/LICENSE": b"MIT\n",
                           self.info + "entry_points.txt": b"[console_scripts]\nsprig = sprig_agent.cli:main\n"})

    def build(self, *, bad_record=False):
        with tarfile.open(self.root / (self.stem + ".tar.gz"), "w:gz") as archive:
            for name, body in self.archive.items():
                entry = tarfile.TarInfo(self.stem + "/" + name)
                entry.size = len(body)
                archive.addfile(entry, io.BytesIO(body))
        with zipfile.ZipFile(self.root / (self.stem + "-py3-none-any.whl"), "w") as wheel:
            record = ""
            for name, body in self.wheel.items():
                wheel.writestr(name, body)
                digest = base64.urlsafe_b64encode(hashlib.sha256(body).digest()).decode().rstrip("=")
                record += f"{name},sha256={digest},{len(body)}\n"
            if bad_record:
                record = record.replace("sha256=", "sha256=x", 1)
            record += self.info + "RECORD,,\n"
            wheel.writestr(self.info + "RECORD", record)
        output = io.StringIO()
        with redirect_stdout(output):
            release.verify(self.root, self.root, self.expected)
        return output.getvalue()

    def test_version_matches_installed_runtime_and_protocol_identity(self):
        version = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]["version"]
        self.assertEqual(version, __version__)
        self.assertEqual(CLIENT_INFO["version"], version)
        provider = Provider(Config(self.root, "fixture", base_url="http://localhost/v1"))
        self.assertEqual(provider._headers()["User-Agent"], "sprig-agent/" + version)

    def test_valid_distributions_and_checkout_line_endings(self):
        self.archive["tests/fixtures/mcp_watch.py"] = b"# helper\r\n"
        self.assertEqual(set(self.source), self.expected)
        lines = self.build().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertIn("verified", lines[0])
        for row in lines[1:]:
            checksum, name = row.split("  ")
            self.assertEqual(checksum, hashlib.sha256((self.root / name).read_bytes()).hexdigest())

    def test_missing_fixture_and_stale_source_fail(self):
        original = self.archive.pop("tests/fixtures/mcp_watch.py")
        with self.assertRaisesRegex(ValueError, "missing .*mcp_watch"):
            self.build()
        self.archive["tests/fixtures/mcp_watch.py"] = original + b"# changed\n"
        with self.assertRaisesRegex(ValueError, "content does not match"):
            self.build()

    def test_untracked_files_do_not_enter_either_package(self):
        for contents in (self.archive, self.wheel):
            contents[".sprig/config.toml"] = b"unexpected"
            with self.assertRaises(ValueError):
                self.build()
            del contents[".sprig/config.toml"]

    def test_wrong_entry_point_or_metadata_fails(self):
        for name, body in (("entry_points.txt", b"[console_scripts]\nsprig = bad:main\n"),
                           ("METADATA", self.body.replace(b"1.2.3", b"0.0.0"))):
            original = self.wheel[self.info + name]
            self.wheel[self.info + name] = body
            with self.assertRaises(ValueError):
                self.build()
            self.wheel[self.info + name] = original

    def test_altered_wheel_with_new_hash_and_damaged_record_both_fail(self):
        with self.assertRaisesRegex(ValueError, "RECORD integrity"):
            self.build(bad_record=True)
        self.wheel["sprig_agent/cli.py"] = b"def main(): raise RuntimeError\n"
        with self.assertRaisesRegex(ValueError, "wheel content"):
            self.build()
