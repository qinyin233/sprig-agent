"""Turn untrusted diagnostics into bounded reads of current workspace files."""

import io
import os
from pathlib import Path, PurePosixPath
import re
from urllib.parse import unquote

from .check_failures import complete_output, failure_list
from .check_repro import absolute_check_paths, mask_check_paths
from .config import redact, terminal_text
from .search import enclosing_symbol
from .syntax import IndexUnavailable, language_for
from .tools import MAX_FILE, ToolError, skip_directory


def _test_locations(report, delta):
    if not report:
        return
    kind, names = report
    # A report's own ordering remains authoritative. The advisory comparison
    # only determines which cases to try first when there are many failures.
    positions = delta.get("first_new_positions_1based") if isinstance(delta, dict) else None
    priority = {p for p in positions[:8] if type(p) is int} if isinstance(positions, list) else set()
    for index, name in sorted(enumerate(names, 1), key=lambda pair: pair[0] not in priority):
        if kind == "unittest":
            match = re.fullmatch(r"(\w+) \(([\w.]+)\)", name)
            if not match:
                continue
            parts = match[2].split(".")
            if parts[-1] == match[1]:
                parts.pop()
            if len(parts) < 2 or parts[0] == "__main__" or not all(part.isidentifier() for part in parts):
                continue
            yield "/".join(parts[:-1]) + ".py", parts[-1] + "." + match[1], None
        else:
            path, *parts = name.partition("[")[0].split("::")
            if path.endswith(".py") and parts and all(part.isidentifier() for part in parts):
                yield path, ".".join(parts), None


def _line_locations(text):
    # Prefer the innermost Python frame. Keep compiler diagnostics in their
    # original order. Never interpret the diagnostic message as a command.
    frames, errors = [], []
    for line in text.splitlines():
        if len(line) > 2048:
            continue
        line = line.strip()
        frame = re.fullmatch(r'File "([^"]+)", line ([1-9]\d{0,5})(?:, in .+)?', line)
        if frame:
            frames.append((frame[1], None, int(frame[2])))
            continue
        # V8 and native backtraces print the innermost frame first. Match
        # the entire location, including parentheses inside a local path.
        match = (re.fullmatch(r"at [^()]+ \((.+):([1-9]\d{0,5}):\d+\)", line)
                 or re.fullmatch(r"at (?:async )?(.+):([1-9]\d{0,5}):\d+", line)
                 or re.fullmatch(r"(.+\.go):([1-9]\d{0,5}) \+0x[\da-fA-F]+", line)
                 or re.fullmatch(r"thread '.+' (?:\(\d+\) )?panicked at (.+\.rs):([1-9]\d{0,5}):\d+:", line)
                 or re.fullmatch(r"-->\s+(.+):([1-9]\d{0,5}):\d+", line)
                 or re.fullmatch(r"(.+)\(([1-9]\d{0,5}),\d+\): error TS\d+:.*", line)
                 or re.fullmatch(r"((?:[A-Za-z]:)?[^:]+):([1-9]\d{0,5})(?::\d+)?:\s+.+", line))
        if match:
            errors.append((match[1], None, int(match[2])))
    yield from reversed(frames)
    yield from errors


def _workspace_path(root, cwd, name):
    if name.startswith("file:///"):
        # Node ES modules use a local file URL. Decode once, without
        # resolving an authority, normalizing dot segments or opening a URL.
        if name.startswith("file:////") or re.search(r"[?#\\]|%(?![0-9a-fA-F]{2})|%(?:2[fF]|5[cC])", name):
            return None
        try:
            name = unquote(name[7:], errors="strict")
        except UnicodeError:
            return None
        if os.name == "nt":
            if not re.match(r"/[A-Za-z]:/", name):
                return None
            name = name[1:]
    if (not name or len(name) > 512 or not name.isprintable()
            or any(mark in name for mark in ("[REDACTED]", "[check path]", "\ufffd"))):
        return None
    name = name.replace("\\", "/")
    if name.startswith("//") or ".." in name.split("/"):
        return None
    # Convert absolute paths lexically. Opening is still relative to the
    # pinned workspace and must pass the same no-follow checks as read_file.
    if Path(name).is_absolute():
        try:
            path = PurePosixPath(*Path(name).relative_to(root).parts)
        except ValueError:
            return None
    else:
        if name.startswith("/") or ":" in name:
            return None
        path = PurePosixPath(cwd, name)
    if (path.is_absolute() or not path.suffix or len(path.parts) > 32
            or any(part.startswith(".") or ":" in part or skip_directory(part) for part in path.parts)):
        return None
    return path.as_posix()


def _declarations(tools, path, source):
    language = language_for(path)
    if language:
        try:
            return tools.index.symbols(source, language, tools._check_cancelled, spans=True) or ()
        except (IndexUnavailable, RecursionError, MemoryError):
            pass
    return ()


def _preview(tools, source, start, end, target):
    window = []
    for i, line in enumerate(io.StringIO(source, newline=""), 1):
        if i % 256 == 0:
            tools._check_cancelled()
        if i >= start:
            marker = "> " if i == target else ""
            window.append(f"{marker}{i}: " + line.rstrip("\r\n")[:min(16384, tools.config.max_output)])
        if i == end:
            break
        if len(window) == 24:
            window.append("...")
            break
    return window


def locations(tools, command, result, *, preview=False):
    """At most four files and four locations. No read ID, source upload or execution."""
    argv, cwd = command
    if not tools.config.tool_enabled("read_file") or not result.get("returncode"):
        return []
    text = complete_output(result)
    if not text:
        return []
    tools._check_cancelled()
    secrets = tools.config.secrets
    hidden = absolute_check_paths(argv)
    text = mask_check_paths(redact(text, secrets), hidden, plain_text=True)
    report = failure_list({**result, "output": text})
    tests = list(_test_locations(report, result.get("failure_delta")))
    lines = [] if text.startswith("{") else list(_line_locations(text))
    candidates = [*tests[:1], *lines[:8], *tests[1:], *lines[8:]]
    files, symbols, rows, covered = {}, {}, [], []
    for name, symbol, number in candidates[:64]:
        tools._check_cancelled()
        path = _workspace_path(tools.root.path, cwd, name)
        if (not path or (path not in files and len(files) >= 4)
                or redact(path, secrets) != path or redact(symbol, secrets) != symbol):
            continue
        try:
            if path not in files:
                files[path] = None
                if any(Path(item) == tools.root.path / path for item in hidden):
                    continue
                tools.policy.check_text(path)
                _, source = tools._read_validated(path, scan_limit=MAX_FILE)
                if any(secret in source for secret in secrets):
                    continue
                # Count physical lines without allocating up to half a million strings.
                total = source.count("\n") + source.count("\r") - source.count("\r\n")
                files[path] = source, total + int(bool(source) and not source.endswith(("\r", "\n")))
            if files[path] is None:
                continue
            source, total = files[path]
            args = {"path": path}
            if symbol:
                if len(symbol.encode()) > 1024:
                    continue
                if path not in symbols:
                    symbols[path] = _declarations(tools, path, source)
                matches = [row for row in symbols[path] if row["name"] == symbol]
                if len(matches) != 1 or matches[0]["kind"] != "function":
                    continue
                start, end = matches[0]["start_line"], matches[0]["end_line"]
                args["symbol"] = symbol
            elif number <= total:
                start, end = max(1, number - 3), min(total, number + 3)
                # Keep the local preview and deduplication centered on the
                # actual failure, even for a function hundreds of lines long.
                if (start > 1 or end < total) and path not in symbols:
                    symbols[path] = _declarations(tools, path, source)
                inner = enclosing_symbol(symbols.get(path, ()), number)
                if (inner and inner["kind"] == "function"
                        and (inner["start_line"] < start or inner["end_line"] > end)
                        and inner["name"].isprintable() and redact(inner["name"], secrets) == inner["name"]):
                    args["symbol_line"] = number
                else:
                    args.update(offset=start, limit=end - start + 1)
            else:
                continue
            if any(p == path and lo <= (number or start) <= hi for p, lo, hi in covered):
                continue
            window = _preview(tools, source, start, end, number) if preview else []
            tools._parts(path)
        except (OSError, ValueError, ToolError):
            continue
        rows.append((args, window))
        covered.append((path, start, end))
        if len(rows) == 4:
            break
    tools._check_cancelled()
    try:
        tools.policy.reload()
    except (OSError, ValueError):
        return []
    return [row for row in rows if not tools.policy.excluded(PurePosixPath(row[0]["path"]).parts)]


def display(tools, command, result):
    if not tools.config.tool_enabled("read_file"):
        raise ValueError("read_file is disabled")
    rows = locations(tools, command, result, preview=True)
    if not rows:
        raise ValueError("没有可定位的工作区源码，请用 /repro show 查看检查输出。")
    parts = ["当前工作区源码 · 仅本地预览，外部测试或历史版本可能不同"]
    for args, window in rows:
        parts.append("\n" + args["path"] + (" · " + args["symbol"] if "symbol" in args else ""))
        parts.extend(window)
    value = terminal_text(redact("\n".join(parts), tools.config.secrets)).encode()
    cap = min(16384, tools.config.max_output)
    if len(value) > cap:
        value = value[:cap - 4] + b"\n..."
    return value.decode("utf-8", errors="ignore")
