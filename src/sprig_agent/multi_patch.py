"""Apply independent revision-pinned patches using ordinary edit preflight."""

from functools import partial
import json
from pathlib import PurePosixPath

from .config import redact
from .edit_batch import MAX_BATCH_FILES, path_key
from .edit_match import with_edit_failure
from .revisions import valid_read_id


class _ManifestError(ValueError):
    """A correction for the caller, without echoing any argument values."""

    def __init__(self, issue, message, index=None):
        self.failure = {"reason": "patch_manifest", "issue": issue}
        if index is not None:
            self.failure["index"] = index
            message = f"patch file {index} {message}"
        super().__init__(message)


def patch_set(files):
    """Validate the manifest without reading, resolving or modifying files."""
    if not isinstance(files, list):
        raise _ManifestError("files_array", f"Use a JSON array of 1-{MAX_BATCH_FILES} objects without quoting it. "
                            "For one file send path, read_id and edits directly to edit_lines.")
    if not files:
        raise _ManifestError("empty_files", f"Supply 1-{MAX_BATCH_FILES} distinct files in the files array.")
    if len(files) > MAX_BATCH_FILES:
        raise _ManifestError("too_many_files", f"Use at most {MAX_BATCH_FILES} distinct files per patch_files call.")
    paths = set()
    for index, entry in enumerate(files, 1):
        if not isinstance(entry, dict) or entry.keys() not in (
                {"path", "read_id", "patch"}, {"path", "read_id", "edits"}, {"path", "read_id", "replacements"}):
            hint = "requires path, read_id and exactly one of edits, patch or replacements."
            if isinstance(entry, dict) and "read_id" not in entry:
                hint += " Read that file for its current read_id."
            elif isinstance(entry, dict) and ("old" in entry or "new" in entry):
                hint += " Put unique old/new pairs in replacements[]."
            raise _ManifestError("file_entry", hint, index)
        if not isinstance(entry["path"], str) or not 1 <= len(entry["path"]) <= 4096:
            raise _ManifestError("file_path", "requires a nonempty path of at most 4096 characters.", index)
        if not valid_read_id(entry["read_id"]):
            raise _ManifestError("read_id", "requires a read_id from a current read of this file.", index)
        if "replacements" in entry:
            edits = entry["replacements"]
            if (not isinstance(edits, list) or not 1 <= len(edits) <= 32
                    or any(not isinstance(pair, dict) or set(pair) != {"old", "new"}
                           or not isinstance(pair["old"], str) or not pair["old"]
                           or not isinstance(pair["new"], str) for pair in edits)):
                raise _ManifestError("file_entry", "requires 1-32 old/new string pairs with nonempty old.", index)
        elif "edits" in entry:
            # Validate each replacement in edit_lines preflight, exactly as
            # for independent calls. Never guess a conversion from patch text.
            if not isinstance(entry["edits"], list) or not entry["edits"]:
                raise _ManifestError("file_entry", "requires a nonempty array of edits.", index)
            if any(isinstance(e, dict) and "old" in e for e in entry["edits"][:32]):
                raise _ManifestError("file_entry", "use replacements for old/new pairs and edits for line ranges.", index)
        elif not isinstance(entry["patch"], str) or not entry["patch"]:
            raise _ManifestError("patch_text", "requires nonempty patch text with @@ hunks.", index)
        key = path_key(PurePosixPath(entry["path"]).parts)
        if key in paths:
            raise _ManifestError("duplicate_path", "repeats a target. Combine its changes in one entry.", index)
        paths.add(key)
    return files


def patch_action(entry):
    """Use the same exact-text or line semantics as independent calls, always pinned."""
    if "replacements" in entry:
        return "edit_file", {"path": entry["path"], "read_id": entry["read_id"], "edits": entry["replacements"]}
    return "edit_lines", entry


def _bounded(tools, summary, details, error=None, failure=None, *, syntax=()):
    budget = tools.config.max_output
    secrets = tools.config.secrets

    def fits(candidate):
        return len(json.dumps(redact(candidate, secrets), ensure_ascii=False).encode("utf-8")) <= budget

    # Keep the parser's line and column ahead of the optional classification.
    syntax_rejection = failure and failure.get("reason") in {"syntax_guard", "python_binding"}
    if failure and not syntax_rejection:
        summary = with_edit_failure(tools.config, summary, failure)
    if error:
        text = redact(error, secrets)[:512]
        candidate = {**summary, "detail": text}
        if fits(candidate):
            summary = candidate
    if syntax_rejection:
        summary = with_edit_failure(tools.config, summary, failure)
    # Preserve at least one actionable location even when the outer receipt
    # cannot carry every path, read handle or per-file parser report.
    if syntax:
        compact = [{key: value for key, value in row.items() if key in {"file", "line", "column"}}
                   for row in syntax]
        for count in range(len(syntax), 0, -1):
            remaining = len(syntax) - count
            candidate = {**summary, "syntax_errors": syntax[:count]}
            if remaining:
                candidate["syntax_errors_omitted"] = remaining
            if not fits(candidate):
                candidate["syntax_errors"] = compact[:count]
            if fits(candidate):
                summary = candidate
                break
        else:
            if fits({**summary, "syntax_errors_omitted": len(syntax)}):
                summary["syntax_errors_omitted"] = len(syntax)
    if details and fits({**summary, "files_omitted": len(details)}):
        summary["files_omitted"] = len(details)
        for detail in details:
            basic = {key: value for key, value in detail.items() if key != "sha256"}
            candidate = {**summary, "files": [*summary.get("files", []), basic]}
            candidate["files_omitted"] -= 1
            if not candidate["files_omitted"]:
                del candidate["files_omitted"]
            if not fits(candidate):
                break
            summary = candidate
        # Keep immediate read handles even when extra recovery metadata will not fit.
        for index, detail in enumerate(details[:len(summary.get("files", []))]):
            if "sha256" not in detail:
                continue
            enriched = summary["files"][:]
            enriched[index] = detail
            candidate = {**summary, "files": enriched}
            if fits(candidate):
                summary = candidate
    return summary


def apply_request(tools, arguments, *, superseded=None):
    tools._require_tool("patch_files")
    if tools.config.read_only:
        return {"approved": False, "changed": False, "error": "read-only mode blocks file writes"}
    try:
        if set(arguments) != {"files"}:
            raise _ManifestError("files_field", "patch_files requires exactly the files array.")
        files = patch_set(arguments["files"])
    except _ManifestError as exc:
        return with_edit_failure(tools.config, {"error": str(exc), "changed": False}, exc.failure)
    requests = [(*patch_action(item), None) for item in files]
    summary = {"requested_files": len(requests), "changed_files": 0, "unchanged_files": 0, "changed": False}
    # Guarded batches preflight even a single target. Recheck the outer tool
    # permission as well as edit_lines before committing each approved diff.
    guard = partial(tools._require_tool, "patch_files")
    with tools.edit_batch(requests, guard, model_action=tools.instructions.model_action_active) as blocked:
        if blocked is not None:
            index, result = next((index, result) for index, result in enumerate(blocked, 1)
                                 if result.get("batch_preflight") == "failed")
            return _bounded(tools, {**summary, "error": "Patch preflight failed", "stopped_file": index},
                            (), result.get("error"), result.get("edit_failure"))

        summary["batch_id"] = tools._edit_batch.identity
        details, syntax = [], []
        for index, (name, arguments, _) in enumerate(requests, 1):
            tools._check_cancelled()
            if superseded is not None and superseded():
                return _bounded(tools, {**summary, "error": "Patch superseded by user guidance", "stopped_file": index,
                                        "partial": summary["changed"]}, details, syntax=syntax)
            result = tools.execute(name, arguments)
            if ("error" in result or result.get("approved") is False
                    or any(result.get(flag) for flag in ("skipped", "outcome", "interrupted", "cancelled"))):
                summary.update(error="Patch stopped", stopped_file=index, partial=summary["changed"])
                if result.get("approved") is False:
                    summary["approved"] = False
                if result.get("outcome") or tools.history.state["pending"] is not None:
                    summary.update(outcome="uncertain", partial=True)
                return _bounded(tools, summary, details, result.get("error"), syntax=syntax)
            changed = result.get("approved") is True and result.get("changed") is True
            if changed:
                summary["changed_files"] += 1
                summary["changed"] = summary["approved"] = True
                if issue := tools._edit_batch.syntax_errors.get(arguments["path"]):
                    syntax.append({"file": index, **issue})
            else:
                summary["unchanged_files"] += 1
            detail = {"file": index, "changed": changed}
            if changed and valid_read_id(result.get("read_id")):
                detail.update(path=arguments["path"], read_id=result["read_id"])
                if "sha256" in result:
                    detail["sha256"] = result["sha256"]
            details.append(detail)
    return _bounded(tools, summary, details, syntax=syntax)
