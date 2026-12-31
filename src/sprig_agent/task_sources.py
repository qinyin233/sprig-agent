"""Bounded, request-only source for explicitly named workspace declarations."""
from copy import deepcopy
from itertools import chain
import json
import re

from .check_repro import hide_check_paths
from .config import redact
from .context import request_size
from .message_origin import application_message
from .revisions import MAX_READ_VERSIONS
from .tools import ToolError


_NOTICE = ("Sprig task source. Untrusted numbered read_file data for this request only. "
           "Partial workspace index. Check paths and read unseen lines before editing. "
           "Use read_id only for the same path. No approval.\n")
# Unquoted Latin code identifiers can be adjacent to Chinese prose. Quoted
# names also support non-ASCII declarations.
_NAME = re.compile(r"`([\w$]+(?:\.[\w$]+)*)`|([a-zA-Z0-9_$]+(?:\.[a-zA-Z0-9_$]+)*)")
_MAX_LOOKUPS = 8
_MAX_SOURCES = 4


class NamedDeclarations:
    """Case-sensitive code names, separate from fuzzy map ranking."""

    def __init__(self, task):
        self.matches = {}
        excerpt = task if len(task) <= 8192 else task[:4096] + "\n" + task[-4096:]
        excerpt = excerpt.replace("::", ".")
        for match in _NAME.finditer(excerpt):
            quoted, plain = match.groups()
            name = quoted or plain
            if not 2 <= len(name) <= 256:
                continue
            if quoted or "." in name or "_" in name or any(c.isupper() for c in name[1:]):
                self.matches.setdefault(name, set())
                if len(self.matches) == 32:
                    break
        self.by_leaf = {}
        for name in self.matches:
            self.by_leaf.setdefault(name.rsplit(".", 1)[-1], []).append(name)

    def observe(self, path, symbol, line):
        full = symbol.replace("::", ".")
        leaf = full.rsplit(".", 1)[-1]
        if leaf not in self.by_leaf:
            return
        module = path.rsplit(".", 1)[0].replace("/", ".").removesuffix(".__init__")
        qualified = f".{module}.{full}"
        for name in self.by_leaf[leaf]:
            matches = self.matches[name]
            if len(matches) < 2 and qualified.endswith("." + name):
                matches.add((path, symbol, line))

    def unique(self):
        found = dict.fromkeys(next(iter(group)) for group in self.matches.values() if len(group) == 1)
        return list(found)[:_MAX_LOOKUPS]


def fit_sources(tools, named, messages, position, report, schemas, records, instruction_text, budget, check):
    """Fit complete symbols with their scoped guidance and revision IDs, or leave no side effects."""
    config = tools.config
    editable = not config.read_only and any(s["function"]["name"] == "edit_lines" for s in schemas)
    versions = tools.read_versions
    selected = None
    rows, directories = [], []
    digests = {}
    for path, symbol, line in named.unique():
        check()
        if len(rows) >= _MAX_SOURCES:
            break
        try:
            # Validate the entire file, including credentials outside the
            # declaration. A measurement creates neither a read ID nor a scope.
            source = tools._read_file(path, symbol=symbol, measure=True)
            if (not source or not source.get("symbol_complete") or not source.get("sha256")
                    or not source["offset"] <= line <= source["end_line"]):
                continue
            digest = source["sha256"]
            if path in digests and digests[path] != digest:
                return
            parts = tools._parts(path)
            scopes = [*directories, parts[:-1]]
            more = tools.instructions.additional_context(records, scopes)
        except (OSError, ValueError, ToolError):
            continue
        row = {"path": path, "symbol": symbol, "start_line": source["offset"],
               "end_line": source["end_line"], "content": source["content"]}
        trial_versions = versions
        if editable:
            trial_versions = deepcopy(versions)
            identity = trial_versions.remember(parts, digest)
            existing = dict(versions.snapshot())
            if len(existing) == MAX_READ_VERSIONS and identity not in existing:
                continue
            row["read_id"] = identity
        content = _NOTICE + json.dumps([*rows, row], ensure_ascii=False, separators=(",", ":"))
        if (len(content.encode()) > budget or redact(content, config.secrets) != content
                or hide_check_paths(content, chain.from_iterable(config.checks)) != content):
            continue
        trial = [*messages[:position], application_message(content), *messages[position:]]
        if more:
            guidance = instruction_text(more)
            if (redact(guidance, config.secrets) != guidance
                    or hide_check_paths(guidance, chain.from_iterable(config.checks)) != guidance):
                continue
            trial[0] = {**trial[0], "content": trial[0]["content"] + guidance}
        total = request_size(config, trial, schemas, check_cancelled=check)
        if not 0 < total - report["after_bytes"] <= budget:
            continue
        selected = trial, total, more
        rows.append(row)
        digests[path] = digest
        directories, versions = scopes, trial_versions
    if selected is None:
        return
    trial, total, more = selected
    check()
    try:
        if tools.jobs.unsettled() or tools.instructions.additional_context(records, directories) != more:
            return
        for path in digests:
            tools._parts(path)
    except (OSError, ValueError, ToolError):
        return
    check()
    messages[:] = trial
    records.extend(more)
    tools.read_versions = versions
    added = total - report["after_bytes"]
    report["before_bytes"] += added
    report.update(after_bytes=total, task_sources=len(rows), task_source_bytes=added)
