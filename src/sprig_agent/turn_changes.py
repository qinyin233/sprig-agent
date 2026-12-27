"""Undo or redo the attributed file edits of one user turn, with fresh approvals."""
import json

from .batch_restore import restore
from .change_receipts import EDIT_IDS
from .change_review import _guard, _visible, catalog
from .changes import ChangeError
from .config import redact, terminal_text
from .json_budget import encoded_size
from .message_origin import user_request
from .session import MAX_HISTORY_MESSAGES, MAX_SESSION, SessionError, validate_history
from .summary import fingerprint
from .tools import ToolError

USAGE = "Use /rewind, /rewind MESSAGE or /rewind undo|redo [MESSAGE] from /timeline"


def arguments(text):
    parts = text.split()
    action = parts.pop(0) if parts and parts[0] in ("undo", "redo") else ("show" if parts else "list")
    if not parts:
        return {"action": action}
    if len(parts) != 1 or not parts[0].isascii() or not parts[0].isdecimal() or not 1 <= len(parts[0]) <= 4:
        raise ValueError(USAGE)
    number = int(parts[0])
    if not 1 <= number <= MAX_HISTORY_MESSAGES or str(number) != parts[0]:
        raise ValueError(USAGE)
    return {"action": action, "message": number}


def _turns(messages, state, check):
    # User steering starts a new turn. Checks and other application notices do not.
    positions = {record["id"]: i for i, record in enumerate(state["records"])}
    groups, current = {}, None
    for number, row in enumerate(validate_history(messages) if messages else (), 1):
        check()
        if user_request(row):
            current = number
        if current is not None and EDIT_IDS in row:
            groups.setdefault(current, []).extend(row[EDIT_IDS])
    cursor = state["cursor"]
    for number, ids in reversed(groups.items()):
        kept = [positions[value] for value in ids if value in positions]
        if not kept:
            continue
        start, end = kept[0], kept[0] + len(ids)
        contiguous = len(kept) == len(ids) and kept == list(range(start, end))
        adjacent = contiguous and start <= cursor <= end and state["pending"] is None
        yield {"message": number, "edits": len(ids), "retained": len(kept),
               "contiguous": contiguous, "undo": cursor - start if adjacent else 0,
               "redo": end - cursor if adjacent else 0}, ids


def run(agent, messages, *, action="list", message=None, reviewed=None):
    """Local only. The caller records any actual or uncertain change in the conversation."""
    tools, config = agent.tools, agent.config
    try:
        if (action not in ("list", "show", "undo", "redo")
                or message is not None and (type(message) is not int or not 1 <= message <= MAX_HISTORY_MESSAGES)
                or action == "show" and message is None or action == "list" and message is not None):
            raise ValueError(USAGE)
        if agent._running or tools.config is not config:
            raise ValueError("wait for the current task to finish before inspecting turn backups")
        check = tools._check_cancelled
        encoded_size(messages, max_bytes=MAX_SESSION, check_cancelled=check)
        state, fresh = _guard(tools)
        groups = list(_turns(messages, state, check))
        if action == "list":
            result = {"turns": [row for row, _ in groups], "recorded_files_only": True,
                      "pending": state["pending"] is not None, "network_contacted": False}
            fresh()
        else:
            selected = next(((row, ids) for row, ids in groups
                             if (row["message"] == message if message is not None else row[action])), None)
            if selected is None:
                raise ValueError("no matching turn with retained edits at this cursor; inspect /rewind or /changes")
            row, ids = selected
            message = row["message"]
            if action == "show":
                result = catalog(tools, identities=set(ids)) | row | {"recorded_files_only": True}
                fresh()
            else:
                if not row[action]:
                    raise ValueError("turn backups are incomplete, interrupted or not at the history cursor; inspect /rewind")
                if reviewed is not None and reviewed != (tuple(ids), row["undo"], row["redo"]):
                    raise ValueError("the reviewed edits or cursor changed; reopen /rewind")
                if len(messages) >= MAX_HISTORY_MESSAGES:
                    raise ValueError("no space for a workspace change notice; start a new conversation")
                for record in state["records"]:
                    if record["id"] in ids:
                        _visible(tools, record)
                source = fingerprint(messages, len(messages), check)
                version, jobs = tools._conversation_version, tools.jobs.revision

                def recheck():
                    tools._require_tool("read_file")
                    if (agent._running or agent.config is not config or tools.config is not config
                            or tools._conversation_version != version or tools.jobs.unsettled()
                            or tools.jobs.revision != jobs or fingerprint(messages, len(messages), check) != source):
                        raise ValueError("workspace activity or conversation changed; reselect the turn")

                fresh()
                recheck()
                target = ids[0] if action == "undo" else ids[-1]
                return restore(tools, action + "-turn", target=target, turn=message, recheck=recheck)
        if len(json.dumps(result, ensure_ascii=False).encode()) > min(config.max_output, 16384):
            raise ValueError("turn catalog exceeds the output budget; select a specific turn or increase max_output")
        return result
    except (ValueError, TypeError, OSError, RuntimeError, ToolError, SessionError, ChangeError, RecursionError) as exc:
        result = {"error": terminal_text(redact(str(exc), config.secrets))[:512], "network_contacted": False}
        if len(json.dumps(result, ensure_ascii=False).encode()) > config.max_output:
            result["error"] = "turn recovery failed; inspect /changes"
        return result
