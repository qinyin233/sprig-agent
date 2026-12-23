"""Bounded per-invocation tool observations, never task acceptance."""
import json

INSPECTIONS = frozenset({"list_files", "glob", "read_file", "search", "grep", "project_map"})
FILE_CHANGES = frozenset({"edit_file", "edit_lines", "patch_files", "file_action"})
APPROVAL_ACTIONS = FILE_CHANGES | {"run", "run_check", "mcp", "web_fetch", "job", "lsp"}
UNCERTAIN = ("timed_out", "output_limited", "skipped", "cancelled", "interrupted", "outcome", "partial")
INSPECTION_REMINDER_ROUNDS = 3


def request_guidance(config, step):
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
        self.inspection_calls = 0
        self.inspection_rounds = 0
        self.file_changes = 0
        self.approved_commands = 0
        self._last_inspection_step = None
        self.only_inspected = True

    @property
    def prolonged_inspection(self):
        return self.inspection_rounds >= INSPECTION_REMINDER_ROUNDS

    def reset_inspections(self):
        self.inspection_rounds = 0
        self._last_inspection_step = None
        # New guidance, an answer or an approved action changes the task.
        # Later reads cannot restore the initial baseline's relevance.
        self.only_inspected = False

    def observe(self, step, name, result):
        if name not in INSPECTIONS and name != "update_plan":
            self.only_inspected = False
        if not isinstance(result, dict):
            return
        if name in APPROVAL_ACTIONS and result.get("approved") is True:
            # An approved attempt can have uncertain effects. Reset exploration
            # without inferring a file change or check success from its output.
            self.reset_inspections()
            if name in {"run", "run_check"}:
                self.approved_commands += 1
            if ((name in FILE_CHANGES or name=="lsp" and result.get("action") in {'rename','apply_code_action'}) and result.get("changed") is True and "error" not in result
                    and not any(result.get(flag) for flag in UNCERTAIN)):
                self.file_changes += 1
            return
        if ("error" in result or result.get("approved") is False
                or any(result.get(flag) for flag in UNCERTAIN)):
            return
        if name in INSPECTIONS:
            self.inspection_calls += 1
            if step != self._last_inspection_step:
                self.inspection_rounds += 1
                self._last_inspection_step = step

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
