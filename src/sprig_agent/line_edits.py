"""Revision-pinned physical line replacements with explicit text or line arrays."""

import io

_ENDING_LABELS = {"\n": "LF", "\r\n": "CRLF", "\r": "CR"}


def argument_error(path, edits, patch, extra, *, missing):
    """Explain an invalid outer shape without echoing fields or rewriting a proposal."""
    if path is missing:
        issue, hint = "path", "Supply the workspace path."
    elif extra.keys() & {"start_line", "end_line", "new", "lines"}:
        issue, hint = "nested_fields", "Put start_line/end_line and lines or new in each edits item."
    elif "patches" in extra:
        issue, hint = "patches", "Use singular patch with all hunks in one string."
    elif extra:
        issue, hint = "extra", "Remove unknown top-level fields."
    elif (edits is missing) == (patch is missing):
        issue, hint = ("neither" if edits is missing else "both"), "Choose exactly one form."
    elif patch is not missing and not isinstance(patch, str):
        issue, hint = "patch_text", "Put all hunks in one string."
    elif edits is not missing and not isinstance(edits, list):
        issue, hint = "edits_array", "Use a JSON array of objects, without extra quotes."
    else:
        return None
    return {"error": f"Use path, read_id and either patch (@@) or edits (array). {hint} Needs new approval.",
            "changed": False, "edit_failure": {"reason": "edit_arguments"}, "argument_shape": issue}


class DuplicateBOM(ValueError):
    def __init__(self):
        self.details = {"reason": "duplicate_bom"}
        super().__init__("Duplicate UTF-8 BOM. Omit the extra leading U+FEFF. Line edits preserve the file marker.")


class LineEndingFailure(ValueError):
    """Identify the rejected edit without returning any file or proposal text."""

    def __init__(self, index, edge, endings):
        self.details = {"reason": "missing_line_ending", "index": index, "edge": edge}
        where = "trailing" if edge == "end" else "leading"
        message = f"Edit {index} needs a {where} line ending in new."
        if len(endings) == 1:
            ending = next(iter(endings))
            self.details["eol"] = ending
            label = _ENDING_LABELS[ending]
            message += f" Use {label} or lines." if edge == "end" else f" Start with {label}."
        super().__init__(message)


def line_ending(line):
    if line.endswith("\r\n"):
        return "\r\n"
    return line[-1:] if line.endswith(("\r", "\n")) else ""


def _source_endings(text):
    # Count CRLF as one boundary. Avoid classifying every physical line in Python.
    pairs = text.count("\r\n")
    endings = {"\r\n"} if pairs else set()
    if text.count("\r") > pairs:
        endings.add("\r")
    if text.count("\n") > pairs:
        endings.add("\n")
    return endings


def validate_edits(edits, maximum, check_cancelled):
    if not isinstance(edits, list) or not 1 <= len(edits) <= 32:
        raise ValueError("line_edits must contain between 1 and 32 replacements")
    size = 0
    for edit in edits:
        check_cancelled()
        if not isinstance(edit, dict) or edit.keys() not in (
                {"start_line", "end_line", "new"}, {"start_line", "end_line", "lines"}):
            raise ValueError("each line edit requires start_line, end_line and exactly one of new or lines")
        start, end = edit["start_line"], edit["end_line"]
        if (type(start) is not int or type(end) is not int or not 1 <= start <= 1000000
                or not start - 1 <= end <= 1000000):
            raise ValueError("invalid inclusive line range; insert with end_line=start_line-1")
        structured = "lines" in edit
        if structured and not isinstance(edit["lines"], list):
            raise ValueError("lines must be an array of strings")
        pieces = edit["lines"] if structured else (edit["new"],)
        for index, piece in enumerate(pieces, 1):
            if index % 256 == 0:
                check_cancelled()
            if not isinstance(piece, str):
                raise ValueError("new must be text and every lines entry must be a string")
            if structured and ("\r" in piece or "\n" in piece or "\0" in piece):
                raise ValueError("lines entries cannot contain CR, LF or NUL")
            # Count at least one byte for each generated terminator. The edit
            # backend checks the actual result, including any CRLF expansion.
            size += len(piece.encode("utf-8")) + (1 if structured else 0)
            if size > maximum:
                raise ValueError("combined line replacements exceed 512 KiB")


def replace_lines(text, edits, check_cancelled, *, review=None, positions=None):
    """Keep literal edits strict unless the caller can present a corrected diff."""
    wanted = {boundary for edit in edits for boundary in (edit["start_line"] - 1, edit["end_line"])}
    # UTF-8 BOM is a file marker, not part of a replaceable first line.
    marker = 1 if text.startswith("\ufeff") else 0
    position = marker
    boundaries = {0: position}
    use_source_endings = any(edit.get("lines") for edit in edits)
    total = 0
    for total, line in enumerate(io.StringIO(text[position:], newline=""), 1):
        if total % 256 == 0:
            check_cancelled()
        position += len(line)
        if total in wanted:
            boundaries[total] = position
    check_cancelled()
    if not wanted <= boundaries.keys():
        raise ValueError(f"line edit is beyond the end of the file ({total} physical lines)")
    endings = _source_endings(text)
    if use_source_endings and len(endings) > 1:
        raise ValueError("mixed source line endings require literal new text instead of lines")
    ending = next(iter(endings), "\n")
    spans = []
    for index, edit in enumerate(edits, 1):
        if "new" in edit:
            replacement = edit["new"]
        else:
            lines = edit["lines"]
            replacement = ending.join(lines) + ending if lines else ""
        spans.append((boundaries[edit["start_line"] - 1], boundaries[edit["end_line"]], replacement, index))
    spans.sort()
    if any(left[1] > right[0] or left[0] == right[0] for left, right in zip(spans, spans[1:])):
        raise ValueError("line edits overlap or share an insertion boundary")
    chunks, end, written, last = [], 0, 0, ""
    for start, stop, new, index in spans:
        prefix = text[end:start]
        prefix_last = prefix[-1] if prefix else last
        prefix_size = written + len(prefix)
        if new and stop < len(text) and not new.endswith(("\r", "\n")):
            if review is None or len(endings) != 1 or not _source_endings(new).issubset(endings):
                raise LineEndingFailure(index, "end", endings)
            # Keep the original request immutable. Only supply the absent
            # separator before existing text, never change internal or EOF bytes.
            new += ending
            review[index] = _ENDING_LABELS[ending]
        if (new and start == stop == len(text) and prefix_size > marker and prefix_last not in "\r\n"
                and not new.startswith(("\r", "\n"))):
            raise LineEndingFailure(index, "start", endings)
        if positions is not None:
            positions.append((index, stop, prefix_size, prefix_size + len(new)))
        chunks.extend((prefix, new))
        written, last = prefix_size + len(new), new[-1] if new else prefix_last
        end = stop
    chunks.append(text[end:])
    result = "".join(chunks)
    # The file marker is outside the line ranges. Check the assembled result
    # so adjacent edits cannot reintroduce it after a deletion.
    if result.startswith("\ufeff\ufeff") and not text.startswith("\ufeff\ufeff"):
        raise DuplicateBOM()
    return result
