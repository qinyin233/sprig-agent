"""Bounded name-only recovery for a failed workspace lookup."""

from itertools import islice
from pathlib import PurePosixPath
import stat
import time
import unicodedata

from .config import redact, terminal_text


MAX_ENTRIES = 512
MAX_PROBES = 12
MAX_SECONDS = 0.25


def visible_path(tools, path):
    if ("\n" in path or "\\" in path or terminal_text(path) != path or len(path.encode("utf-8")) > 4096
            or redact(path, tools.config.secrets) != path):
        return False
    try:
        tools.policy.check_text(path)
    except ValueError:
        return False
    return True


def _fold(name):
    return unicodedata.normalize("NFC", name).casefold()


def _typo(a, b):
    """One insertion, deletion, substitution or adjacent transposition."""
    if len(a) > len(b):
        a, b = b, a
    if len(a) < 2 or len(b) - len(a) > 1:
        return False
    i = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), len(a))
    if len(a) < len(b):
        return a[i:] == b[i + 1:]
    return (a[i + 1:] == b[i + 1:]
            or (a[i:i + 2] == b[i:i + 2][::-1] and a[i + 2:] == b[i + 2:]))


def _rank(wanted, name):
    if name == wanted:
        return 0
    a, b = PurePosixPath(wanted), PurePosixPath(name)
    if a.stem == b.stem:
        return 1
    if _typo(a.stem, b.stem):
        return 2 if a.suffix == b.suffix else 3
    if min(len(a.stem), len(b.stem)) >= 3 and (a.stem in b.stem or b.stem in a.stem):
        return 4
    return None


def _usable(tools, name, parts):
    # Reopen through the same pinned directory chain, including any approved
    # exploration scope. Only inspect the final directory entry, never its body.
    with tools._directory(parts[:-1]) as directory:
        info = directory.stat(parts[-1])
    if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return False
    if stat.S_ISDIR(info.st_mode):
        return name != "read_file"
    return stat.S_ISREG(info.st_mode) and name not in {"list_files", "glob"}


def suggest_paths(tools, name, requested, prefix, skip_directory):
    """Correct one missing component. Keep the rest of the path intact."""
    parts = tools._parts(requested)
    if not visible_path(tools, requested):
        raise ValueError("protected request")
    if (not len(prefix) < len(parts) <= 32 or parts[:len(prefix)] != prefix
            or any(part.startswith(".") or skip_directory(part) for part in parts)):
        return []
    missing, *tail = parts[len(prefix):]
    wanted = _fold(missing)
    deadline = time.monotonic() + MAX_SECONDS
    ranked = []
    # An exact path in a flat package or a src layout takes priority over
    # similarly spelled siblings. Never search the whole workspace.
    if missing == "src" and tail:
        ranked.append((-1, 0, (*prefix, *tail)))
    elif missing != "src" and not prefix:
        ranked.append((-1, 0, ("src", *parts)))
    with tools._directory(prefix) as directory, directory.scandir() as entries:
        for entry in islice(entries, MAX_ENTRIES):
            tools._check_cancelled()
            if time.monotonic() >= deadline:
                break
            candidate = entry.name
            if candidate == missing or candidate.startswith(".") or skip_directory(candidate):
                continue
            folded = _fold(candidate)
            rank = _rank(wanted, folded)
            if rank is not None:
                ranked.append((rank, abs(len(wanted) - len(folded)), (*prefix, candidate, *tail)))

    paths = []
    probes = 0
    for _, _, target in sorted(ranked):
        tools._check_cancelled()
        if len(paths) == 3 or probes >= MAX_PROBES or time.monotonic() >= deadline:
            break
        path = "/".join(target)
        if not visible_path(tools, path) or tools.policy.excluded(target):
            continue
        probes += 1
        try:
            if _usable(tools, name, tools._parts(path)):
                paths.append(path)
        except (OSError, ValueError):
            continue
    tools._check_cancelled()
    tools._parts(requested)  # Reload exclusions after scanning, before disclosing names.
    return [p for p in paths if not tools.policy.excluded(tuple(p.split("/"))) and visible_path(tools, p)]
