"""Bounded literal/RE2 search helpers; no subprocesses or runtime downloads."""

from collections import Counter, deque
import fnmatch
import io
from pathlib import PurePosixPath
import time

from .config import redact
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
    if name in {"grep", "search"} and arguments.get("output_mode") == "windows":
        return "windows"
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


def match_symbols(sources, hits, index, secrets, check_cancelled):
    """Key each optional navigation hint to a hit that must survive final paging."""
    hints = {}
    for path, (language, text) in sources.items():
        check_cancelled()
        try:
            records = index.symbols(text, language, check_cancelled, spans=True)
        except (IndexUnavailable, RecursionError, MemoryError):
            continue
        check_cancelled()
        if not records:
            continue
        counts = Counter(item["name"] for item in records)
        locations = Counter((item["name"], item["line"]) for item in records)
        lines = [hit["line"] for hit in hits if hit["path"] == path]
        seen = set()
        for line in lines[:MAX_MATCH_SYMBOLS]:
            check_cancelled()
            inner = enclosing_symbol(records, line)
            if inner is None:
                continue
            name, definition = inner["name"], inner["line"]
            key = (name, definition)
            if key in seen or locations[key] != 1 or not name.isprintable() or redact(name, secrets) != name:
                continue
            seen.add(key)
            hint = {"path": path, "symbol": name, "start_line": inner["start_line"], "end_line": inner["end_line"]}
            if counts[name] > 1:
                hint["symbol_line"] = definition
            hints[path, line] = hint
    return hints


def _scoped_rows(arguments, rows):
    scope = arguments.get("path", ".")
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
        if (not isinstance(pattern, str) or not pattern or len(pattern.encode("utf-8")) > 256
                or pattern.startswith(("/", "!")) or "\\" in pattern
                or any(ord(char) < 32 or ord(char) == 127 for char in pattern)):
            raise ValueError("glob must be a relative pattern of at most 256 UTF-8 bytes")
        self.parts = pattern.split("/")
        if len(self.parts) > 32 or any(part in {"", ".", ".."} for part in self.parts):
            raise ValueError("glob must have at most 32 nonempty components without . or ..")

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
    previous, pending = deque(maxlen=context), deque()
    for number, line in enumerate(io.StringIO(text, newline=""), 1):
        check_cancelled()
        line = line.rstrip("\r\n")
        for record in pending:
            record["after"].append(line)
        if pending and len(pending[0]["after"]) == context:
            yield pending.popleft()
        if number >= start_line and (matcher(line) if matcher is not None else
                                     needle in (line.casefold() if ignore_case else line)):
            pending.append({"line": number, "text": line, "before": list(previous), "after": []})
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
