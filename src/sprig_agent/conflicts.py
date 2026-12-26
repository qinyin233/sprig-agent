"""Local, explicitly selected resolutions of text markers. No Git commands or index writes."""
from dataclasses import dataclass
import hashlib
import io
import json
import re

from .changes import ChangeError
from .config import redact, terminal_text
from .syntax import first_parse_error


MAX_BLOCKS = 128
MAX_CHOICES = 32
CHOICES = ("ours", "theirs", "base", "both")
_VERSION = re.compile(r"[a-f0-9]{64}")


@dataclass(frozen=True, slots=True)
class Block:
    start: int
    end: int
    ours: str
    base: str | None
    theirs: str
    original: str

    def replacement(self, side):
        if side == "both":
            return self.ours + self.theirs
        if side == "ours":
            return self.ours
        if side == "theirs":
            return self.theirs
        if side == "base" and self.base is not None:
            return self.base
        raise ValueError("choose ours, theirs, both or an available base")


def parse(text, check):
    """Use physical lines. A label is untrusted text, never a branch or a command."""
    blocks = []
    start = width = 0
    left = ancestor = right = None
    for number, line in enumerate(io.StringIO(text.removeprefix("\ufeff"), newline=""), 1):
        if number % 128 == 1:
            check()
        char = line[0]
        if char not in "<|=>" or not line.startswith(char * 7):
            if start:
                sides.append(line)
                original.append(line)
            continue
        rest = line.rstrip("\r\n")
        tail = rest.lstrip(char)
        size = len(rest) - len(tail)
        if not start and char == "=":
            continue  # An ordinary section underline is not an opening marker.
        if size > 64 or (tail and (char == "=" or not tail.startswith(" "))) or (start and size != width):
            raise ValueError(f"unsupported or inconsistent conflict marker at line {number}")
        if char == "<" and not start:
            if len(blocks) >= MAX_BLOCKS:
                raise ValueError(f"review at most {MAX_BLOCKS} conflicts in one file")
            start, width = number, size
            original, sides = [line], []
            left = ancestor = right = None
        elif start and char == "|" and left is None:
            left, sides = "".join(sides), []
            original.append(line)
        elif start and char == "=" and right is None:
            if left is None:
                left = "".join(sides)
            else:
                ancestor = "".join(sides)
            right = sides = []
            original.append(line)
        elif start and char == ">" and right is not None:
            original.append(line)
            blocks.append(Block(start, number, left, ancestor, "".join(right), "".join(original)))
            start = 0
        else:
            raise ValueError(f"nested or misplaced conflict marker at line {number}")
    check()
    if start:
        raise ValueError(f"incomplete conflict starting at line {start}")
    return blocks


@dataclass(frozen=True, slots=True)
class Request:
    path: str
    snapshot: str | None = None
    block: int = 1
    offset: int = 0
    choices: tuple = ()


def request(target):
    """Keep the path as a literal suffix, including any internal spaces."""
    usage = ("/resolve PATH | /resolve --show N[:OFFSET] SNAPSHOT PATH | "
             "/resolve --apply N=ours,M=theirs SNAPSHOT PATH")
    if (not isinstance(target, str) or not target or len(target) > 5200
            or terminal_text(target) != target or "\n" in target):
        raise ValueError(usage)
    parts = target.split(None, 3)
    if not parts:
        raise ValueError(usage)
    if not parts[0].startswith("--"):
        return Request(target)
    if parts[0] == "--" and len(parts) > 1:
        return Request(target.split(None, 1)[1])
    if len(parts) != 4 or not _VERSION.fullmatch(parts[2]):
        raise ValueError(usage)
    action, spec, snapshot, path = parts
    if action == "--show" and re.fullmatch(r"[1-9][0-9]{0,2}(?::[0-9]{1,6})?", spec):
        block, _, offset = spec.partition(":")
        return Request(path, snapshot, int(block), int(offset or "0"))
    if action != "--apply":
        raise ValueError(usage)
    choices = {}
    for pair in spec.split(","):
        number, _, choice = pair.partition("=")
        if not re.fullmatch(r"[1-9][0-9]{0,2}", number) or choice not in CHOICES:
            raise ValueError(usage)
        if int(number) in choices or len(choices) == MAX_CHOICES:
            raise ValueError(f"select up to {MAX_CHOICES} different blocks once each")
        choices[int(number)] = choice
    return Request(path, snapshot, choices=tuple(sorted(choices.items())))


def _available(tools, writing):
    tools._check_cancelled()
    tools._require_tool("read_file")
    if tools.jobs.unsettled() or tools._edit_batch or tools._edit_preview or getattr(tools, "_restoring_batch", False):
        raise ValueError("wait for workspace operations before reviewing conflicts")
    if writing:
        tools._require_tool("edit_file")
        tools._require_tool("edit_lines")
        if tools.config.read_only:
            raise ValueError("read-only mode blocks conflict resolution")
        state = tools.history.state
        if state["pending"] is not None or state["cursor"] != len(state["records"]):
            raise ValueError("review pending changes or redo history in /changes before resolving")


def _version(tools, path, raw, info):
    state = tools.history.state
    tag = [path, tools._revision(info), tools.jobs.revision, tools._conversation_version,
           state["cursor"], state["records"][-1]["id"] if state["records"] else None]
    digest = hashlib.sha256(json.dumps(tag).encode())
    digest.update(raw)
    return digest.hexdigest()


def _page(tools, query, blocks, version):
    if not blocks and query.snapshot is None:
        return {"total": 0}
    if not 1 <= query.block <= len(blocks):
        raise ValueError("conflict block is out of range")
    block = blocks[query.block - 1]
    # Only normalize the display. Offsets count characters before control escaping.
    text = block.original.replace("\r\n", "\n").replace("\r", "\n")
    if query.offset >= len(text):
        raise ValueError("conflict page offset is out of range")
    header = {"snapshot": version, "block": query.block, "total": len(blocks), "start": block.start,
              "end": block.end, "base": block.base is not None, "offset": query.offset}
    cap = min(16384, tools.config.max_output)
    low, high = query.offset + 1, min(len(text), query.offset + cap)
    best = None
    while low <= high:
        tools._check_cancelled()
        end = (low + high) // 2
        candidate = {**header, "next": end if end < len(text) else None,
                     "text": terminal_text(text[query.offset:end])}
        visible = redact(candidate, tools.config.secrets)
        if len(json.dumps(visible, ensure_ascii=False).encode()) <= cap:
            best, low = visible, end + 1
        else:
            high = end - 1
    if best is None:
        raise ValueError("increase max_output to review this conflict")
    return best


def resolve(tools, target):
    from .tools import ToolError

    query = request(target)
    writing = bool(query.choices)
    _available(tools, writing)
    path = query.path
    tools._parts(path)
    if any(key in path for key in tools.config.secrets if key):
        raise ValueError("conflict path contains a configured secret")
    with tools._parent(path) as (fd, name):
        raw, info = tools._snapshot(fd, name)
        if info is None:
            raise ValueError("conflict file does not exist")
        text = tools._decode(raw)
        if any(key in text for key in tools.config.secrets if key):
            raise ValueError("conflict file contains a configured secret")
        version = _version(tools, path, raw, info)
        if query.snapshot is not None and query.snapshot != version:
            raise ValueError("conflict snapshot changed. Review the file again with /resolve PATH")
        blocks = parse(text, tools._check_cancelled)
        page = None if writing else _page(tools, query, blocks, version)
        _available(tools, writing)
        if _version(tools, path, raw, info) != version:
            raise ValueError("conflict snapshot changed. Review the file again with /resolve PATH")
        tools._parts(path)
        tools._unchanged(fd, name, raw, info)
    if not writing:
        return page

    edits = []
    for number, choice in query.choices:
        if not 1 <= number <= len(blocks):
            raise ValueError("conflict block is out of range")
        block = blocks[number - 1]
        edits.append({"start_line": block.start, "end_line": block.end, "new": block.replacement(choice)})

    def guard(current, stat):
        _available(tools, True)
        if stat is None or _version(tools, path, current, stat) != version:
            raise ValueError("conflict snapshot changed. Review the file again with /resolve PATH")

    try:
        result = tools._edit_file(path, sha256=hashlib.sha256(raw).hexdigest(), line_edits=edits, resolution=guard)
    except (OSError, ChangeError, ToolError, ValueError):
        if tools.history.state["pending"] is None:
            raise
        result = {"approved": True, "changed": False, "outcome": "uncertain",
                  "error": "Inspect the file and pending backup before continuing"}
    receipt = {"action": "resolve", "path": path,
               **{key: result[key] for key in ("approved", "changed", "error", "outcome") if key in result}}
    if result.get("changed"):
        receipt.update(resolved=len(edits), remaining=len(blocks) - len(edits))
    if len(json.dumps(receipt, ensure_ascii=False).encode()) > tools.config.max_output:
        receipt["path"] = "[path omitted]"
    if result.get("changed") and not receipt["remaining"] and (issue := first_parse_error(result.get("syntax"))):
        candidate = {**receipt, "syntax_error": issue}
        if len(json.dumps(redact(candidate, tools.config.secrets), ensure_ascii=False).encode()) <= tools.config.max_output:
            receipt = candidate
    return receipt
