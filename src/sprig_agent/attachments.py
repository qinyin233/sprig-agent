"""Explicit file snapshots, including complete selected UTF-8 lines."""
from dataclasses import dataclass
import os

from .attachment_windows import selected_text
from .config import redact
from .search import normalize_read_ranges
from .text_tail import MAX_TAIL_LINES
from .tools import ToolError
from .image_inputs import IMAGE_KEY, MAX_IMAGE_BATCH_BYTES, encode_image, is_image
from .message_origin import application_message

MAX_FILE_BYTES = 1024 * 1024
MAX_BATCH_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class LineSelection:
    path: str
    start: int
    end: int

    def __post_init__(self):
        normalize_read_ranges([[self.start, self.end]])


def line_bounds(start, end):
    if any(not (value.isascii() and value.isdecimal() and len(value) <= 7) for value in (start, end)):
        raise ValueError("file range requires decimal start and end line numbers")
    return tuple(normalize_read_ranges([[int(start), int(end)]])[0])


@dataclass(frozen=True, slots=True)
class TailSelection:
    path: str
    count: int

    def __post_init__(self):
        if type(self.count) is not int or not 1 <= self.count <= MAX_TAIL_LINES:
            raise ValueError(f"file tail requires 1 to {MAX_TAIL_LINES} lines")


def tail_count(value):
    if not (value.isascii() and value.isdecimal() and len(value) <= 4 and 1 <= int(value) <= MAX_TAIL_LINES):
        raise ValueError(f"file tail requires 1 to {MAX_TAIL_LINES} lines")
    return int(value)


def selection(path, lines):
    if not path:
        raise ValueError("use /add [--tail COUNT | --lines START END | --] PATH")
    if len(lines) == 1:
        return TailSelection(path, lines[0])
    return LineSelection(path, *lines) if lines else path


def attachment_query(argument):
    """Parse only explicit initial options. Keep spaces and quotes in the actual path."""
    option = argument.split(None, 1)[:1]
    if option == ["--tail"]:
        parts = argument.split(None, 2)
        if len(parts) < 2:
            raise ValueError("use /add --tail COUNT PATH")
        count = tail_count(parts[1])
        return f" --tail {count}", parts[2] if len(parts) > 2 else "", (count,)
    if option == ["--lines"]:
        parts = argument.split(None, 3)
        if len(parts) < 3:
            raise ValueError("use /add --lines START END PATH")
        start, end = line_bounds(*parts[1:3])
        return f" --lines {start} {end}", parts[3] if len(parts) > 3 else "", (start, end)
    if option == ["--"]:
        parts = argument.split(None, 1)
        return " --", parts[1] if len(parts) > 1 else "", ()
    return "", argument, ()


def attachment_argument(argument):
    _, path, lines = attachment_query(argument)
    return selection(path, lines)


def snapshots(config, tools, paths, check_cancelled):
    if not isinstance(paths, (list, tuple)) or not 1 <= len(paths) <= 16:
        raise ValueError("attach between 1 and 16 workspace files at a time")
    frames, summary, versions, image_bytes = [], [], [], 0
    # Bound both the source scan and the attached content. JSON preflight
    # separately accounts for redaction, escaping and the rest of the request.
    remaining = MAX_BATCH_BYTES
    scan_remaining = config.attachment_scan_bytes
    initial_secrets = config.secrets
    selections = {}
    range_sources = {}
    size_error = "attachment exceeds the 1 MiB file limit or remaining 2 MiB batch byte limit; no partial content attached"

    def ready():
        check_cancelled()
        tools._check_cancelled()
        tools.root.ensure_open()
        tools._require_tool("read_file")

    def capture(path, limit, group=()):
        nonlocal scan_remaining
        if path.lower().endswith(".pdf"):
            raise ValueError("use /pdf or --pdf to send a PDF with fresh approval")
        with tools._parent(path) as (parent, name), parent.open_read(name) as handle:
            before = os.fstat(handle.fileno())
            if before.st_size > scan_remaining:
                label = ("8 MiB" if config.attachment_scan_bytes == 8 * 1024 * 1024
                         else f"{config.attachment_scan_bytes} byte")
                raise ValueError(f"attachment batch exceeds the {label} source scan limit")
            if not 0 <= before.st_size <= limit:
                raise ValueError(size_error)
            limit = min(limit, scan_remaining)
            consumed = 0

            def chunks():
                nonlocal consumed
                while True:
                    ready()
                    chunk = handle.read(min(65536, limit - consumed + 1))
                    if not chunk:
                        return
                    if not consumed:
                        tools._text_header(chunk)
                    consumed += len(chunk)
                    if consumed > limit:
                        raise ValueError("attachment grew beyond its byte limit; no partial content attached")
                    yield chunk

            if group:
                intervals = {(s.start, s.end) for s in group if isinstance(s, LineSelection)}
                tails = {s.count for s in group if isinstance(s, TailSelection)}
                data = selected_text(chunks(), intervals, tails, policy=tools.policy, secrets=initial_secrets,
                                     ready=ready, limit=MAX_FILE_BYTES, remaining=remaining, size_error=size_error)
            else:
                data = bytearray()
                for block in chunks():
                    data.extend(block)
            ready()
            revision = tools._revision(before)
            if tools._revision(os.fstat(handle.fileno())) != revision or consumed != before.st_size:
                raise ValueError("attachment changed while reading; retry the selection")
        scan_remaining -= consumed
        return data, revision

    try:
        for selection in paths:
            if isinstance(selection, (LineSelection, TailSelection)):
                ready()
                selections.setdefault(tools._parts(selection.path), []).append(selection)
        for selection in paths:
            ready()
            ranged = isinstance(selection, (LineSelection, TailSelection))
            path = selection.path if ranged else selection
            parts = tools._parts(path)
            if ranged:
                if parts not in range_sources:
                    range_sources[parts] = capture(path, scan_remaining, selections[parts])
                (windows, endings, total), revision = range_sources[parts]
                if isinstance(selection, TailSelection):
                    count = min(selection.count, total)
                    content = endings[count]
                    metadata = {"path": path, "tail": selection.count, "total_lines": total,
                                "lines": [total - count + 1, total] if total else []}
                else:
                    content = windows[selection.start, selection.end]
                    metadata = {"path": path, "lines": [selection.start, selection.end]}
                size = len(content.encode("utf-8"))
                if size > min(MAX_FILE_BYTES, remaining):
                    raise ValueError(size_error)
                frame = {**metadata, "content": content}
                receipt = {**metadata, "bytes": size}
            else:
                raw, revision = capture(path, min(remaining, MAX_FILE_BYTES))
                size = len(raw)
                if is_image(raw):
                    image = encode_image(bytes(raw), ready)
                    image_bytes += 3 * (len(image["data"]) // 4) - image["data"].count("=")
                    if image_bytes > MAX_IMAGE_BATCH_BYTES:
                        raise ValueError("normalized image batch exceeds 2 MiB")
                    frame = {"path": path, "image": image}
                    receipt = {"path": path, "bytes": size, "media_type": image["media_type"],
                               "width": image["width"], "height": image["height"]}
                else:
                    frame = {"path": path, "content": tools._decode(raw)}
                    receipt = {"path": path, "bytes": size}
            ready()
            remaining -= size
            frames.append(frame)
            summary.append(receipt)
            versions.append((path, parts, revision))

        # Ordinary edits, replacements and privacy revocations during another
        # selected read invalidate the batch. This is not a multi-file lock.
        for path, parts, revision in versions:
            ready()
            tools._parts(path)
            with tools._parent(path) as (parent, name), parent.open_read(name) as handle:
                if tools._revision(os.fstat(handle.fileno())) != revision:
                    raise ValueError("attachment changed while preparing the batch; retry the selection")
        ready()
        for _, parts, _ in versions:
            if config.project_instructions:
                tools.instructions.register(parts[:-1])
        if initial_secrets != config.secrets:
            raise ValueError("protected values changed while preparing the batch; retry the selection")
        frames, summary = redact(frames, config.secrets), redact(summary, config.secrets)
        ready()
    except (OSError, ToolError, ValueError) as error:
        raise ValueError("cannot attach file: " + redact(str(error), config.secrets)) from None
    return frames, summary


def snapshot_message(frames, prefix, secrets):
    import json
    data, selected = [], []
    for row in frames:
        if "image" in row:
            image = {"path": row["path"], **row["image"]}
            selected.append(image)
            data.append({key: value for key, value in image.items() if key != "data"})
        else:
            data.append(row)
    message = application_message(redact(prefix + "\n" + json.dumps(data, ensure_ascii=False), secrets))
    if selected:
        message[IMAGE_KEY] = selected
    return message
