"""Model proposal preflight. Suggest a fresh request, never repair or dispatch a guessed call."""
from difflib import get_close_matches
import hashlib
import json
import os
from pathlib import PurePosixPath

from .config import TOOL_NAMES
from .work_progress import APPROVAL_ACTIONS

_NO_CALLS = ". No calls ran. Submit a fresh batch using offered tools."


def command_key(config, name, arguments):
    """A negative match can only suppress a proposal, never permit execution."""
    if not isinstance(arguments, dict):
        return None
    if name == "run_check":
        number = arguments.get("index")
        if type(number) is not int or not 1 <= number <= len(config.checks):
            return None
        argv, cwd = config.fixed_checks()[number - 1]
    elif name == "run":
        argv = arguments.get("argv")
        cwd = arguments.get("cwd", ".")
        if not isinstance(argv, list) or not 1 <= len(argv) <= 256 or not all(isinstance(arg, str) for arg in argv):
            return None
        if not isinstance(cwd, str) or not cwd or len(cwd) > 4096 or sum(map(len, argv)) > 65536:
            return None
    else:
        return None
    path = str(PurePosixPath(cwd))
    return hashlib.sha256(json.dumps([argv, path.casefold() if os.name == "nt" else path]).encode()).digest()


DECLINED_COMMAND = ("User declined this command. Do not repeat it or bypass the refusal. "
                    "Use offered file tools for evidence or explain what remains unknown.")


def _hint(name, menu):
    if len(name) > 64 or not name.isascii() or not name.isidentifier():
        return ""
    name = name.lower()
    if name in {"edit_files", "apply_patch", "apply_diff", "patch_file", "edit_line"}:
        candidates = ("patch_files", "edit_lines", "edit_file")
    elif name == "read_files":
        candidates = ("read_file",)
    elif name in TOOL_NAMES:
        # A disabled tool should not be replaced by a similarly named one.
        candidates = (name,)
    else:
        candidates = get_close_matches(name, TOOL_NAMES, n=1, cutoff=0.80)
    selected = [tool for tool in candidates if tool in menu][:2]
    if not selected:
        return ""
    return " Check the schema for " + " or ".join(selected) + "."


def unknown_tool(name, schemas):
    menu = {row["function"]["name"] for row in schemas}
    return {"error": "unknown tool" + _hint(name, menu)}


def rejected_unknown_call(function, content):
    """Recognize only a large, impossible call and its matching application receipt."""
    if '"unknown tool' not in content:
        return False
    name, raw = function["name"], function.get("arguments")
    if name in TOOL_NAMES or not isinstance(raw, str) or len(raw) <= 256:
        return False
    # Historical menus can differ from today's. Rebuild the exact receipt with
    # only the bounded, known alternatives present in this one response.
    hint = _hint(name, {tool for tool in TOOL_NAMES if tool in content})
    return content in (json.dumps({"error": "unknown tool" + hint}),
                       json.dumps({"approved": False, "skipped": True, "error": "unknown tool" + _NO_CALLS + hint}))


def blocked_action_batch(requests, schemas):
    """Independent text reads can succeed. Never start half of a proposed action."""
    if len(requests) < 2 or not any(
            name in APPROVAL_ACTIONS or (name == "read_file" and args and args.get("image") is True)
            for name, args, _ in requests):
        return None
    menu = {row["function"]["name"] for row in schemas}
    for name, _, _ in requests:
        if name in menu or (name == "search" and "grep" in menu):
            continue  # Older saved conversations use the original text search.
        reason = "unknown tool" if name not in TOOL_NAMES else "tool not offered"
        return reason + _NO_CALLS + _hint(name, menu)
    return None
