"""Explicit file snapshots, including complete selected UTF-8 lines."""
from dataclasses import dataclass
import io
import os

from .config import redact
from .search import normalize_read_ranges
from .tools import MAX_READ, ToolError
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


def _selected_lines(text, selection, ready):
    lines = []
    for number, line in enumerate(io.StringIO(text, newline=""), 1):
        if number % 4096 == 0:
            ready()
        if number >= selection.start:
            lines.append(line)
        if number == selection.end:
            return "".join(lines)
    raise ValueError("file range ends after EOF; choose lines within the file")


def snapshots(config, tools, paths, check_cancelled):
    if not isinstance(paths, (list, tuple)) or not 1 <= len(paths) <= 16:
        raise ValueError("attach between 1 and 16 workspace files at a time")
    frames, summary, versions, image_bytes = [], [], [], 0
    # Bound both the source scan and the attached content. JSON preflight
    # separately accounts for redaction, escaping and the rest of the request.
    remaining = MAX_BATCH_BYTES
    scan_remaining = MAX_READ
    range_sources = {}
    size_error = "attachment exceeds the 1 MiB file limit or remaining 2 MiB batch byte limit; no partial content attached"

    def ready():
        check_cancelled()
        tools._check_cancelled()
        tools.root.ensure_open()
        tools._require_tool("read_file")

    def capture(path, limit):
        nonlocal scan_remaining
        raw = bytearray()
        with tools._parent(path) as (parent, name), parent.open_read(name) as handle:
            before = os.fstat(handle.fileno())
            if before.st_size > scan_remaining:
                raise ValueError("attachment batch exceeds the 8 MiB source scan limit")
            if not 0 <= before.st_size <= limit:
                raise ValueError(size_error)
            limit = min(limit, scan_remaining)
            while True:
                ready()
                chunk = handle.read(min(65536, limit - len(raw) + 1))
                if not chunk:
                    break
                raw.extend(chunk)
                if len(raw) > limit:
                    raise ValueError("attachment grew beyond its byte limit; no partial content attached")
            ready()
            revision = tools._revision(before)
            if tools._revision(os.fstat(handle.fileno())) != revision or len(raw) != before.st_size:
                raise ValueError("attachment changed while reading; retry the selection")
        scan_remaining -= len(raw)
        return raw, revision

    try:
        for selection in paths:
            ready()
            ranged = isinstance(selection, LineSelection)
            path = selection.path if ranged else selection
            parts = tools._parts(path)
            if ranged:
                if parts not in range_sources:
                    raw, revision = capture(path, MAX_READ)
                    text = tools._decode(raw)
                    if any(secret in text for secret in config.secrets):
                        raise ValueError("range attachment source contains a configured secret")
                    range_sources[parts] = (text, revision)
                text, revision = range_sources[parts]
                content = _selected_lines(text, selection, ready)
                size = len(content.encode("utf-8"))
                if size > min(MAX_FILE_BYTES, remaining):
                    raise ValueError(size_error)
                bounds = [selection.start, selection.end]
                frame = {"path": path, "lines": bounds, "content": content}
                receipt = {"path": path, "lines": bounds, "bytes": size}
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
