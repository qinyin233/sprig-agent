"""Keep the best literal name/path matches within a serialized output budget."""

from dataclasses import dataclass
import heapq
import io
import json

from .search import MAX_READ_RANGES, normalize_read_ranges

MAX_MAP_SOURCE_LINES = 32


def encoded_size(value):
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def match_score(value, query, separator="."):
    folded = value.casefold()
    leaf = folded.rsplit(separator, 1)[-1]
    if folded == query or leaf == query:
        return 3
    if folded.startswith(query) or leaf.startswith(query):
        return 2
    return int(query in folded)


def _one_typo(left, right):
    """One insertion, deletion, substitution or adjacent transposition in linear time."""
    if len(left) > len(right):
        left, right = right, left
    if len(right) - len(left) > 1:
        return False
    for i, (a, b) in enumerate(zip(left, right)):
        if a == b:
            continue
        if len(left) < len(right):
            return left[i:] == right[i + 1:]
        if left[i + 1:] == right[i + 1:]:
            return True
        return left[i:i + 2] == right[i:i + 2][::-1] and left[i + 2:] == right[i + 2:]
    return len(right) > len(left)


def nearby_symbols(records, symbol, check_cancelled):
    """Only suggest. A guessed name must never select a source range or grant a read ID."""
    query = symbol.partition("(")[0].strip().replace("::", ".").rsplit(".", 1)[-1].strip()
    query = query.removeprefix("async ").removeprefix("def ").removeprefix("class ").strip().casefold()
    if not query:
        return
    exact = False
    for item in records:
        check_cancelled()
        if match_score(item["name"].replace("::", "."), query) == 3:
            exact = True
            yield item
    if exact or not 5 <= len(query) <= 96 or not query.isidentifier():
        return
    for item in records:
        check_cancelled()
        leaf = item["name"].replace("::", ".").rsplit(".", 1)[-1].casefold()
        if _one_typo(query, leaf):
            yield item


def source_windows(symbol, calls, text, check_cancelled):
    """Prefer the declaration, then whole visible call spans from this revision."""
    declaration, metadata, limited = [], {}, False
    if symbol:
        start, stop = symbol["start_line"], symbol["end_line"]
        end = min(stop, start + MAX_MAP_SOURCE_LINES - 1)
        declaration = [[start, end]]
        limited = end != stop
        metadata.update(symbol=symbol["name"], symbol_start_line=start, symbol_end_line=stop,
                        symbol_complete=not limited)
    ranges = declaration
    for call in calls:
        check_cancelled()
        start = call["line"]
        end = call.get("end_line", start)
        if any(a <= start and end <= b for a, b in ranges):
            continue
        if len(ranges) == MAX_READ_RANGES or end - start >= MAX_MAP_SOURCE_LINES:
            limited = True
            continue
        merged = normalize_read_ranges([*ranges, [start, end]])
        if sum(b - a + 1 for a, b in merged) <= MAX_MAP_SOURCE_LINES:
            ranges = merged
        else:
            limited = True
    if not ranges:
        return
    # A matching import explains the local spelling but must never displace
    # the declaration or caller. Try the unexpanded ranges on any overflow.
    expanded = ranges
    for call in calls:
        check_cancelled()
        if "import_line" not in call or not any(
                a <= call["line"] and call.get("end_line", call["line"]) <= b for a, b in ranges):
            continue
        start = call["import_line"]
        end = call.get("import_end_line", start)
        if any(a <= start and end <= b for a, b in expanded):
            continue
        if len(expanded) < MAX_READ_RANGES and end - start < MAX_MAP_SOURCE_LINES:
            merged = normalize_read_ranges([*expanded, [start, end]])
            if sum(b - a + 1 for a, b in merged) <= MAX_MAP_SOURCE_LINES:
                expanded = merged
                continue
        limited = True
    if expanded != ranges:
        yield expanded, metadata, limited
        limited = True
    yield ranges, metadata, limited

    # Only measure lines on overflow. Drop large callers before small ones,
    # leaving the original declaration available even for overlapping spans.
    if ranges == declaration or (len(ranges) == 1 and not declaration):
        return
    costs = {i: 0 for a, b in ranges for i in range(a, b + 1)}
    for number, line in enumerate(io.StringIO(text, newline=""), 1):
        if number % 256 == 0:
            check_cancelled()
        if number in costs:
            costs[number] = encoded_size(line)
        if number == ranges[-1][1]:
            break
    callers = [pair for pair in ranges if not symbol or not pair[0] <= symbol["start_line"] <= pair[1]]
    for pair in sorted(callers, key=lambda p: sum(costs[i] for i in range(p[0], p[1] + 1)), reverse=True):
        ranges = [span for span in ranges if span != pair]
        if ranges:
            yield ranges, metadata, True
    if declaration and ranges != declaration:
        yield declaration, metadata, True


@dataclass
class Candidate:
    score: int
    record: dict
    matches: int
    size: int

    def __lt__(self, other):
        # The heap root is the worst candidate; ties prefer path then line.
        if self.score != other.score:
            return self.score < other.score
        if self.record["path"] != other.record["path"]:
            return self.record["path"] > other.record["path"]
        return (self.line, self.column) > (other.line, other.column)

    @property
    def line(self):
        symbols = self.record.get("symbols", [])
        return symbols[0]["line"] if symbols else 0

    @property
    def column(self):
        symbols = self.record.get("symbols", [])
        return symbols[0].get("column", 0) if symbols else 0


class MapSelection:
    def __init__(self, max_output, measure=encoded_size, *, include_calls=False, include_source=False):
        self.heap = []
        self.groups = {}
        self.size = 0
        self.measure = measure
        self.include_calls = include_calls
        self.include_source = include_source
        self.extra = {"calls_are_syntactic": True} if include_calls else {}
        if include_source:
            self.extra.update(output_mode="symbol_windows", source_limited=False)
        # At most 5,000 files can be visited. Reserve the complete envelope.
        self.budget = max_output - measure({"files": [], "truncated": False, "matched_files": 5000, **self.extra})
        self.truncated = False
        self.matched_files = 0

    def add(self, record, query, check_cancelled):
        path_score = match_score(record["path"], query, "/")
        if "symbols" in record:
            matches = []
            for symbol in record["symbols"]:
                check_cancelled()
                name = symbol.get("imported_name", symbol["name"])
                if self.include_calls or self.include_source:
                    name = name.replace("::", ".").replace("r#", "")
                score = max(path_score, match_score(name, query))
                if score:
                    if self.include_calls:
                        score = score * 2 + (symbol.get("kind") != "call")
                    matches.append((score, symbol))
            if matches:
                self.matched_files += 1
                for score, symbol in matches:
                    check_cancelled()
                    self._keep(score, {"path": record["path"], "symbols": [symbol], "symbols_filtered": True}, len(matches))
            elif path_score:
                self.matched_files += 1
                self._keep(path_score, {"path": record["path"], "symbols": [], "symbols_filtered": True}, 0)
        elif path_score:
            self.matched_files += 1
            self._keep(path_score, record, 0)
        if record.get("symbols_unavailable"):
            # A failed parse cannot establish that no declaration matches.
            self.truncated = True

    def _keep(self, score, record, matches):
        path = record["path"]
        count, header = self.groups.get(path, (0, 0))
        if matches:
            # Every symbol pays for one separator, including the separator
            # between files. The path and truncation flag are shared.
            if not count:
                header = self.measure({**record, "symbols": [], "symbols_truncated": True})
            size = self.measure(record["symbols"][0]) + 2
        else:
            size = self.measure(record) + 2
        if size + header > self.budget:
            self.truncated = True
            return
        heapq.heappush(self.heap, Candidate(score, record, matches, size))
        if matches:
            self.groups[path] = count + 1, header
            if not count:
                self.size += header
        self.size += size
        while self.size > self.budget:
            removed = heapq.heappop(self.heap)
            self.size -= removed.size
            if removed.matches:
                key = removed.record["path"]
                remaining, cost = self.groups[key]
                if remaining == 1:
                    del self.groups[key]
                    self.size -= cost
                else:
                    self.groups[key] = remaining - 1, cost
            self.truncated = True

    def result(self, incomplete, check_cancelled):
        check_cancelled()
        grouped, totals = {}, {}
        for candidate in sorted(self.heap, key=lambda item: (-item.score, item.record["path"], item.line)):
            check_cancelled()
            path = candidate.record["path"]
            if path not in grouped:
                grouped[path] = {**candidate.record, "symbols": []} if "symbols" in candidate.record else dict(candidate.record)
                totals[path] = candidate.matches
            grouped[path].get("symbols", []).extend(candidate.record.get("symbols", []))
        for path, record in grouped.items():
            if len(record.get("symbols", [])) < totals[path]:
                record["symbols_truncated"] = True
        return {"files": list(grouped.values()), "truncated": self.truncated or incomplete,
                "matched_files": self.matched_files, **self.extra}
