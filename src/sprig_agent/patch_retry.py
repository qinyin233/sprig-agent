"""One-turn correction of a failed, version-pinned multi-file preflight."""
from copy import deepcopy
from dataclasses import dataclass
import uuid

from .config import Config, redact
from .model_json import argument_value
from .multi_patch import patch_action, patch_set
from .revisions import MAX_RESUME_READS


MAX_PROPOSAL_BYTES = 256 * 1024
CORRECTABLE = frozenset({
    "syntax_guard", "python_binding", "ambiguous", "not_found", "line_endings_mismatch", "duplicate_bom", "missing_line_ending",
    "patch_ambiguous", "patch_coordinates", "patch_counts", "patch_format", "patch_mismatch", "patch_not_found",
    "patch_prefix",
})
RETRY_ERROR = ("Invalid or expired patch retry. No calls ran. Follow the current patch_files retry instructions "
               "or send a fresh proposal without retry_batch.")


def _entry(name, args):
    if name == "edit_lines" and set(args) in ({"path", "read_id", "patch"}, {"path", "read_id", "edits"}):
        return args
    if name == "edit_file" and set(args) in ({"path", "read_id", "edits"}, {"path", "read_id", "old", "new"}):
        pairs = args["edits"] if "edits" in args else [{"old": args["old"], "new": args["new"]}]
        return {"path": args["path"], "read_id": args["read_id"], "replacements": pairs}
    return None


def _tail(messages, calls):
    """Require the complete earlier proposal, with no new human or tool turn."""
    if len(messages) <= len(calls) or messages[-len(calls) - 1].get("tool_calls") != calls:
        return False
    return all(row.get("role") == "tool" and row.get("tool_call_id") == call["id"]
               for row, call in zip(messages[-len(calls):], calls))


@dataclass(repr=False)
class PatchRetry:
    config: Config
    conversation: int
    revision: int
    rules: dict | None
    calls: list
    files: list
    failed: int | None  # None needs an explicit list of every pinned target.
    token: str
    offered: bool = False

    @classmethod
    def capture(cls, tools, calls, requests, index, result):
        # Use only the in-process result. A tool-shaped record from restored
        # history, a partial write, or a refused approval cannot create a draft.
        failure = result.get("edit_failure", {})
        quoted = failure == {"reason": "patch_manifest", "issue": "files_array"}
        if ((not quoted and failure.get("reason") not in CORRECTABLE)
                or result.get("changed") is not False or not tools.config.tool_enabled("patch_files")
                or tools.config.read_only or tools.jobs.unsettled() or tools.history.state["pending"] is not None
                or sum(len(c["function"]["arguments"].encode()) for c in calls) > MAX_PROPOSAL_BYTES):
            return None
        if quoted:
            if (len(calls) != 1 or len(requests) != 1 or requests[0][0] != "patch_files"
                    or set(requests[0][1]) != {"files"} or "approved" in result or "batch_id" in result
                    or result.get("changed_files", 0) != 0):
                return None
            raw = requests[0][1]["files"]
            if not isinstance(raw, str) or not raw.lstrip(" \r\n\t").startswith("["):
                return None
            try:
                files, failed = argument_value(raw, depth=1), None
            except (ValueError, RecursionError):
                return None
        elif len(requests) == 1 and requests[0][0] == "patch_files":
            args = requests[0][1]
            if set(args) != {"files"} or "batch_id" in result or result.get("changed_files") != 0:
                return None
            files, failed = args["files"], result.get("stopped_file")
        elif result.get("batch_preflight") == "failed" and result.get("batch_writes_completed") == 0:
            files = [_entry(name, args) for name, args, _ in requests]
            failed = index + 1
        else:
            return None
        if (not isinstance(files, list) or not 2 <= len(files) <= MAX_RESUME_READS
                or not quoted and (type(failed) is not int or not 1 <= failed <= len(files))):
            return None
        try:
            patch_set(files)
        except ValueError:
            return None
        if redact(files, tools.config.secrets) != files:
            return None
        return cls(tools.config, tools._conversation_version, tools.jobs.revision,
                   tools.instructions.served, deepcopy(calls), deepcopy(files), failed, uuid.uuid4().hex[:16])

    def _current(self, tools):
        return (self.config is tools.config and self.conversation == tools._conversation_version
                and self.revision == tools.jobs.revision and not tools.jobs.unsettled()
                and self.rules == tools.instructions.served and tools.history.state["pending"] is None)

    def propose(self, tools, history, messages, schemas, records):
        if (not self._current(tools) or not _tail(history, self.calls) or not _tail(messages, self.calls)
                or not tools.instructions.matches_served(records)):
            return None
        names = {s["function"]["name"] for s in schemas}
        if "patch_files" not in names or any(patch_action(f)[0] not in names for f in self.files):
            return None
        # A later entry might never have reached the first preflight. Do not
        # surface a shortcut until every handle and source has been checked.
        versions = dict(tools.read_versions.snapshot())
        observations = []
        for file in self.files:
            version = versions.get(file["read_id"])
            if not version:
                return None
            observations.append((file["path"], version[1], file["read_id"]))
        verified = tools.verified_read_sources(observations)
        if any(verified.get((path, digest)) != versions[identity][0] for path, digest, identity in observations):
            return None
        if self.failed is None:
            hint = (f"To resubmit the last quoted array unchanged, call alone with retry_batch {self.token} "
                    f"and files as an array of all {len(self.files)} original path and read_id pairs in order. "
                    "No edits in the retry. Recheck all, approve each. For a new patch omit retry_batch.")
        else:
            hint = (f"Optional one-turn retry of all {len(self.files)} files from the last failed preflight. "
                    f"Set retry_batch to {self.token} and send only corrected entry #{self.failed} in files "
                    "(same path, read_id and line or exact mode). Call alone. Recheck all, approve each. Omit for a new patch.")
        detailed = list(schemas)
        for i, row in enumerate(schemas):
            if row["function"]["name"] == "patch_files":
                detailed[i] = deepcopy(row)
                function = detailed[i]["function"]
                function["description"] = hint + " " + function["description"]
                function["parameters"]["properties"]["retry_batch"] = {"type": "string", "enum": [self.token]}
                break
        return detailed

    def expand(self, tools, args):
        offered, self.offered = self.offered, False
        if (not offered or set(args) != {"files", "retry_batch"} or args["retry_batch"] != self.token
                or not self._current(tools)):
            return None
        if self.failed is None:
            targets = [{"path": row["path"], "read_id": row["read_id"]} for row in self.files]
            return {"files": self.files} if args["files"] == targets else None
        try:
            corrected, = patch_set(args["files"])
        except ValueError:
            return None
        original = self.files[self.failed - 1]
        if (corrected["path"] != original["path"] or corrected["read_id"] != original["read_id"]
                or patch_action(corrected)[0] != patch_action(original)[0]):
            return None
        files = self.files.copy()
        files[self.failed - 1] = corrected
        return {"files": files}
