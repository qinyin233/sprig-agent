"""Check a local uv build against a clean Sprig checkout. Does not install or publish."""
import argparse
import base64
import configparser
import csv
from email.parser import BytesHeaderParser
import hashlib
import io
from pathlib import Path
import stat
import subprocess
import tarfile
import tomllib
import zipfile


ROOT = Path(__file__).resolve().parents[1]
# Only repository administration is intentionally absent from the source distribution.
ADMIN = {".gitignore", "AGENTS.md"}
EGG_INFO = {"src/sprig_agent.egg-info/" + name for name in (
    "PKG-INFO", "SOURCES.txt", "dependency_links.txt", "entry_points.txt", "requires.txt", "top_level.txt")}
GENERATED = EGG_INFO | {"setup.cfg", "PKG-INFO"}
WHEEL_INFO = {"METADATA", "WHEEL", "top_level.txt", "entry_points.txt", "RECORD", "licenses/LICENSE"}


def check(condition, detail):
    if not condition:
        raise ValueError(detail)


def checked_sources(paths):
    return {path for path in paths if path not in ADMIN and not path.startswith(".github/")}


def inventory(root):
    listing = subprocess.run(["git", "-c", "core.fsmonitor=false", "ls-files", "-z"],
                             check=True, cwd=root, capture_output=True).stdout.decode("utf-8")
    return checked_sources(listing.rstrip("\0").split("\0"))


def metadata(body, version):
    headers = BytesHeaderParser().parsebytes(body)
    check(headers.get_all("Name") == ["sprig-agent"] and headers.get_all("Version") == [version],
          "distribution identity does not match pyproject.toml")
    check(headers.get_all("License-Expression") == ["MIT"] and "pdf" in headers.get_all("Provides-Extra", ()),
          "distribution is missing the license or pdf extra")


def check_source(archive, root, expected, version):
    prefix = f"sprig_agent-{version}/"
    seen = set()
    with tarfile.open(archive, "r:gz") as tar:
        for entry in tar:
            check(entry.name == prefix[:-1] or entry.name.startswith(prefix), "source root mismatch")
            check("\\" not in entry.name and not {"..", ".", ""}.intersection(entry.name.split("/")),
                  "invalid source member name")
            if entry.isdir():
                continue
            name = entry.name[len(prefix):]
            check(entry.isfile() and name not in seen, "non-regular or duplicate source member")
            seen.add(name)
            check(name in expected or name in GENERATED, "unexpected file in source distribution")
            if name in expected:
                compare(tar.extractfile(entry), root / name, "source")
            elif name == "PKG-INFO":
                metadata(tar.extractfile(entry).read(65536), version)
    check("PKG-INFO" in seen, "missing PKG-INFO")
    missing = sorted(expected - seen)
    if missing:
        raise ValueError(f"source distribution missing {len(missing)} tracked files including {missing[0]}")


def compare(stream, path, kind):
    # All project sources are text. Keep comparison exact except for checkout EOL conversion.
    original = path.read_bytes()
    data = stream.read(2 * len(original) + 1)
    check(data.replace(b"\r\n", b"\n") == original.replace(b"\r\n", b"\n"),
          f"{kind} content does not match {path.name}")


def check_wheel(wheel, root, expected, version):
    prefix = f"sprig_agent-{version}.dist-info/"
    sources = {name.removeprefix("src/") for name in expected if name.startswith("src/sprig_agent/")}
    check("sprig_agent/cli.py" in sources, "missing source inventory")
    names = sources | {prefix + name for name in WHEEL_INFO}
    with zipfile.ZipFile(wheel) as package:
        check(len(package.infolist()) == len(names) and set(package.namelist()) == names,
              "wheel must contain only the package and its distribution metadata")
        for entry in package.infolist():
            check(not stat.S_ISLNK(entry.external_attr >> 16), "unexpected link in wheel")
            if entry.filename in sources:
                with package.open(entry) as stream:
                    compare(stream, root / "src" / entry.filename, "wheel")
            else:
                check(entry.file_size <= 2 * 1024 * 1024, "unexpectedly large wheel metadata")
        with package.open(prefix + "licenses/LICENSE") as stream:
            compare(stream, root / "LICENSE", "license")
        metadata(package.read(prefix + "METADATA"), version)
        entry_points = configparser.ConfigParser(interpolation=None)
        entry_points.read_string(package.read(prefix + "entry_points.txt").decode())
        check(entry_points.sections() == ["console_scripts"] and
              dict(entry_points["console_scripts"]) == {"sprig": "sprig_agent.cli:main"},
              "unexpected wheel entry point")
        record = prefix + "RECORD"
        rows = list(csv.reader(io.StringIO(package.read(record).decode())))
        check(len(rows) == len(names) and all(len(row) == 3 for row in rows) and {r[0] for r in rows} == names,
              "wheel RECORD inventory mismatch")
        for name, digest, size in rows:
            if name == record:
                check(not digest and not size, "invalid wheel RECORD self-entry")
                continue
            data = package.read(name)
            actual = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            check(size == str(len(data)) and digest == "sha256=" + actual, "wheel RECORD integrity mismatch")
    return len(sources)


def verify(root, dist, expected):
    version = tomllib.loads((root / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    stem = f"sprig_agent-{version}"
    archive, wheel = dist / (stem + ".tar.gz"), dist / (stem + "-py3-none-any.whl")
    check_source(archive, root, expected, version)
    count = check_wheel(wheel, root, expected, version)
    print(f"Sprig {version} verified. {len(expected)} tracked sources, {count} packaged files.")
    for filename in (wheel, archive):
        with filename.open("rb") as stream:
            print(hashlib.file_digest(stream, "sha256").hexdigest(), filename.name, sep="  ")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    verify(ROOT, args.dist, inventory(ROOT))
