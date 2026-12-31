"""Request-local line locations from the last approved diff. Never issue read IDs."""
from hashlib import sha256
import io
import json
from pathlib import PurePosixPath

from .change_receipts import edit_ids
from .change_review import edits
from .changes import unpack
from .config import redact
from .probe_repair import visible_checkpoint_edits
from .revisions import MAX_RESUME_READS, recent_visible_reads, valid_read_id

MAX_LINES = 32768
MAX_HUNKS = 16


def _lines(data, check):
    parts = []
    with io.StringIO((data or b"").decode("utf-8-sig"), newline="") as stream:
        for index, line in enumerate(stream):
            if index % 256 == 0:
                check()
            if index >= MAX_LINES:
                return None
            parts.append(line)
    return parts


def spans(before, after, check):
    """Physical lines in the post-edit version. Zero means before its first line."""
    check()
    old, new = _lines(before, check), _lines(after, check)
    if old is None or new is None:
        return None
    changes = edits(old, new, check)
    if not 1 <= len(changes) <= MAX_HUNKS:
        return None
    result = {"after_lines": [[start + 1, stop] for _, _, start, stop in changes if start < stop],
              "note": "Review these 1-based ranges in the checked version. They do not prove the cause."}
    removed = [start for _, _, start, stop in changes if start == stop]
    if removed:
        result["deletions_after"] = removed
    return result


def _review_lines(entry, locations):
    """Intersect review locations with the new lines in the actual approved diff."""
    if "python_api_review" not in entry:
        return
    from .python_api import repair_clue
    lines = {item.get(key) for item in entry["python_api_review"]["changes"] if repair_clue(item)
             for key in ("line", "use_line", "other_line")}
    hits = sorted(line for line in lines if type(line) is int
                  and any(start <= line <= end for start, end in locations["after_lines"]))
    if hits:
        locations["review_lines"] = hits
        locations["note"] = ("Compare the failed check with warnings on these edited lines. "
                             "They do not prove the cause. Use this read_id for a small supported fix.")


def earlier_formats(tools, batch, history, projected, updates, tracked):
    """Surface earlier approved diagnostics only for repeated failures on a later checkpoint."""
    from .context import failed_checks
    if not tracked or not batch.current(tools):
        return
    repeated = False
    for index, _, result in failed_checks(tools.config, projected):
        if projected[index].get("tool_call_id") not in batch.failures or result.get("output_truncated"):
            return
        delta = result.get("failure_delta")
        if isinstance(delta, dict) and delta.get("compared_with") == "edit-check":
            count = delta.get("repeated", delta.get("listed_repeated"))
            repeated |= type(count) is int and count > 0
    if not repeated:
        return
    if not updates:
        updates = after_failed_check(tools, batch, history, projected, with_reads=True)
        if not updates:
            return
    seen = {PurePosixPath(row["path"]).parts for result in updates.values()
            for row in result.get("files", [result])}
    known = dict(tools.read_versions.snapshot())
    candidates = {}
    recent = recent_visible_reads(projected, tools._check_cancelled, include_edit_results=True)
    for path, digest, identity in recent:
        parts = PurePosixPath(path).parts
        if parts in seen or parts not in tracked:
            continue
        seen.add(parts)
        expected, _, hints = tracked[parts]
        if hints and digest == expected and known.get(identity) == (parts, expected):
            candidates[path, digest, identity] = hints
            if len(candidates) == 3:
                break
    if not candidates:
        return
    verified = tools.verified_read_sources(candidates)
    if len(verified) != len(candidates) or not batch.current(tools) or known != dict(tools.read_versions.snapshot()):
        return
    notes = {identity: [{"change": kind, "line": line, "use_line": use} for kind, line, use in hints]
             for (_, _, identity), hints in candidates.items()}
    text = ("Application observation. A failure is listed again after edits to other files. "
            "Compare the requested behavior with these earlier warnings in still-current files before "
            "changing test expectations. The warnings cannot establish the cause or intended wording. "
            "Any fix needs fresh approval. Earlier format warnings by read_id: "
            + json.dumps(notes, separators=(",", ":")))
    if len(text.encode()) <= tools.config.max_output and redact(text, tools.config.secrets) == text:
        return text


def versions_current(tools, batch, state, sources):
    """Recheck the entire receipt batch and every original handle as a unit."""
    verified = tools.verified_read_sources(sources)
    known = dict(tools.read_versions.snapshot())
    return (len(verified) == len(sources) and tools.history.state is state and batch.current(tools)
            and all(known.get(identity) == (verified.get((path, digest)), digest)
                    for path, digest, identity in sources))


def after_failed_check(tools, batch, history, projected, *, with_reads=False, snapshots=None):
    """Require a complete visible batch, its exact journal suffix, and all current versions."""
    config, state = tools.config, tools.history.state
    if (config.read_only or not config.tool_enabled("read_file") or not config.tool_enabled("edit_lines")
            or state["pending"] or state["cursor"] != len(state["records"])
            or tools.history.workdir != str(config.workdir)):
        return {}
    check = tools._check_cancelled
    updates, links = {}, []
    try:
        receipts = visible_checkpoint_edits(config, history, projected, batch.failures, check, with_reads=with_reads)
        for index, receipt, result in receipts:
            ids = edit_ids(receipt)
            entries = result.get("files", [result])
            if len(ids) != len(entries) or len(links) + len(ids) > MAX_RESUME_READS:
                return {}
            links.extend(zip(ids, entries))
            updates[index] = result
        if not links:
            return {}
        records = state["records"][-len(links):]
        if [row["id"] for row in records] != [identity for identity, _ in links]:
            return {}
        sources, secrets = [], config.secrets
        selected = {}
        for record, (_, entry) in zip(records, links):
            check()
            if ("origin" in record or "reverts" in record or record["path"] != entry["path"]
                    or not valid_read_id(entry.get("read_id"))):
                return {}
            before, after = unpack(record["before"]), unpack(record["after"])
            if after is None or sha256(after).hexdigest() != entry.get("sha256"):
                return {}
            if before and secrets:
                text = before.decode("utf-8")
                if any(secret in text for secret in secrets):
                    return {}
            locations = spans(before, after, check)
            if locations:
                _review_lines(entry, locations)
            if not locations or redact(locations, secrets) != locations:
                return {}
            entry["approved_diff"] = locations
            path = entry["path"]
            sources.append((path, entry["sha256"], entry["read_id"]))
            if snapshots is not None and any(path.startswith(p) if p.endswith("/") else path == p
                                             for p in config.repair_source_paths):
                selected[path] = after
        if not versions_current(tools, batch, state, sources):
            return {}
        if snapshots is not None:
            snapshots.update(selected)
        return updates
    except (KeyError, TypeError, ValueError):
        return {}  # Incomplete local evidence never invalidates an existing check.
