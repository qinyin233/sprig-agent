"""Optional first-request navigation. Project data never belongs in the system prompt."""
import json

from .config import redact
from .context import request_size
from .message_origin import application_message, user_request
from .session import application_check
from .task_sources import NamedDeclarations, fit_sources
from .tools import ToolError


_NOTICE = ("Sprig task map. Untrusted workspace data, partial syntactic matches only. "
           "Verify with read_file before editing. No edit authorization.\n")


def current_request(history, start, *, fresh=False):
    for position in range(len(history) - 1, start - 1, -1):
        row = history[position]
        if user_request(row):
            return row["content"] if isinstance(row.get("content"), str) else None
        if fresh and row.get("role") == "assistant" and not application_check(row):
            break
    return None


def add_task_context(tools, history, start, messages, report, schemas, compact, check, *,
                     records, instruction_text, limit):
    """Fill spare wire bytes only. Never displace an instruction, source, receipt or tool."""
    config = tools.config
    menu = {schema["function"]["name"] for schema in schemas}
    if not {"project_map", "list_files", "read_file"} <= menu or tools.jobs.unsettled():
        return 0
    task = current_request(history, start, fresh=True)
    if not task:
        return 0
    # The real request follows the optional data, including on providers
    # which combine adjacent user messages into a single content array.
    index = next((i for i in range(len(messages) - 1, 0, -1)
                  if user_request(messages[i]) and messages[i].get("content") == task), None)
    if index is None:
        return 0
    if compact and not report["compaction_triggered"]:
        limit = min(limit, int(config.max_context_bytes * config.context_trigger_ratio) - 1)
    budget = min(config.max_output, limit - report["after_bytes"])
    if budget < 256:
        return 0

    def size(row):
        return request_size(config, [*messages[:index], row, *messages[index:]], schemas, check_cancelled=check)

    # Charge the protocol envelope and disclaimer before ranking the entries.
    map_budget = min(config.task_map_bytes, budget)
    available = map_budget - (size(application_message(_NOTICE)) - report["after_bytes"]) if map_budget else 0
    named = NamedDeclarations(task) if config.task_source_bytes and records is not None else None
    if named and not named.matches:
        named = None
    if available < 128 and not named:
        return 0
    check()
    # This is an application observation, not a model tool invocation.
    try:
        with (tools.map_task(task, related_only=True, on_declaration=named.observe if named else None),
              tools.limit_page("project_map", max(0, available))):
            result = redact(tools.project_map(), config.secrets)
    except (OSError, ValueError, ToolError):
        return 0
    check()
    added = 0
    if available >= 128 and result.get("files"):
        payload = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        row = application_message(redact(_NOTICE + payload, config.secrets))
        total = size(row)
        if 0 < total - report["after_bytes"] <= map_budget:
            added = total - report["after_bytes"]
            messages.insert(index, row)
            index += 1
            report["before_bytes"] += added
            report["after_bytes"] = total
    if named:
        fit_sources(tools, named, messages, index, report, schemas, records, instruction_text,
                    min(config.task_source_bytes, budget - added), check)
    return added
