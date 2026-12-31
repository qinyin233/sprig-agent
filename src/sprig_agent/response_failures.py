"""One bounded recovery hint per streak of failed model responses."""

from typing import NamedTuple

from .model_json import ARGUMENT_ERRORS
from .revisions import EDIT_FORMAT_FAILURES


def _category(name, result):
    """Only fixed application error codes can become keys. Never parse error strings."""
    edit = name in {"edit_file", "edit_lines", "patch_files"}
    if not edit and name not in {"read_file", "grep", "search", "glob", "list_files", "project_map"}:
        return
    code = result.get("argument_error")
    if isinstance(code, str) and code in ARGUMENT_ERRORS:
        return "json", code
    if result.get("argument_issue") == "fields":
        return "fields", "fields"
    failure = result.get("edit_failure")
    if not edit or not isinstance(failure, dict):
        return
    reason = failure.get("reason")
    if reason in ("not_found", "ambiguous", "line_endings_mismatch", "empty_old"):
        return "anchor", reason
    if reason in ("unknown_read_id", "missing_revision", "invalid_revision", "stale_revision"):
        return "version", reason
    if reason in ("edit_arguments", "patch_manifest", *EDIT_FORMAT_FAILURES):
        return "format", reason
    if reason in ("syntax_guard", "python_binding"):
        return "guard", reason


_HINTS = {
    "json": "Simplify the failing call to one complete JSON object. Check quoting and escaping.",
    "fields": "Use only fields in the offered schema. Try the smallest valid set of arguments.",
    "anchor": "Use one unique block of exact current text, including whitespace and line endings.",
    "version": "Only use the current version for that exact path. Never guess or reuse a stale identifier.",
    "format": "Rebuild a small proposal from the offered schema. Use one edit form and complete lines.",
    "guard": "Recheck the proposed result against the reported guard. Preserve syntax and bindings.",
}


class FailureRounds(NamedTuple):
    """Count at most once per response. A success or uncertain result breaks continuity."""
    step: int = 0
    pending: int = 0
    current: tuple = ()
    previous: tuple = ()
    older: tuple = ()

    def begin(self, step, count):
        if self.step + 1 != step or self.pending:
            return FailureRounds(step, count)
        return FailureRounds(step, count, (), self.current, self.previous)

    def observe(self, step, name, result, *, blocked):
        if not self.pending or step != self.step:
            return self
        if (blocked or not isinstance(result, dict) or result.get("approved") or result.get("changed")
                or any(result.get(k) for k in ("partial", "timed_out", "output_limited", "cancelled",
                                               "interrupted", "outcome", "batch_writes_completed"))):
            return FailureRounds()
        current = self.current
        if not result.get("skipped"):
            category = _category(name, result)
            if not category:
                return FailureRounds()
            key = (name, *category)
            if key not in current:
                current += (key,)
        return self._replace(current=current, pending=self.pending - 1)

    def advice(self, step, offered, *, last):
        if self.pending or step != self.step + 1:
            return ""
        for key in self.current:
            name, kind, _ = key
            if key in self.previous and key not in self.older and name in offered:
                hint = _HINTS[kind]
                if kind in {"anchor", "version", "guard"} and not last and "read_file" in offered:
                    hint += " If evidence is missing, request a focused read_file first."
                return (f"Application observation. Repeated tool failure. Two responses had the same {name} error. {hint} "
                        "Respect refusals. Changes and commands still require fresh approval. "
                        "Report any unresolved gap instead of guessing.")
        return ""
