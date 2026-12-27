"""Build a bounded, local CPython runtime for disposable Windows checks.

Do not give the sandbox access to the actual interpreter installation or a venv.
"""
from io import BytesIO
import os
from pathlib import Path
import re
import stat
import sys
from zipfile import ZipFile

from .filesystem import is_link

MAX_RUNTIME_BYTES = 96 * 1024 * 1024
MAX_RUNTIME_FILES = 4096
DLLS = re.compile(r"(?:lib(?:crypto|ssl|ffi)[\w-]*|sqlite3|vcruntime140(?:_1)?)\.dll", re.I)


def _regular(path, directory=False):
    info = path.stat(follow_symlinks=False)
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not valid or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError("unsafe file in AppContainer Python runtime")
    return info


def stage_python(folder, cwd, argv, check, workspace):
    """Use just the running base interpreter, stdlib Python sources and extension modules."""
    from .windows_appcontainer import require_local
    require_local(Path(sys.base_prefix))
    base = Path(sys.base_prefix).resolve(strict=True)
    require_local(base)
    if base.is_relative_to(workspace) or workspace.is_relative_to(base):
        raise ValueError("AppContainer Python requires a runtime outside the workspace")
    library = base / "Lib"
    modules = base / "DLLs"
    for source in (library, modules):
        _regular(source, directory=True)
    total = files = 0

    def read(path):
        nonlocal files, total
        check()
        info = _regular(path)
        total += info.st_size
        files += 1
        if files > MAX_RUNTIME_FILES or total > MAX_RUNTIME_BYTES:
            raise ValueError("AppContainer Python runtime is over budget")
        with path.open("rb") as handle:
            data = handle.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise ValueError("Python runtime changed during staging")
        return data

    def write(name, data):
        with (folder / name).open("xb") as stream:
            stream.write(data)

    if sys.implementation.name != "cpython":
        raise ValueError("AppContainer Python needs a standard CPython installation")
    write("python.exe", read(base / "python.exe"))
    main = f"python{sys.version_info.major}{sys.version_info.minor}"
    for parent in (base, modules):
        for item in parent.iterdir():
            filename = item.name.casefold()
            if (filename in {"python3.dll", main + ".dll", main + "t.dll"}
                    or DLLS.fullmatch(filename) or (filename.endswith(".pyd")
                    and filename.split(".", 1)[0] in sys.stdlib_module_names)):
                write(item.name, read(item))

    def collect(archive, directory):
        with os.scandir(directory) as entries:
            for entry in entries:
                check()
                path = Path(entry.path)
                if directory == library and path.stem not in sys.stdlib_module_names:
                    continue
                if entry.name in {"__pycache__", "test", "tests"}:
                    continue
                if is_link(entry):
                    raise ValueError("links in the Python standard library cannot be staged")
                if entry.is_dir(follow_symlinks=False):
                    if len(path.relative_to(library).parts) > 16:
                        raise ValueError("unexpected Python standard library depth")
                    collect(archive, path)
                elif path.suffix == ".py":
                    archive.writestr(path.relative_to(library).as_posix(), read(path))

    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        collect(archive, library)
    write("stdlib.zip", buffer.getbuffer())
    # Keep system and user site packages, PATH entries and .pth hooks out of
    # the import path. Only the explicit, read-only snapshot can add modules.
    paths = ["stdlib.zip", "."]
    if not any(value.startswith("-") and not value.startswith("--") and ("I" in value or "P" in value)
               for value in argv[1:]):
        paths.append(Path("..", "workspace", *cwd).as_posix())
    write("python._pth", ("\n".join(paths) + "\n").encode("utf-8"))
    return folder / "python.exe"
