"""Bounded per-invocation tool observations, never task acceptance."""
import hashlib
import json
from collections import Counter
from dataclasses import dataclass

from .command_launch import CommandNotStarted
from .config import TOOL_NAMES
from .response_failures import FailureRounds
from .revisions import command_settled

INSPECTIONS = frozenset({"list_files", "glob", "read_file", "search", "grep", "project_map"})
FILE_CHANGES = frozenset({"edit_file", "edit_lines", "patch_files", "file_action"})
COMMANDS = frozenset({"run", "run_check"})
APPROVAL_ACTIONS = FILE_CHANGES | COMMANDS | {"mcp", "web_fetch", "job", "lsp"}
UNCERTAIN = ("timed_out", "output_limited", "skipped", "cancelled", "interrupted", "outcome", "partial")
INSPECTION_REMINDER_ROUNDS = 3
MAX_INSPECTION_PERIOD = 3


@dataclass(frozen=True, slots=True)
class WorkSummary:
    """Local invocation totals. No history, identifiers, paths or tool content."""
    model_responses: int = 0
    text_edit_offered_rounds: int = 0
    unoffered_calls: int = 0
    unoffered_tools: tuple[tuple[str, int], ...] = ()
    patch_retries: tuple[tuple[str, int], ...] = ()
    inspection_rounds: int = 0
    inspection_calls: int = 0
    repeated_inspection_rounds: int = 0
    failure_hints: int = 0
    repair_source_windows: int = 0
    repeat_focus_step: int | None = None
    inspection_focus_step: int | None = None
    command_proposals: int = 0
    approved_commands: int = 0
    command_exit_codes: int = 0
    edit_proposals: int = 0
    first_edit_step: int | None = None
    first_change_step: int | None = None
    edit_outcomes: tuple[tuple[str, int], ...] = ()
    prepared_task_maps: int = 0
    prepared_task_map_bytes: int = 0
    prepared_task_sources: int = 0
    prepared_task_source_bytes: int = 0
    fast_from_step: int | None = None
    reasoning_stop_step: int | None = None


def _edit(name, arguments):
    return name in FILE_CHANGES or (name == "lsp" and isinstance(arguments, dict)
                                    and arguments.get("action") in ("rename", "apply_code_action", "format"))


def _confirmed_change(result):
    return (result.get("approved") is True and result.get("changed") is True
            and "error" not in result and not any(result.get(flag) for flag in UNCERTAIN))


def _edit_outcome(name, result, declined):
    failure = result.get("edit_failure")
    if "argument_error" in result or (name == "patch_files" and isinstance(failure, dict)
                                      and failure.get("reason") == "patch_manifest"):
        return "invalid_arguments"
    if result.get("skipped"):
        return "skipped"
    if result.get("outcome") or result.get("interrupted") or result.get("cancelled"):
        return "uncertain"
    # A refusal or steering can stop a multi-file operation after earlier writes.
    if result.get("partial"):
        count = result.get("changed_files")
        if name in {"patch_files", "lsp"} and type(count) is int and count > 0 and result.get("changed") is True:
            return "partial"
        return "uncertain"
    if declined:
        return "declined"
    # patch_files allocates its batch ID only after all previews pass.
    if (result.get("batch_preflight") == "failed"
            or name == "patch_files" and "stopped_file" in result and "batch_id" not in result
            or name == "lsp" and result.get("reason") == "preflight"):
        return "preflight_failed"
    if (result.get("changed") is False and "error" not in result and result.get("approved") is not False
            and not any(result.get(flag) for flag in UNCERTAIN)):
        return "combined" if "deferred_to_call" in result else "unchanged"
    return "changed" if _confirmed_change(result) else "failed"


def request_guidance(config, step, *, recovering_output=False):
    limit = f"\nPer-response output-token limit: {config.max_tokens}." if config.max_tokens is not None else ""
    if recovering_output:
        # Make room for the receipt instead of stacking incompatible requests
        # to batch changes and to retry a smaller action.
        last = "Last response. You cannot review new tool results. " if step == config.max_steps else ""
        return (last + "Respect refusals. Writes and commands need fresh approval. Report gaps and avoid guessing."
                + limit)
    guidance = (_step_guidance(config, step)
                + "Budget pressure never authorizes writes or commands, overrides rejection, or justifies guessing. "
                  "If unfinished, state what remains; do not claim completion without evidence.")
    if limit:
        guidance += (limit + " Keep proposals small enough to finish. Prefer edit_lines with read_id when old text is large; "
                     "read the relevant complete lines first. Avoid repeating entire files. Split large changes "
                     "only if turns remain. An incomplete response never executes tool calls.")
    return guidance


def _step_guidance(config, step):
    remaining = config.max_steps - step
    if config.checks and not config.read_only:
        if remaining == 0:
            return ("Last response. You cannot review new tool results this run. For requested implementation, "
                    "propose only evidence-backed repairs now. A successful edit batch can go to separate "
                    "approval for final checks. For reviews, report findings. ")
        if config.check_after_edit:
            if remaining == 1:
                return ("One follow-up remains. For requested implementation, propose supported edits together now "
                        "so you can use the last response to repair failures from approved checks. "
                        "For reviews, report supported findings. ")
            return ("Batch independent searches and ranged reads. For requested implementation, aim to edit "
                    "with two requests left to review approved check results and repair failures. "
                    "For reviews, report findings when supported. ")
    return ("Use focused searches and ranged reads; avoid repeating unchanged inspections. "
            "For implementation tasks, move from sufficient evidence to the smallest correct change "
            "and leave time to verify it. For reviews or read-only tasks, finish findings when evidence permits. ")


class WorkProgress:
    def __init__(self):
        self.model_responses = self.text_edit_offered_rounds = 0
        self.unoffered_tools = Counter()
        self.patch_retries = Counter()
        self.prepared_task_maps = self.prepared_task_map_bytes = 0
        self.prepared_task_sources = self.prepared_task_source_bytes = 0
        self.model_http_ms = 0.0
        self.fast_from_step = None
        self.recovered_cutoff = False
        self.reasoning_stop_step = None
        self.inspection_calls = 0
        self.inspection_rounds = 0
        self.total_inspection_rounds = 0
        self.repeated_inspection_rounds = 0
        self.failures = FailureRounds()
        self.failure_hints = 0
        self.repair_source_windows = 0
        self._batch_keys = []
        self._batch_step = 0
        self._period = 0
        self.repeat_focus_step = None
        self.inspection_focus_step = None
        self._last_counted_step = None
        self.file_changes = 0
        self.command_proposals = self.command_approvals = self.command_exit_codes = 0
        # Existing model reminders count positive receipts, not local approval events.
        self.approved_commands = 0
        self.edit_proposals = 0
        self.first_edit_step = self.first_change_step = None
        self.edit_outcomes = Counter()
        self._last_inspection_step = None
        self.only_inspected = True
        self._after_command = False
        self._investigated_before_command = False
        self.skipped_repair_step = None

    @property
    def prolonged_inspection(self):
        return self.inspection_rounds >= INSPECTION_REMINDER_ROUNDS

    @property
    def only_prolonged_inspection(self):
        return self.only_inspected and self.total_inspection_rounds >= INSPECTION_REMINDER_ROUNDS

    @property
    def post_command_inspection(self):
        """New inspections can support a range reminder even after an early probe."""
        return self._after_command and self.prolonged_inspection

    @property
    def investigated_then_read(self):
        """Candidate only. The caller must prove a complete live read after the last command."""
        return self.investigated_before_command and self.inspection_rounds > 0

    @property
    def investigated_before_command(self):
        return (self._after_command and self._investigated_before_command and not self.edit_proposals
                and self.command_proposals == self.command_exit_codes)

    def _reset_reminder(self):
        self.inspection_rounds = 0
        self._last_inspection_step = None
        self._batch_keys.clear()
        self._period = 0

    def inspection_batch(self, step, requests, results):
        """Compare completed rounds, ignoring call IDs but including every visible result."""
        if not requests or len(results) != len(requests) or any(
                name not in INSPECTIONS or error or args.get("image")
                for name, args, error in requests):
            return
        if any(row["role"] != "tool" for row in results):
            return
        digest = hashlib.sha256()
        for (name, args, _), row in zip(requests, results):
            digest.update(json.dumps([name, args], sort_keys=True, separators=(",", ":")).encode())
            digest.update(b"\0")
            digest.update(row["content"].encode())
            digest.update(b"\0")
        if self._batch_step != step - 1:
            self._batch_keys.clear()
        self._batch_step = step
        self._period = 0
        keys = self._batch_keys
        keys.append(digest.digest())
        del keys[:-2 * MAX_INSPECTION_PERIOD]
        for period in range(1, len(keys) // 2 + 1):
            if keys[-period:] == keys[-2 * period:-period]:
                self.repeated_inspection_rounds += 1
                self._period = period
                break

    def repetition(self, step):
        return self._period if self._batch_step == step - 1 else 0

    def should_refocus(self, step):
        """Notice AA, but only refocus once on AAA, ABAB or ABCABC."""
        period = self.repetition(step)
        if not period or self.repeat_focus_step is not None:
            return False
        return period > 1 or (len(self._batch_keys) >= 3 and self._batch_keys[-3] == self._batch_keys[-1])

    def due_for_focus(self, threshold):
        """One opportunity per invocation, never after an action or new guidance."""
        return (0 < threshold <= self.inspection_rounds and self.only_inspected
                and self.repeat_focus_step is None and self.inspection_focus_step is None
                and not self.edit_proposals and not self.command_proposals)

    def reset_inspections(self, *, after_command=False):
        self.failures = FailureRounds()
        self._reset_reminder()
        self.only_inspected = False
        self._after_command = after_command
        self._investigated_before_command = after_command and self.total_inspection_rounds >= INSPECTION_REMINDER_ROUNDS
        self.skipped_repair_step = None

    def model_response(self, step, schemas, requests, *, draft=None):
        self.model_responses += 1
        self.failures = self.failures.begin(step, len(requests))
        offered = {item["function"]["name"] for item in schemas}
        if offered.intersection({"edit_file", "edit_lines", "patch_files"}):
            self.text_edit_offered_rounds += 1
        self.unoffered_tools.update(name if name in TOOL_NAMES else "unknown"
                                    for name, _, _ in requests if name not in offered)
        if draft is not None and draft.offered:
            self.patch_retries["offered"] += 1
            if draft.failed is None:
                self.patch_retries["quoted_offered"] += 1
        for name, args, _ in requests:
            if name == "patch_files" and isinstance(args, dict) and "retry_batch" in args:
                self.patch_retries["requested"] += 1
        self.command_proposals += sum(name in COMMANDS for name, _, _ in requests)
        count = sum(_edit(name, args) for name, args, _ in requests)
        if count and self.first_edit_step is None:
            self.first_edit_step = step
        self.edit_proposals += count

    def approved(self, name):
        if name in COMMANDS:
            self.command_approvals += 1

    def skip_remaining(self):
        """Guidance or clarification explicitly settles all remaining sibling calls."""
        pending = self.edit_proposals - self.edit_outcomes.total()
        if pending > 0:
            self.edit_outcomes["skipped"] += pending

    def observe(self, step, name, result, *, arguments=None, declined=False, pending_write=False,
                unavailable_repair=False):
        self.failures = self.failures.observe(step, name, result, blocked=declined or pending_write or unavailable_repair)
        if name == "run" and isinstance(result, CommandNotStarted):
            # Count the approval. A proven launch failure cannot invalidate
            # the baseline by itself or restore an invalidated one.
            self.approved_commands += 1
            self._reset_reminder()
            return
        # Normal exit gives us a new point to count from. It says nothing
        # about what the command changed, even when it returned zero.
        settled_command = (name == "run" and (self.only_inspected or self._after_command)
                           and isinstance(result, dict) and command_settled(result)
                           and not (arguments or {}).get("background") and not result.get("partial"))
        if unavailable_repair:
            # The application skipped the whole response before dispatch.
            # Count skipped proposals, but no tool interrupted the investigation.
            self.skipped_repair_step = step
        elif name not in INSPECTIONS and name != "update_plan":
            self.only_inspected = False
            self._after_command = False
        if not isinstance(result, dict):
            return
        if _edit(name, arguments):
            outcome = "uncertain" if pending_write else _edit_outcome(name, result, declined)
            self.edit_outcomes[outcome] += 1
            if outcome in {"changed", "partial"} and self.first_change_step is None:
                self.first_change_step = step
        if name in APPROVAL_ACTIONS and result.get("approved") is True:
            # An approved attempt can have uncertain effects. Reset exploration
            # without inferring a file change or check success from its output.
            self.reset_inspections(after_command=settled_command)
            if name in COMMANDS:
                self.approved_commands += 1
                if type(result.get("returncode")) is int:
                    self.command_exit_codes += 1
            if _edit(name, result) and _confirmed_change(result):
                self.file_changes += 1
            return
        if ("error" in result or result.get("approved") is False
                or any(result.get(flag) for flag in UNCERTAIN)):
            return
        if name in INSPECTIONS:
            self.inspection_calls += 1
            if step != self._last_counted_step:
                self.total_inspection_rounds += 1
                self._last_counted_step = step
            if step != self._last_inspection_step:
                self.inspection_rounds += 1
                self._last_inspection_step = step

    def report(self):
        outcomes = self.edit_outcomes.copy()
        pending = self.edit_proposals - outcomes.total()
        if pending > 0:
            outcomes["unsettled"] = pending
        return WorkSummary(model_responses=self.model_responses, text_edit_offered_rounds=self.text_edit_offered_rounds,
                           unoffered_calls=self.unoffered_tools.total(),
                           unoffered_tools=tuple(self.unoffered_tools.items()),
                           patch_retries=tuple(self.patch_retries.items()),
                           inspection_rounds=self.total_inspection_rounds, inspection_calls=self.inspection_calls,
                           repeated_inspection_rounds=self.repeated_inspection_rounds,
                           failure_hints=self.failure_hints, repair_source_windows=self.repair_source_windows,
                           repeat_focus_step=self.repeat_focus_step,
                           inspection_focus_step=self.inspection_focus_step,
                           command_proposals=self.command_proposals, approved_commands=self.command_approvals,
                           command_exit_codes=self.command_exit_codes, edit_proposals=self.edit_proposals,
                           first_edit_step=self.first_edit_step, first_change_step=self.first_change_step,
                           edit_outcomes=tuple(outcomes.items()), prepared_task_maps=self.prepared_task_maps,
                           prepared_task_map_bytes=self.prepared_task_map_bytes,
                           prepared_task_sources=self.prepared_task_sources,
                           prepared_task_source_bytes=self.prepared_task_source_bytes,
                           fast_from_step=self.fast_from_step, reasoning_stop_step=self.reasoning_stop_step)

    def snapshot(self):
        return {"source_inspection_calls": self.inspection_calls,
                "source_inspection_rounds_since_approved_action_or_guidance": self.inspection_rounds,
                "confirmed_file_tool_changes": self.file_changes,
                "approved_run_calls": self.approved_commands}

    def reminder(self, *, read_only):
        if not self.prolonged_inspection:
            return ""
        return ("\nApplication observations of model-requested tools this invocation: " + json.dumps({**self.snapshot(), "read_only": read_only})
                + ". These counts do not prove sufficient evidence, unchanged files or task completion. "
                "Consider which specific uncertainty another inspection would resolve. For requested implementation, "
                "use sufficient evidence for a focused proposal and leave time to verify every stated behavior, "
                "including error and fallback cases. For review or read-only requests, finish findings when supported; "
                "no edit is required. Never bypass a rejection or treat these observations as action approval.")
