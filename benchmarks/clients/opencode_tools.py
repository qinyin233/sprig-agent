"""Restricted repository tools for the pinned OpenCode comparison only."""
import hashlib
import json
from pathlib import PurePosixPath
from typing import NamedTuple

from repository_broker import Stop
from sprig_agent.config import redact
from sprig_agent.tools import MAX_FILE, ToolError

STRING = {"type": "string"}
POSITIVE = {"type": "integer", "minimum": 1}


class EditIssue(ValueError):
    advice = {
        "unread": "Read the file before proposing a change.",
        "stale": "The file has changed. Read its current contents first.",
        "not_found": "No exact match. Read the current source and include the original indentation.",
        "ambiguous": "Multiple matches. Include unique surrounding context.",
        "unchanged": "The requested replacement changes nothing.",
    }


class Tool(NamedTuple):
    description: str
    properties: dict
    required: tuple = ()

    def schema(self, name):
        return {"name": name, "description": self.description, "inputSchema": {
            "type": "object", "properties": self.properties, "additionalProperties": False,
            "required": list(self.required)}}


TOOLS = {
    "read": Tool("Read lines from a workspace text file. Use a relative path. Offset starts at 1.",
                 {"filePath": STRING, "offset": POSITIVE, "limit": POSITIVE}, ("filePath",)),
    "list": Tool("List one directory of the workspace.", {"path": STRING}),
    "glob": Tool("Find files by glob pattern in the workspace.", {"pattern": STRING, "path": STRING}, ("pattern",)),
    "grep": Tool("Search workspace file text with RE2. Use include for a file glob.",
                 {"pattern": STRING, "path": STRING, "include": STRING}, ("pattern",)),
    "edit": Tool("After reading, replace exactly one occurrence in an existing source file. "
                 "Set replaceAll only to replace every occurrence. Requires approval.",
                 {"filePath": STRING, "oldString": STRING, "newString": STRING,
                  "replaceAll": {"type": "boolean"}}, ("filePath", "oldString", "newString")),
    "write": Tool("Replace an existing source file after reading it. Requires diff approval.",
                  {"filePath": STRING, "content": STRING}, ("filePath", "content")),
    "run_check": Tool("Request approval to run the fixed repository checks. No shell command or arguments.", {}),
}


def local_path(path):
    if not isinstance(path, str) or len(path) > 4096 or not path or "\\" in path or "\0" in path:
        raise ValueError
    path = PurePosixPath(path)
    if path.is_absolute():
        path = path.relative_to("/workspace")
    if ".." in path.parts:
        raise ValueError
    return str(path)


def _source(broker, name, args):
    path = local_path(args["filePath"])
    if name == "read":
        offset, limit = args.get("offset", 1), args.get("limit", 2000)
        if type(offset) is not int or type(limit) is not int or not 1 <= limit <= 2000 or not 1 <= offset <= MAX_FILE:
            raise ValueError
        text = broker._file({"operation": "read", "path": path})
        lines = text.splitlines()
        selected = (f"{i+offset}: {line}" for i, line in enumerate(lines[offset-1:offset-1+limit]))
        return f"{len(lines)} lines\n" + "\n".join(selected)
    if path not in broker.versions:
        raise EditIssue("unread")
    raw, before = broker.tools._read_validated(path, scan_limit=MAX_FILE)
    if hashlib.sha256(raw).digest() != broker.versions[path]:
        raise EditIssue("stale")
    if name == "edit":
        old, new = args["oldString"], args["newString"]
        every = args.get("replaceAll", False)
        if not isinstance(old, str) or not old or not isinstance(new, str) or type(every) is not bool:
            raise ValueError
        ending = "\r\n" if "\r\n" in before else "\n"
        old, new = (part.replace("\r\n", "\n").replace("\n", ending) for part in (old, new))
        if old == new:
            raise EditIssue("unchanged")
        if old not in before:
            raise EditIssue("not_found")
        if not every and before.find(old) != before.rfind(old):
            raise EditIssue("ambiguous")
        if len(before) + before.count(old) * (len(new) - len(old)) > MAX_FILE:
            raise ValueError
        text = before.replace(old, new)
    else:
        text = args["content"]
    broker._file({"operation": "write", "path": path, "text": text})
    return "File updated."


def execute(broker, name, args):
    if not broker.intact():
        raise Stop("verifier_modified")
    if len(broker.operations) >= broker.config.max_steps * 16:
        raise Stop("operation_limit")
    if name not in TOOLS:
        raise Stop("unexpected_tool")
    record = {"name": name, "success": False}
    broker.operations.append(record)
    broker.counts[name] = broker.counts.get(name, 0) + 1
    try:
        tool = TOOLS[name]
        if (not isinstance(args, dict) or set(args) - tool.properties.keys()
                or set(tool.required) - args.keys() or redact(args, broker.config.secrets) != args):
            raise ValueError
        if name in {"read", "edit", "write"}:
            text = _source(broker, name, args)
        elif name == "run_check":
            text = broker.run_check()
        else:
            options = dict(args, path=local_path(args.get("path", ".")))
            if "include" in options:
                options["glob"] = options.pop("include")
            value = broker.tools.execute("list_files" if name == "list" else name, options)
            value.pop("match_reads", None)
            text = json.dumps(value, ensure_ascii=False)
        if not broker.intact():
            raise Stop("verifier_modified")
        if redact(text, broker.config.secrets) != text:
            raise Stop("private_payload")
        data = text.encode()
        if len(data) > 16000:
            text = data[:15950].decode("utf-8", "ignore") + "\n[Output truncated. Narrow the request.]"
        record["success"] = True
        return {"content": [{"type": "text", "text": text}]}
    except EditIssue as error:
        reason = error.args[0]
        record["reason"] = reason
        return {"isError": True, "content": [{"type": "text", "text": EditIssue.advice[reason]}]}
    except (ValueError, KeyError, ToolError, TypeError, OSError):
        return {"isError": True, "content": [{"type": "text", "text": (
            "Tool request unavailable or declined. Use workspace paths, read current source before editing, "
            "and respect any refusal.")}]}
