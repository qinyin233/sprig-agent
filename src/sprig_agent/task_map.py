"""Choose useful declarations when a task's unfiltered map would overflow."""

from collections import Counter
from dataclasses import dataclass
from math import log2
import re

from .imported_calls import rank_imports
from .script_links import LANGUAGES as SCRIPT_LANGUAGES, references as script_references
from .syntax import IndexUnavailable


# In addition to the ordinary discovery limits. Keep source only for this
# sweep, never in the index. Only an overflowing map needs call-site parses.
MAX_CANDIDATES = 8192
MAX_CALL_FILES = 256
MAX_CALL_BYTES = 2 * 1024 * 1024
_TOKENS = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*|[^\x00-\x7f]+")
_QUALIFIED = re.compile(r"(?<![\w$])[\w$]+(?:\.[\w$]+)+")
_WORDS = re.compile(r"[A-Z]+(?=[A-Z][a-z]|$)|[A-Z]?[a-z]+|[A-Z]+|\d+|[^\x00-\x7f]+")


def _parts(value):
    parts = {part.casefold() for part in _WORDS.findall(value) if len(part) > 2}
    return parts | {word[:-1] for word in parts if len(word) > 4 and word.endswith("s")}


def _leaf(name):
    return name.replace("::", ".").rsplit(".", 1)[-1].removeprefix("r#")


def _target(language, name):
    # A .tsx caller can name the same declaration via .js, .ts or .tsx.
    return ("javascript" if language in SCRIPT_LANGUAGES else language, name)


@dataclass(slots=True)
class _Candidate:
    path: str
    item: dict
    total: int
    target: tuple[str, str] | None
    exact: int
    relevance: float

    @property
    def location(self):
        return self.path, self.item.get("line", 0)


class TaskMap:
    def __init__(self, task, check, *, related_only=False, on_declaration=None):
        # No task text or identifier list is emitted or cached across calls.
        excerpt = task if len(task) <= 8192 else task[:4096] + "\n" + task[-4096:]
        tokens = [token for token in _TOKENS.findall(excerpt) if 1 < len(token) <= 256]
        identifiers = {token for token in tokens if "_" in token or any(c.isupper() for c in token[1:])}
        self.names = {token.casefold() for token in tokens}
        self.qualified = {name.casefold() for name in _QUALIFIED.findall(excerpt.replace("::", "."))}
        self.members = {tuple(name.rsplit(".", 2)[-2:]) for name in self.qualified}
        self.identifiers = {token.casefold() for token in identifiers}
        self.code_words = {word for token in identifiers for word in _parts(token)}
        self.words = {word for token in tokens for word in _parts(token)}
        self.check = check
        self.candidates = []
        self.sources = {}
        self.pending = set()
        self.call_sources = None
        self.python_paths = ()
        self.script_paths = ()
        self.related_only = related_only
        self.on_declaration = on_declaration
        # An opt-in request hint always ranks a subset, even for a tiny project.
        self.overflow = related_only

    def _score(self, name):
        key = name.casefold()
        words = _parts(name)
        # Long identifiers collect incidental matches. Normalize by their
        # length in words so that a whole name remains a stronger signal.
        hits = 3 * len(words & self.code_words) + len(words & self.words)
        return key in self.identifiers, hits / max(1, len(words)) ** 0.5 + int(key in self.names)

    def add(self, record, language, raw):
        path = record["path"]
        filename = path.rsplit("/", 1)[-1]
        stem = filename.rsplit(".", 1)[0]
        mentioned = filename.casefold() in self.qualified
        if raw is not None:
            self.sources[path] = (language, raw)
        symbols = record.get("symbols")
        if not symbols:
            if self.related_only:
                return
            exact, parts = self._score(stem)
            self.candidates.append(_Candidate(path, record, 0, None, 2 if mentioned else int(exact), parts))
            return
        for symbol in symbols:
            self.check()
            if self.on_declaration:
                # Detect ambiguous names even when a second match would not
                # fit in the small, ranked map sent to the provider.
                self.on_declaration(path, symbol["name"], symbol["line"])
            name = _leaf(symbol["name"])
            exact, parts = self._score(name)
            qualified = symbol["name"].replace("::", ".").casefold()
            owner = qualified.rpartition(".")[0]
            qualified_hit = (qualified in self.qualified or (stem.casefold(), qualified) in self.members
                             or (owner, name.casefold()) in self.members)
            priority = 3 if qualified_hit else 2 if exact else int(mentioned)
            relevance = 2 * parts + 2 * int(owner in self.names)
            if self.related_only:
                shared = _parts(name) & self.words
                if not (priority or name.casefold() in self.names or owner in self.names
                        or len(shared) >= 2 and shared & self.code_words):
                    continue
                symbol = {"name": symbol["name"], "line": symbol["line"]}
            self.candidates.append(_Candidate(path, symbol, len(symbols), _target(language, name), priority, relevance))
        if len(self.candidates) > MAX_CANDIDATES * 2:
            self._trim()

    def _trim(self):
        self.check()
        self.candidates.sort(key=lambda row: (-row.exact, -row.relevance, row.location))
        del self.candidates[MAX_CANDIDATES:]

    def defer_python(self, path, raw):
        """After the map fills, finish later modules in the call sweep's path order."""
        if not (self.overflow and self.sources and self.candidates):
            return False
        self.sources[path] = ("python", raw)
        self.pending.add(path)
        return True

    def prepare(self, index):
        """Respect the same file and byte cutoffs even on unsorted directory scans."""
        self.call_sources = {}
        complete = True
        files, budget = MAX_CALL_FILES, MAX_CALL_BYTES
        for path in sorted(self.sources):
            self.check()
            language, raw = self.sources[path]
            eligible = files > 0 and len(raw) <= budget
            calls, links = None, []
            if path in self.pending:
                text = raw.decode("utf-8")
                try:
                    if eligible:
                        symbols, calls = index.ranked_python(text, self.check, links)
                    else:
                        symbols = index.symbols(text, "python", self.check)
                except IndexUnavailable:
                    complete = False
                    symbols = None
                if symbols is None:
                    del self.sources[path]
                    self.add({"path": path, "symbols_unavailable": True}, "python", None)
                    continue
                self.add({"path": path, "symbols": symbols}, "python", None)
            files -= 1
            if eligible:
                budget -= len(raw)
                self.call_sources[path] = (language, raw if calls is None else None, calls, links)
        if len(self.sources) < 2:
            self.call_sources.clear()
        self.python_paths = tuple(path for path, (language, _) in self.sources.items() if language == "python")
        self.script_paths = tuple(path for path, (language, _) in self.sources.items() if language in SCRIPT_LANGUAGES)
        self.sources.clear()
        self.pending.clear()
        return complete

    def _callers(self, index):
        """Count distinct other files with syntactic calls, not runtime bindings."""
        counts = Counter()
        targets = {(row.path, row.target) for row in self.candidates if row.target}
        names = {key for _, key in targets}
        local = set()
        imports = {}
        if names:
            for path, (language, raw, sites, links) in self.call_sources.items():
                self.check()
                if sites is None:
                    links = []
                    try:
                        sites = index.call_names(raw.decode("utf-8"), language, self.check, None, links)
                    except IndexUnavailable:
                        continue
                if links:
                    imports[path] = links
                for name in sites:
                    self.check()
                    key = _target(language, name)
                    if key in names:
                        counts[key] += 1
                        if (path, key) in targets:
                            local.add((path, key))
        return {(path, key): counts[key] - int((path, key) in local) for path, key in targets}, imports

    def _disambiguate(self, ranked, imports, frequency):
        """Only permute slots already assigned to equally relevant, same-name definitions."""
        if not imports:
            return
        groups = {}
        anchors = {path for path in (*self.python_paths, *self.script_paths)
                   if path.rsplit("/", 1)[-1].casefold() in self.qualified}
        for i, row in enumerate(ranked):
            self.check()
            if not row.target or row.target[0] not in {"python", "javascript"}:
                continue
            if frequency[row.target] == 1:
                if row.exact >= 2:
                    anchors.add(row.path)
            elif row.item["name"] == row.target[1]:
                groups.setdefault((row.target, row.exact, row.relevance), []).append(i)
        if not groups:
            return
        edges = script_references(self.script_paths, imports, self.check)
        weights = rank_imports(self.python_paths, imports, anchors, self.check, additional=edges)
        for positions in groups.values():
            self.check()
            if len(positions) < 2:
                continue
            rows = sorted((ranked[i] for i in positions),
                          key=lambda row: weights.get((row.path, row.item["name"]), (0, 0)), reverse=True)
            for i, row in zip(positions, rows):
                ranked[i] = row

    def result(self, index, limit, measure, wire_limit, wire_size):
        if self.call_sources is None:
            self.prepare(index)
        if wire_limit == 0:
            # Source-only requests have already observed declarations. No
            # ranking or caller sweep can add anything to the outgoing map.
            return {"files": [], "truncated": True}
        if len(self.candidates) > MAX_CANDIDATES:
            self._trim()
        callers, imports = self._callers(index)
        frequency = Counter(row.target for row in self.candidates if row.target)

        def order(row):
            # Many independent declarations of the same simple name make
            # both a word hit and an unbound call weaker evidence.
            uses = callers.get((row.path, row.target), 0)
            score = (row.relevance + 3 * log2(1 + uses)) / max(1, frequency[row.target]) ** 0.25
            return (-row.exact, not row.relevance, -score, -uses, not row.total,
                    row.item.get("name", "").startswith("_"), row.location)

        result = {"files": [], "truncated": True, "ranked_by": "task_and_syntactic_calls"}
        size = measure(result)
        wire = wire_size(result) if wire_limit is not None else 0
        if size > limit or wire_limit is not None and wire > wire_limit:
            return {"files": [], "truncated": True}
        by_path = {}
        ranked = sorted(self.candidates, key=order)
        self._disambiguate(ranked, imports, frequency)
        # A single overloaded API should not consume the whole overview.
        seen, first, repeats = set(), [], []
        for row in ranked:
            key = row.path, row.item.get("name")
            (repeats if key in seen else first).append(row)
            seen.add(key)
        for row in first + repeats:
            self.check()
            if size >= limit or wire_limit is not None and wire >= wire_limit:
                break
            path, item, count = row.path, row.item, row.total
            current = by_path.get(path)
            if current is not None:
                # A later row adds one delimiter and a single complete declaration.
                extra = measure(item) + 2
                on_wire = wire_size(item) if wire_limit is not None else 0
            else:
                record = {"path": path, "symbols": [item]} if count else item
                if count > 1:
                    record["symbols_truncated"] = True
                delimiter = 2 if by_path else 0
                extra = measure(record) + delimiter
                on_wire = wire_size(record) - 2 + delimiter if wire_limit is not None else 0
            if size + extra > limit or wire_limit is not None and wire + on_wire > wire_limit:
                continue
            if current is not None:
                current["symbols"].append(item)
                if len(current["symbols"]) == count:
                    current.pop("symbols_truncated", None)
            else:
                by_path[path] = record
            size += extra
            wire += on_wire
        result["files"] = list(by_path.values())
        return result
