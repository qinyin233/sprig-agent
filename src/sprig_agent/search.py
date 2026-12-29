"""Bounded literal/RE2 search helpers; no subprocesses or runtime downloads."""

from collections import Counter, deque
import fnmatch
import io
from pathlib import PurePosixPath, PureWindowsPath
import time

from .config import redact
from .grep_arguments import ContextSides
from .syntax import IndexUnavailable

REGEX_MEMORY = 1024 * 1024
REGEX_SECONDS = 1.0
MAX_READ_RANGES = 8
MAX_RANGE_LINES = 10000
MAX_SEARCH_CONTEXT = 50
MAX_SEARCH_WINDOW_FILES = 8
MAX_WINDOW_MATCHES = 8
MAX_MATCH_SYMBOLS = 8
MAX_MATCH_SYMBOL_BYTES = 1024
WINDOW_MODES = ("windows", "symbols")


def read_window_arguments(arguments):
    """Accept the exact closed interval returned by source locations. Never guess a missing bound."""
    if "start_line" not in arguments and "end_line" not in arguments:
        return arguments
    if (not {"path", "start_line", "end_line"} <= arguments.keys()
            or arguments.keys() - {"path", "start_line", "end_line", "line_numbers", "clip_eof"}
            or arguments.get("line_numbers", True) is not True or type(arguments.get("clip_eof", False)) is not bool):
        return None
    return {"path": arguments["path"], "ranges": [[arguments["start_line"], arguments["end_line"]]],
            "clip_eof": arguments.get("clip_eof", False)}


def normalize_read_ranges(ranges):
    """Sort requested windows and merge overlaps without adding any lines."""
    if not isinstance(ranges, list) or not 1 <= len(ranges) <= MAX_READ_RANGES:
        raise ValueError("ranges requires one to eight [start, end] pairs")
    for pair in ranges:
        if (not isinstance(pair, list) or len(pair) != 2 or any(type(line) is not int for line in pair)
                or not 1 <= pair[0] <= pair[1] <= 1000000):
            raise ValueError("ranges requires inclusive [start, end] pairs with 1 <= start <= end <= 1000000")
    selected = []
    for start, end in sorted(ranges):
        if selected and start <= selected[-1][1]:
            selected[-1][1] = max(selected[-1][1], end)
        else:
            selected.append([start, end])
    if sum(end - start + 1 for start, end in selected) > MAX_RANGE_LINES:
        raise ValueError("ranges selects more than 10000 lines; request fewer lines")
    return selected


def ranges_before_eof(ranges, total_lines):
    return [[start, min(end, total_lines)] for start, end in ranges if start <= total_lines]


def source_window_mode(name, arguments):
    if name == "project_map" and arguments.get("include_source") is True:
        return "symbol_windows"
    if name in {"grep", "search"} and arguments.get("output_mode") in WINDOW_MODES:
        return arguments["output_mode"]
    return None


def source_window_rows(arguments, result, mode):
    """Correlate bounded source windows with their original path scope."""
    if result.get("output_mode") != mode:
        return ()
    return _scoped_rows(arguments, result.get("files"))


def match_read_rows(arguments, result):
    """Versions are usable only alongside visible matching lines from the same result."""
    hits = result.get("matches")
    if (arguments.get("output_mode", "content") != "content" or result.get("output_mode", "content") != "content"
            or not isinstance(hits, list) or not 1 <= len(hits) <= 1000):
        return ()
    paths = {hit["path"] for hit in hits if isinstance(hit, dict) and isinstance(hit.get("path"), str)
             and type(hit.get("line")) is int and hit["line"] > 0 and isinstance(hit.get("text"), str)}
    return [row for row in _scoped_rows(arguments, result.get("match_reads")) if row["path"] in paths]


def enclosing_symbol(records, line):
    """Find a unique innermost declaration, avoiding a guess between siblings."""
    enclosing = [item for item in records if item["start_line"] <= line <= item["end_line"]]
    if not enclosing:
        return None
    start = max(item["start_line"] for item in enclosing)
    end = min(item["end_line"] for item in enclosing)
    inner = [item for item in enclosing if item["start_line"] == start and item["end_line"] == end]
    if len(inner) != 1:
        return None
    selected = inner[0]
    # A one-line function can start on the closing line of its sibling.
    # Its line span looks nested, but its qualified name is unrelated.
    if start == end and any(item is not selected and line in (item["start_line"], item["end_line"])
                            and not selected["name"].startswith(item["name"] + ".") for item in enclosing):
        return None
    return selected


def declarations_for_hits(text, language, lines, index, secrets, check_cancelled):
    """Correlate physical lines with unique, readable declarations of this snapshot."""
    check_cancelled()
    try:
        records = index.symbols(text, language, check_cancelled, spans=True)
    except (IndexUnavailable, RecursionError, MemoryError):
        return {}
    check_cancelled()
    if not records:
        return {}
    counts = Counter(item["name"] for item in records)
    locations = Counter((item["name"], item["line"]) for item in records)
    declarations = {}
    for line in lines:
        check_cancelled()
        inner = enclosing_symbol(records, line)
        if inner is None:
            continue
        name, definition = inner["name"], inner["line"]
        if locations[name, definition] != 1 or not name.isprintable() or redact(name, secrets) != name:
            continue
        row = {"symbol": name, "start_line": inner["start_line"], "end_line": inner["end_line"]}
        if counts[name] > 1:
            row["symbol_line"] = definition
        declarations[line] = row
    return declarations


def match_symbols(sources, hits, index, secrets, check_cancelled):
    """Key each optional navigation hint to a hit that must survive final paging."""
    hints = {}
    for path, (language, text) in sources.items():
        lines = [hit["line"] for hit in hits if hit["path"] == path][:MAX_MATCH_SYMBOLS]
        seen = set()
        for line, row in declarations_for_hits(text, language, lines, index, secrets, check_cancelled).items():
            key = row["symbol"], row.get("symbol_line")
            if key not in seen:
                seen.add(key)
                hints[path, line] = {"path": path, **row}
    return hints


def _expanded_windows(prefixes, declarations):
    """Keep the requested hit windows, adding whole declarations while they fit."""
    base = prefixes[-1][1]
    groups = {}
    for line, _ in prefixes:
        row = declarations.get(line, {})
        span = (row["start_line"], row["end_line"]) if row else None
        groups.setdefault(span, {**row, "lines": []})["lines"].append(line)
    # Every expansion overlaps a base range, so the union still has at most
    # eight ranges. Remove the longest expansions first on budget pressure.
    spans = sorted((span for span in groups if span), key=lambda pair: pair[1] - pair[0])
    previous = None
    while True:
        ranges = []
        for start, end in sorted([*base, *map(list, spans)]):
            if ranges and start <= ranges[-1][1] + 1:
                ranges[-1][1] = max(ranges[-1][1], end)
            else:
                ranges.append([start, end])
        if ranges != previous and sum(b - a + 1 for a, b in ranges) <= MAX_RANGE_LINES:
            hits = []
            for span, group in groups.items():
                if span:
                    complete = any(a <= span[0] and span[1] <= b for a, b in ranges)
                    group = {**group, "symbol_complete": complete}
                hits.append(group)
            yield ranges, hits
            previous = ranges
        if not spans:
            break
        spans.pop()
    if any(span is not None for span in groups):
        # Even the symbol names may be too large. Retain all hit coordinates.
        yield base, [{"lines": [line for line, _ in prefixes]}]


def search_pages(prefixes, *, single_file, declarations):
    """Prefer a complete declaration over extra hits that displace its body."""
    count = len(prefixes)
    if declarations is None:
        while True:
            yield count, prefixes[count - 1][1] if count else [], None
            if count <= 1:
                return
            count = count // 2 if single_file else count - 1

    partial = []
    for kept in range(count, 0, -1):
        for ranges, hits in _expanded_windows(prefixes[:kept], declarations):
            known = [hit["symbol_complete"] for hit in hits if "symbol_complete" in hit]
            if known and all(known):
                yield kept, ranges, hits
            else:
                partial.append((kept, ranges, hits))
    yield from partial


def window_reader(text, check_cancelled):
    """Reuse physical line boundaries across budget retries on one snapshot."""
    source = io.StringIO(text, newline="")
    # Only range boundaries are retained, never one entry per file line.
    offsets = {1: 0}

    def read(ranges):
        for start, end in ranges:
            nearest = max(line for line in offsets if line <= start)
            source.seek(offsets[nearest])
            for line in range(nearest, start):
                if line % 256 == 0:
                    check_cancelled()
                if not source.readline():
                    return
            offsets[start] = source.tell()
            for number in range(start, end + 1):
                line = source.readline()
                if not line:
                    return
                yield number, line
            offsets[end + 1] = source.tell()

    return read


def _scoped_rows(arguments, rows):
    if "dir_path" in arguments and "path" in arguments:
        return ()
    scope = arguments.get("path", arguments.get("dir_path", "."))
    if not isinstance(scope, str) or not isinstance(rows, list) or len(rows) > MAX_SEARCH_WINDOW_FILES:
        return ()
    scope = PurePosixPath(scope)
    paths = set()
    for row in rows:
        path = row.get("path") if isinstance(row, dict) else None
        if not isinstance(path, str):
            return ()
        parts = PurePosixPath(path)
        if parts in paths or parts.is_absolute() or ".." in parts.parts or not parts.is_relative_to(scope):
            return ()
        paths.add(parts)
    return rows


class RegexBudgetExceeded(Exception):
    """Stop the entire search, preserving only already complete match records."""


class RegexMatcher:
    """One uncached non-backtracking pattern per search, checked between lines."""

    def __init__(self, query, ignore_case, check_cancelled):
        import re2

        self.check_cancelled = check_cancelled
        check_cancelled()
        started = time.perf_counter()
        options = re2.Options()
        options.max_mem = REGEX_MEMORY
        options.log_errors = False  # Native parse errors can otherwise print the query.
        options.never_capture = True  # Only the whole match is needed.
        options.case_sensitive = not ignore_case
        try:
            # Use the locked binding's native byte offsets directly: public
            # compile() caches 128 patterns, and search() builds unused captures
            # and Unicode offsets. Keep pattern/native caches call-local instead.
            self.pattern = re2._re2.RE2(query.encode("utf-8"), options)
            if not self.pattern.ok():
                raise ValueError("invalid, unsupported, or too complex RE2 pattern")
        except (re2.error, UnicodeError):
            raise ValueError("invalid, unsupported, or too complex RE2 pattern") from None
        finally:
            check_cancelled()
        self.elapsed = time.perf_counter() - started
        self.anchor = re2._re2.RE2.Anchor.UNANCHORED

    def _search(self, line):
        encoded = line.encode("utf-8")
        return self.pattern.Match(self.anchor, encoded, 0, len(encoded))[0][0]

    def __call__(self, line):
        return self.find_byte(line) >= 0

    def find_byte(self, line):
        self.check_cancelled()
        if self.elapsed >= REGEX_SECONDS:
            raise RegexBudgetExceeded
        started = time.perf_counter()
        try:
            found = self._search(line)
        finally:
            self.elapsed += time.perf_counter() - started
            self.check_cancelled()
        # This is a cooperative work budget, not preemption of a native call.
        # RE2 also bounds pattern resources; Tools bounds the full input file.
        if self.elapsed >= REGEX_SECONDS:
            raise RegexBudgetExceeded
        return found


def match_byte_offset(text, number, query, ignore_case, matcher, check_cancelled):
    """Locate a hit that could not fit as a full line. Only recheck that line."""
    start = 0
    for current, line in enumerate(io.StringIO(text, newline=""), 1):
        if current % 256 == 0:
            check_cancelled()
        if current != number:
            start += len(line.encode("utf-8"))
            continue
        check_cancelled()
        line = line.rstrip("\r\n")
        if matcher is not None:
            # Use the same RE2 budget, including time already spent scanning.
            pos = matcher.find_byte(line)
            return start + pos if pos >= 0 else None
        if not ignore_case:
            pos = line.encode("utf-8").find(query.encode("utf-8"))
            return start + pos if pos >= 0 else None
        pos = line.casefold().find(query.casefold())
        if pos < 0:
            return None
        if line.isascii():
            return start + pos
        # A folded match can start inside an expansion such as ß -> ss.
        # Map it back to the start of the original code point without a table.
        for index in range(0, len(line), 4096):
            check_cancelled()
            chunk = line[index:index + 4096]
            width = len(chunk.casefold())
            if pos < width:
                for char in chunk:
                    pos -= len(char.casefold())
                    if pos < 0:
                        return start
                    start += len(char.encode("utf-8"))
            pos -= width
            start += len(chunk.encode("utf-8"))
        break
    return None


class FileGlob:
    """Match a basename, or workspace-relative components with whole-part **."""

    def __init__(self, pattern):
        if not isinstance(pattern, str) or not pattern:
            raise ValueError("glob needs one nonempty string, e.g. '*.py' or 'src/**/*.py'")
        if len(pattern) > 256 or any(ord(char) < 32 or ord(char) == 127 or 0xd800 <= ord(char) <= 0xdfff
                                     for char in pattern) or len(pattern.encode("utf-8")) > 256:
            raise ValueError("glob allows up to 256 UTF-8 bytes without control characters")
        if pattern.startswith("/") or PureWindowsPath(pattern).drive:
            raise ValueError("glob must be relative, e.g. 'src/**/*.py'. Omit drive and leading slash")
        if "\\" in pattern:
            raise ValueError("glob uses forward slashes on all platforms, e.g. 'src/**/*.py'")
        if pattern.startswith("!"):
            raise ValueError("glob does not support negation. Specify one positive pattern, e.g. '*.py'")
        self.parts = pattern.split("/")
        if len(self.parts) > 32:
            raise ValueError("glob allows at most 32 components. Use ** for recursive matching")
        if any(part in {"", ".", ".."} for part in self.parts):
            raise ValueError("glob must not include empty components, . or .. in the path. Omit './' and trailing slashes")

    def matches(self, parts):
        if len(self.parts) == 1:
            return fnmatch.fnmatchcase(parts[-1], self.parts[0])
        possible = {0}
        for pattern in self.parts:
            if not possible:
                return False
            if pattern == "**":
                possible = set(range(min(possible), len(parts) + 1))
            else:
                possible = {index + 1 for index in possible
                            if index < len(parts) and fnmatch.fnmatchcase(parts[index], pattern)}
        return len(parts) in possible

    def could_descend(self, parts):
        """Whether a directory prefix can contain a future matching file."""
        if len(self.parts) == 1:
            return True  # Basename patterns apply at any depth.
        possible = {0}
        for pattern in self.parts:
            if not possible:
                return False
            if len(parts) in possible:
                return True  # Remaining pattern parts can consume a file suffix.
            if pattern == "**":
                possible = set(range(min(possible), len(parts) + 1))
            else:
                possible = {index + 1 for index in possible
                            if index < len(parts) and fnmatch.fnmatchcase(parts[index], pattern)}
        return self.parts[-1] == "**" and len(parts) in possible


class SharedSearchContext:
    """Keep the union of adjacent physical windows, including after a page shrinks."""

    def __init__(self):
        self.trailing = {}

    @staticmethod
    def propose(rows, row):
        # Windows arrive in line order, with fixed bounds, from one verified
        # snapshot per path. Only the last accepted row can overlap a new one.
        if not rows or rows[-1]["path"] != row["path"]:
            return None, row
        prev = rows[-1]
        gap = row["line"] - prev["line"] - 1
        before = row["before"]
        keep = max(0, gap - len(prev["after"]))
        if keep < len(before):
            row = {**row, "before": before[len(before) - keep:]}
        if gap < len(prev["after"]):
            return {**prev, "after": prev["after"][:gap]}, row
        return None, row

    def shorten(self, rows, shortened):
        # Only commit after the next match fits. Earlier rows never borrow
        # lines from an oversized hit that might be skipped.
        prev = rows[-1]
        self.trailing[prev["path"], prev["line"]] = prev["after"]
        rows[-1] = shortened

    def restore_tail(self, rows):
        if rows:
            last = rows[-1]
            after = self.trailing.get((last["path"], last["line"]))
            if after is not None:
                rows[-1] = {**last, "after": after}
        return rows


def matching_lines(text, query, ignore_case, context, check_cancelled, matcher=None, *, start_line=1):
    """Preserve physical CR/LF lines with bounded look-behind and pending matches."""
    needle = query.casefold() if ignore_case else query
    if not context:
        # Ordinary searches do not allocate or maintain context queues.
        for number, line in enumerate(io.StringIO(text, newline=""), 1):
            check_cancelled()
            if number < start_line:
                continue
            line = line.rstrip("\r\n")
            if (matcher(line) if matcher is not None else
                    needle in (line.casefold() if ignore_case else line)):
                yield {"line": number, "text": line}
        return
    before, after = context if isinstance(context, ContextSides) else (context, context)
    previous, pending = deque(maxlen=before), deque()
    for number, line in enumerate(io.StringIO(text, newline=""), 1):
        check_cancelled()
        line = line.rstrip("\r\n")
        for record in pending:
            record["after"].append(line)
        if pending and len(pending[0]["after"]) == after:
            yield pending.popleft()
        if number >= start_line and (matcher(line) if matcher is not None else
                                     needle in (line.casefold() if ignore_case else line)):
            record = {"line": number, "text": line, "before": list(previous), "after": []}
            if after:
                pending.append(record)
            else:
                yield record
        previous.append(line)
    for record in pending:
        check_cancelled()
        yield record


def match_window_prefixes(matches, limit):
    """Record bounded prefixes and the first omitted match's physical line."""
    ranges, prefixes, lines = [], [], 0
    for match in matches:
        number = match["line"]
        start = number - len(match.get("before", ()))
        end = number + len(match.get("after", ()))
        adjacent = bool(ranges) and start <= ranges[-1][1] + 1
        added = max(0, end - ranges[-1][1]) if adjacent else end - start + 1
        if (len(prefixes) == limit or lines + added > MAX_RANGE_LINES
                or (not adjacent and len(ranges) == MAX_READ_RANGES)):
            return prefixes, number
        if adjacent:
            ranges = [*ranges[:-1], [ranges[-1][0], max(ranges[-1][1], end)]]
        else:
            ranges = [*ranges, [start, end]]
        lines += added
        prefixes.append((number, ranges))
    return prefixes, None
