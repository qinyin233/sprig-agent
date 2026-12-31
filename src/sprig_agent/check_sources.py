"""Turn untrusted diagnostics into bounded reads of current workspace files."""

import copy
from dataclasses import dataclass
import hashlib
import io
from itertools import chain, islice, zip_longest
import os
from pathlib import Path, PurePosixPath
import re
from urllib.parse import unquote

from .check_failures import comparison_report, complete_output, failure_details
from .check_repro import absolute_check_paths, mask_check_paths
from .config import redact, terminal_text
from .rust_checks import RustFailure, has_test_run
from .search import enclosing_symbol
from .syntax import IndexUnavailable, language_for
from .tools import MAX_FILE, ToolError, skip_directory


_FRAME = re.compile(r'File "([^"]+)", line ([1-9]\d{0,5})(?:, in (.+))?')
_PREVIEW_LINES = 24
_MAX_EXCERPT_BYTES = 4096


def _method_frames(text):
    """A unittest discovery module may be relative to a different import root."""
    frames = {}
    case = None
    for line in text.splitlines():
        if line.startswith(("FAIL: ", "ERROR: ")):
            case = line.partition(": ")[2]
        elif case and line.strip().startswith('File "'):
            targets = frames.setdefault(case, set())
            frame = _FRAME.fullmatch(line.strip()) if len(line) <= 2048 else None
            if frame and frame[3] == case.partition(" ")[0]:
                targets.add((frame[1], int(frame[2])))
    return frames


def _prioritized(items, delta):
    # A report's own ordering remains authoritative. The advisory comparison
    # only determines which cases to try first when there are many failures.
    positions = delta.get("first_new_positions_1based") if isinstance(delta, dict) else None
    priority = {p for p in positions[:8] if type(p) is int} if isinstance(positions, list) else set()
    return sorted(enumerate(items, 1), key=lambda pair: pair[0] not in priority)


def _listed_cases(kind, names, delta):
    if kind == "json_backends":
        # Cases remain numbered within their own backend, even when a single
        # definition handles several groups. Give every backend a turn.
        groups = [enumerate(row.names, 1) for row in names.values()]
        for entries in zip_longest(*groups):
            for backend, item in enumerate(entries, 1):
                if item:
                    yield (backend, item[0]), item[1]
    else:
        yield from _prioritized(names.names if kind == "json_counts" else names, delta)


def _test_locations(report, delta, text):
    if not report:
        return []
    kind, names = report
    frames = _method_frames(text) if kind == "unittest" else {}
    grouped = {}
    for index, name in _listed_cases(kind, names, delta):
        number = None
        if kind == "unittest":
            match = re.fullmatch(r"(\w+) \(([\w.]+)\)", name)
            if not match:
                continue
            parts = match[2].split(".")
            if parts[-1] == match[1]:
                parts.pop()
            if len(parts) < 2 or not all(part.isidentifier() for part in parts):
                continue
            if name in frames:
                # Never fall back to a namesake in cwd when the frame is
                # ambiguous, outside the workspace, or blocked by policy.
                if len(frames[name]) != 1:
                    continue
                (path, number), = frames[name]
            elif parts[0] != "__main__":
                path = "/".join(parts[:-1]) + ".py"
            else:
                continue
            symbol = parts[-1] + "." + match[1]
        else:
            path, _, node = name.partition("::")
            base, bracket, parameters = node.partition("[")
            parts = base.split("::")
            if (not path.endswith(".py") or not all(part.isidentifier() for part in parts)
                    or (bracket and not parameters.endswith("]"))):
                continue
            symbol = ".".join(parts)
        # Bound work by distinct locations, not by parameter combinations.
        grouped.setdefault((path, symbol, number), []).append(index)
    return [(*key, tuple(sorted(indices))) for key, indices in grouped.items()]


def _v8_frame(line):
    return (re.fullmatch(r"at [^()]+ \((.+):([1-9]\d{0,5}):\d+\)", line)
            or re.fullmatch(r"at (?:async )?(.+):([1-9]\d{0,5}):\d+", line))


def _case_locations(cases, delta):
    # Share a location between cases without losing their report ordinals.
    grouped = {}
    for index, case in _prioritized(cases, delta):
        if isinstance(case, RustFailure):
            if case.location:
                grouped.setdefault(case.location, set()).add(index)
            continue
        # For Node, prefer the innermost V8 frame to the test declaration.
        for line in case.stack:
            match = _v8_frame(line) if len(line) <= 2048 else None
            if match and not match[1].startswith("node:"):
                grouped.setdefault((match[1], int(match[2])), set()).add(index)
        grouped.setdefault((case.path, case.line), set()).add(index)
    return [(name, None, number, tuple(sorted(indices)))
            for (name, number), indices in islice(grouped.items(), 64)]


def _line_locations(text):
    # Prefer the innermost Python frame. Keep compiler diagnostics in their
    # original order. Never interpret the diagnostic message as a command.
    frames, errors = [], []
    for line in text.splitlines():
        if len(line) > 2048:
            continue
        line = line.strip()
        frame = _FRAME.fullmatch(line)
        if frame:
            frames.append((frame[1], int(frame[2])))
            continue
        # V8 and native backtraces print the innermost frame first. Match
        # the entire location, including parentheses inside a local path.
        match = (_v8_frame(line)
                 or re.fullmatch(r"(.+\.go):([1-9]\d{0,5}) \+0x[\da-fA-F]+", line)
                 or re.fullmatch(r"thread '.+' (?:\(\d+\) )?panicked at (.+\.rs):([1-9]\d{0,5}):\d+:", line)
                 or re.fullmatch(r"-->\s+(.+):([1-9]\d{0,5}):\d+", line)
                 or re.fullmatch(r"(.+)\(([1-9]\d{0,5}),\d+\): error TS\d+:.*", line)
                 or re.fullmatch(r"((?:[A-Za-z]:)?[^:]+):([1-9]\d{0,5})(?::\d+)?:\s+.+", line))
        if match:
            errors.append((match[1], int(match[2])))
    yield from reversed(frames)
    yield from errors


def _candidates(text, report, delta):
    tests = _test_locations(report, delta, text)
    # Prefer implementation frames, but give each named test a chance before
    # a nearby line window in its file can cover several adjacent methods.
    test_lines = {name: set() for name, *_ in tests}
    lines, fallback = [], []
    if not text.startswith("{"):
        for name, number in _line_locations(text):
            if name in test_lines:
                test_lines[name].add(number)
                fallback.append((name, None, number, ()))
            else:
                lines.append((name, None, number, ()))
            if len(lines) + len(fallback) == 64:
                break
    ordered = [*tests[:1], *lines[:8], *tests[1:], *fallback, *lines[8:]]
    return ordered[:64], test_lines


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
            return tools.index.symbols(source, language, tools._check_cancelled, spans=True)
        except (IndexUnavailable, RecursionError, MemoryError):
            pass
    return None


def _preview(tools, source, start, end, target):
    if target is not None and end - start >= _PREVIEW_LINES:
        start = max(start, min(end - _PREVIEW_LINES + 1, target - _PREVIEW_LINES // 2))
    window = []
    for i, line in enumerate(io.StringIO(source, newline=""), 1):
        if i % 256 == 0:
            tools._check_cancelled()
        if i >= start:
            marker = "> " if i == target else ""
            window.append(f"{marker}{i}: " + line.rstrip("\r\n")[:min(16384, tools.config.max_output)])
        if i == end:
            break
        if len(window) == _PREVIEW_LINES:
            window.append("...")
            break
    return window


@dataclass
class _Excerpt:
    path: str
    digest: str
    target: int | None
    lines: dict

    def variants(self):
        """Keep the diagnostic line and only contiguous, complete numbered lines."""
        center = self.target or min(self.lines)
        low = high = center
        remaining = _MAX_EXCERPT_BYTES - len(self.lines[center].encode())
        choices = []
        for radius in (0, 3, _PREVIEW_LINES):
            for distance in range(1, radius + 1):
                for line in (center - distance, center + distance):
                    if line not in self.lines or line not in (low - 1, high + 1):
                        continue
                    size = len(self.lines[line].encode())
                    if size <= remaining:
                        remaining -= size
                        low, high = min(line, low), max(line, high)
            if not choices or choices[-1] != (low, high):
                choices.append((low, high))
        for low, high in reversed(choices):
            row = {"path": self.path, "start_line": low, "end_line": high,
                   "content": "".join(self.lines[n] for n in range(low, high + 1))}
            if self.target is not None:
                row["focus_line"] = self.target
            yield row


def _excerpt(tools, path, source, digest, start, end, target, hidden):
    center = target or start
    start = max(start, min(end - _PREVIEW_LINES + 1, center - _PREVIEW_LINES // 2))
    end = min(end, start + _PREVIEW_LINES - 1)
    lines = {}
    for n, line in enumerate(io.StringIO(source, newline=""), 1):
        if n % 256 == 0:
            tools._check_cancelled()
        if n >= start:
            display = f"{n}: " + line
            if (len(display.encode()) <= _MAX_EXCERPT_BYTES
                    and (not hidden or mask_check_paths(line, hidden, plain_text=True) == line)):
                lines[n] = display
        if n == end:
            break
    return _Excerpt(path, digest, target, lines) if center in lines else None


def fit_excerpts(tools, excerpts, records, editable, fit):
    """Admit diagnostic lines before spending spare bytes on surrounding code.

    fit returns a projected request or None. No trial can authorize edits, evict
    a live version, or change the scopes saved for the conversation.
    """
    versions = tools.read_versions
    accepted, directories, expansions = [], [], []
    included = set()
    selected = None
    for (index, number), excerpt in excerpts.items():
        tools._check_cancelled()
        # Different suites can fail at the same line. Keep both reports' hints,
        # but reserve space for the code only once, after it actually fits.
        location = excerpt.path, excerpt.target or min(excerpt.lines)
        if location in included:
            continue
        try:
            parts = tools._parts(excerpt.path)
            scopes = [*directories, parts[:-1]]
            more = tools.instructions.additional_context(records, scopes)
        except (OSError, ToolError, ValueError):
            continue
        pending = copy.deepcopy(versions) if editable else versions
        identity = pending.remember(parts, excerpt.digest) if editable else None
        choices = []
        for item in excerpt.variants():
            item["suggestion_1based"] = number
            if identity:
                item["read_id"] = identity
            if redact(item, tools.config.secrets) == item:
                choices.append((index, item))
        if not choices:
            continue
        rows = [*accepted, choices.pop()]
        projected = fit(rows, more)
        if projected is not None:
            selected = projected, more
            accepted, directories, versions = rows, scopes, pending
            expansions.append(choices)
            included.add(location)
    if selected is None:
        return None
    projected, more = selected
    for i, choices in enumerate(expansions):
        for item in choices:
            rows = [*accepted[:i], item, *accepted[i + 1:]]
            trial = fit(rows, more)
            if trial is not None:
                accepted, projected = rows, trial
                break
    try:
        if tools.jobs.unsettled() or tools.instructions.additional_context(records, directories) != more:
            return None
        for _, item in accepted:
            tools._parts(item["path"])
    except (OSError, ToolError, ValueError):
        return None
    tools._check_cancelled()
    return projected, versions, more


@dataclass
class _Finding:
    path: str
    positions: tuple
    args: dict | None = None
    window: list | None = None
    status: str | None = None
    excerpt: _Excerpt | None = None


def diagnostic_locations(config, result, hidden=None):
    """Parse a complete result into inert candidates. No workspace reads or versions."""
    if not result.get("returncode") or not (text := complete_output(result)):
        return None
    if hidden is None:
        hidden = absolute_check_paths(chain.from_iterable(config.checks))
    text = mask_check_paths(redact(text, config.secrets), hidden, plain_text=True)
    safe = {**result, "output": text}
    if text.startswith("{"):
        # Complete, validated counts may contain only some case names. Use
        # those for navigation without making the failure list comparable.
        report, cases = comparison_report(safe), ()
    else:
        report, cases = failure_details(safe)
    delta = result.get("failure_delta")
    if cases:
        return _case_locations(cases, delta), {}
    if result["returncode"] == 101 and has_test_run(text):
        return None  # Inconsistent test reports can contain arbitrary captured output.
    return _candidates(text, report, delta)


def _batch_candidates(tools, checks, hidden, prepared):
    """Share one scan across reports, taking one candidate per check in turn."""
    groups = []
    for index, (_, cwd), result in checks:
        tools._check_cancelled()
        locations = prepared.get(index) or diagnostic_locations(tools.config, result, hidden)
        if not locations:
            continue
        candidates, test_lines = locations
        groups.append([(index, cwd, test_lines, candidate) for candidate in candidates])
    for group in zip_longest(*groups):
        yield from (item for item in group if item is not None)


def _inspect_checks(tools, checks, *, preview=False, source_paths=(), prepared=None):
    """At most four files, four reads and four verified name discrepancies across the batch."""
    if not tools.config.tool_enabled("read_file"):
        return []
    secrets = tools.config.secrets
    # A failing command may name the private driver of a different check,
    # even one that succeeded or was not run in this batch.
    checks = tuple(checks)
    commands = chain(tools.config.checks, (command[0] for _, command, _ in checks))
    hidden = absolute_check_paths(chain.from_iterable(commands))
    sampled = {i for i, _, result in checks if result.get("output_truncated")}
    candidates = _batch_candidates(tools, checks, hidden, prepared or {})
    files, symbols, rows, covered = {}, {}, [], []
    discrepancies = 0
    for index, cwd, test_lines, (name, symbol, number, positions) in islice(candidates, 64):
        tools._check_cancelled()
        path = _workspace_path(tools.root.path, cwd, name)
        if (not path or (path not in files and len(files) >= 4)
                or redact(path, secrets) != path or redact(symbol, secrets) != symbol):
            continue
        allowed = any(path.startswith(p) if p.endswith("/") else path == p for p in source_paths)
        if index in sampled and (not allowed or not tools.config.tool_enabled("read_log")):
            continue
        try:
            if path not in files:
                files[path] = None
                if any(Path(item) == tools.root.path / path for item in hidden):
                    continue
                tools.policy.check_text(path)
                raw, source = tools._read_validated(path, scan_limit=MAX_FILE)
                if any(secret in source for secret in secrets):
                    continue
                # Count physical lines without allocating up to half a million strings.
                total = source.count("\n") + source.count("\r") - source.count("\r\n")
                digest = hashlib.sha256(raw).hexdigest() if allowed else None
                files[path] = source, total + int(bool(source) and not source.endswith(("\r", "\n"))), digest
            if files[path] is None:
                continue
            source, total, digest = files[path]
            bounds = None
            args = {"path": path}
            if symbol:
                if len(symbol.encode()) > 1024:
                    continue
                if path not in symbols:
                    symbols[path] = _declarations(tools, path, source)
                if symbols[path] is None:
                    continue  # Parse failure is not evidence of an absent definition.
                matches = [row for row in symbols[path] if row["name"] == symbol]
                if len(matches) != 1 or matches[0]["kind"] != "function":
                    if number is None and discrepancies < 4:
                        tools._parts(path)
                        status = "ambiguous_in_file" if len(matches) > 1 else "not_declared_in_file"
                        rows.append((index, _Finding(path, positions, status=status)))
                        discrepancies += 1
                    continue
                start, end = matches[0]["start_line"], matches[0]["end_line"]
                if number is not None and not start <= number <= end:
                    continue
                if number is None:
                    targets = [n for n in test_lines[name] if start <= n <= end]
                    if len(targets) == 1:
                        number = targets[0]
                if (number is not None and end - start >= _PREVIEW_LINES
                        and enclosing_symbol(symbols[path], number) == matches[0]):
                    args["symbol_line"] = number
                else:
                    args["symbol"] = symbol
            elif number <= total:
                start, end = max(1, number - 3), min(total, number + 3)
                # Keep the local preview and deduplication centered on the
                # actual failure, even for a function hundreds of lines long.
                if (start > 1 or end < total) and path not in symbols:
                    symbols[path] = _declarations(tools, path, source)
                inner = enclosing_symbol(symbols.get(path) or (), number)
                if (inner and inner["kind"] == "function"
                        and (inner["start_line"] < start or inner["end_line"] > end)
                        and inner["name"].isprintable() and redact(inner["name"], secrets) == inner["name"]):
                    args["symbol_line"] = number
                    bounds = inner["start_line"], inner["end_line"]
                else:
                    args.update(offset=start, limit=end - start + 1)
            else:
                continue
            if any(i == index and p == path and lo <= (number or start) <= hi for i, p, lo, hi in covered):
                continue
            window = _preview(tools, source, start, end, number) if preview else []
            excerpt = _excerpt(tools, path, source, digest, *(bounds or (start, end)), number, hidden) if digest else None
            tools._parts(path)
        except (OSError, ValueError, ToolError):
            continue
        rows.append((index, _Finding(path, positions, args, window, excerpt=excerpt)))
        covered.append((index, path, start, end))
        if len(covered) == 4:
            break
    tools._check_cancelled()
    try:
        tools.policy.reload()
    except (OSError, ValueError):
        return []
    return [(i, row) for i, row in rows if not tools.policy.excluded(PurePosixPath(row.path).parts)]


def _inspect(tools, command, result, *, preview=False):
    return [row for _, row in _inspect_checks(tools, [(0, command, result)], preview=preview)]


def locations(tools, command, result, *, preview=False):
    """Only directly usable read_file arguments. No read ID or execution."""
    return [(row.args, row.window) for row in _inspect(tools, command, result, preview=preview) if row.args]


def batch_suggestions(tools, checks, *, excerpts=None, prepared=None):
    """Keep suggestion ordinals local to the tool result that owns each diagnostic."""
    grouped = {}
    paths = tools.config.check_source_paths if excerpts is not None else ()
    for index, row in _inspect_checks(tools, checks, source_paths=paths, prepared=prepared):
        reads, links = grouped.setdefault(index, ([], []))
        if row.args:
            reads.append(row.args)
            if row.excerpt:
                excerpts[index, len(reads)] = row.excerpt
        if row.positions:
            link = {"status": row.status} if row.status else {"suggestion_1based": len(reads)}
            if isinstance(row.positions[0], tuple):
                links.append({"backend_case_pairs_1based": [list(p) for p in row.positions], **link})
            else:
                links.append({"positions_1based": list(row.positions), **link})
    return {index: list(_options(*group)) for index, group in grouped.items()}


def suggestions(tools, command, result, *, excerpts=None):
    sources = {} if excerpts is not None else None
    options = batch_suggestions(tools, [(0, command, result)], excerpts=sources)
    if sources:
        excerpts.update({number: item for (_, number), item in sources.items()})
    yield from options.get(0, ())


def _options(reads, links):
    """Try full report links first. Never link to a suggestion removed for space."""
    scope = {"source_scope": "Current workspace only. External tests or earlier versions may differ."}
    if links:
        if not reads:
            for count in range(len(links), 0, -1):
                yield {**scope, "failure_sources": links[:count]}
            return
        yield {**scope, "suggested_read_file": reads, "failure_sources": links}
    for count in range(len(reads), 0, -1):
        yield {**scope, "suggested_read_file": reads[:count]}


def display(tools, command, result):
    if not tools.config.tool_enabled("read_file"):
        raise ValueError("read_file is disabled")
    rows = _inspect(tools, command, result, preview=True)
    if not rows:
        raise ValueError("没有可定位的工作区源码，请用 /repro show 查看检查输出。")
    parts = ["当前工作区源码 · 仅本地预览，外部测试或历史版本可能不同"]
    for row in rows:
        heading = row.path
        if row.positions:
            if isinstance(row.positions[0], tuple):
                label = "、".join(f"第 {b} 组第 {i} 项" for b, i in row.positions[:8])
            else:
                numbers = "、".join(map(str, row.positions[:8]))
                label = f"报告第 {numbers} 项"
            if len(row.positions) > 8:
                label += f" 等共 {len(row.positions)} 项"
            heading = f"{label} · {heading}"
        if row.status:
            note = "当前文件中存在多个同名声明" if row.status == "ambiguous_in_file" else "当前文件未声明对应的测试函数"
            parts.append("\n" + heading + " · " + note)
        else:
            parts.append("\n" + heading + (" · " + row.args["symbol"] if "symbol" in row.args else ""))
            parts.extend(row.window)
    value = terminal_text(redact("\n".join(parts), tools.config.secrets)).encode()
    cap = min(16384, tools.config.max_output)
    if len(value) > cap:
        value = value[:cap - 4] + b"\n..."
    return value.decode("utf-8", errors="ignore")
