"""Exact single-file patch hunks, translated to revision-pinned line edits."""
import io
import re

from .line_edits import line_ending, replace_lines
from .search import normalize_read_ranges

HEADER = re.compile(r"@@ -([0-9]{1,7})(?:,([0-9]{1,7}))? \+([0-9]{1,7})(?:,([0-9]{1,7}))? @@(?: .*)?")
NO_NEWLINE = "\\ No newline at end of file"
PREFIX_ERROR = "Use space for exact context, + or - for changes (even empty lines). Or use edits with lines[]."

# Public diagnostics contain only static advice and coordinates in the proposal.
FORMAT_ERRORS = {
    "bare_cr": "Use LF or CRLF in the patch. Put each added line on its own + line.",
    "empty_hunk": "Empty @@ hunk requires a change. Remove the extra @@ or supply -old and +new lines.",
    "missing_anchor": "An insertion requires unique adjacent context. Prefix the original line with one space. "
                      "Reuse a current read_id and observed lines. For an empty file use @@ -0,0 +1 @@ and +added.",
    "missing_change": "Context-only @@ hunk requires a +addition or -deletion. "
                      "Remove unused context hunks or put the change inside this hunk.",
}


def patch_format_hint(result):
    failure = result.get("edit_failure")
    if not isinstance(failure, dict):
        return
    issue = failure.get("issue")
    header = failure.get("suggested_header")
    if failure.get("reason") == "patch_prefix":
        hint = PREFIX_ERROR
    elif (failure.get("reason") in ("patch_counts", "patch_coordinates") and isinstance(header, str)
          and re.fullmatch(r"@@ -[0-9]{1,7},[0-9]{1,7} \+[0-9]{1,7},[0-9]{1,7} @@", header)):
        hint = f"Check the proposed header {header} and resubmit. Nothing was written."
    elif failure.get("reason") == "patch_format" and isinstance(issue, str) and issue in FORMAT_ERRORS:
        hint = FORMAT_ERRORS[issue]
    else:
        return
    positions = (result.get("stopped_file"), failure.get("hunk"), failure.get("patch_line"))
    if all(type(n) is int and 1 <= n <= 1_000_000 for n in positions):
        file, hunk, line = positions
        return f"[patch] File {file}, hunk {hunk}, patch line {line}. " + hint


class PatchFailure(ValueError):
    """Bounded facts about the first rejected hunk. Never contains source text."""

    def __init__(self, message, hunk, reason, *, total_lines=None, candidate=None, **facts):
        super().__init__(message)
        self.candidate = candidate
        self.details = {"hunk": hunk, "reason": reason, **facts}
        if total_lines:
            locations = facts.get("first_matches") or facts.get("anchor_lines") or []
            if "line" in facts:
                locations = [facts["line"]]
            if locations:
                self.details["read_ranges"] = normalize_read_ranges(
                    [[max(1, n - 2), min(total_lines, n + 2)] for n in locations])


def _anchor_lines(source, old_lines, check):
    # Prefer a rare line over a repeated delimiter for navigation only.
    anchors = {}
    for body, _ in old_lines[:64]:
        anchor = body.strip()
        if 0 < len(anchor) <= 256:
            anchors[anchor] = []
        if len(anchors) == 3:
            break
    if not anchors:
        return []
    for number, (body, _) in enumerate(source, 1):
        if number % 256 == 0:
            check()
        hits = anchors.get(body.strip())
        if hits is not None and len(hits) < 4:
            hits.append(number)
    return min(filter(bool, anchors.values()), key=len, default=[])[:3]


def _prefix_failure(hunk, line):
    return PatchFailure(f"Patch line {line}. " + PREFIX_ERROR, hunk, "patch_prefix", patch_line=line)


def _patch_line(lines, index, hunk):
    # A lone CR would become a physical line boundary after hunk counting.
    line = lines[index]
    if "\r" in line:
        raise PatchFailure(FORMAT_ERRORS["bare_cr"], hunk, "patch_format",
                           issue="bare_cr", patch_line=index + 1)
    return line


def _context_start(source, old_lines, check, hunk, physical, bare_blank):
    if bare_blank and not any(body.strip() for body, _ in old_lines):
        # A missing prefix alone must never choose an insertion point.
        raise _prefix_failure(hunk, bare_blank)
    if any(unterminated for _, unterminated in old_lines[:-1]):
        raise PatchFailure("context hunk requires complete source lines with a single optional EOF marker",
                           hunk, "patch_format")
    check()
    needle = "\n" + "".join(body + ("" if unterminated else "\n") for body, unterminated in old_lines)
    if old_lines[-1][1]:
        # An explicitly unterminated old line can only match at physical EOF.
        start = len(source) - len(needle) if source.endswith(needle) else -1
    else:
        start = source.find(needle)
        second = source.find(needle, start + 1) if start >= 0 else -1
        if second >= 0:
            matches = [source.count("\n", 0, pos) + 1 for pos in (start, second)]
            raise PatchFailure("context hunk is ambiguous; include more unchanged lines or use a numbered hunk",
                               hunk, "patch_ambiguous", first_matches=matches, total_lines=len(physical))
    if start < 0:
        if bare_blank:
            raise _prefix_failure(hunk, bare_blank)
        anchors = _anchor_lines(physical, old_lines, check)
        raise PatchFailure("context hunk not found; reread the exact source lines",
                           hunk, "patch_not_found", anchor_lines=anchors, total_lines=len(physical))
    return source.count("\n", 0, start)


def parse_edits(text, patch, maximum, check):
    """Resolve all hunks against the unchanged source, including context lines."""
    check()
    if not isinstance(patch, str) or not patch or len(patch) > maximum or len(patch.encode('utf-8')) > maximum:
        raise ValueError('patch must be nonempty UTF-8 unified hunks within 512 KiB')
    marker = 1 if text.startswith('\ufeff') else 0
    source = []
    endings = set()
    for index, line in enumerate(io.StringIO(text[marker:], newline='')):
        if index % 256 == 0:
            check()
        ending = line_ending(line)
        source.append((line[:-len(ending)] if ending else line, ending))
        if ending:
            endings.add(ending)
    # The patch's line separators are transport framing, not file EOL changes.
    lines = patch.replace('\r\n', '\n').split('\n')
    if lines[-1] == '':
        lines.pop()
    try:
        return _parse_hunks(lines, source, endings, check)
    except PatchFailure as failure:
        if failure.candidate and "\0" not in patch:
            # Try a single header change against the same immutable source.
            # Never return the trial edits or move the old-side anchor.
            index = failure.details["patch_line"] - 1
            size = len(patch.encode("utf-8")) - len(lines[index].encode("utf-8")) + len(failure.candidate)
            if size > maximum:
                raise
            lines[index] = failure.candidate
            try:
                trial = _parse_hunks(lines, source, endings, check)
                updated = replace_lines(text, trial, check)
            except ValueError:
                pass
            else:
                if updated != text and len(updated.encode("utf-8")) <= maximum:
                    failure.details["suggested_header"] = failure.candidate
        raise


def _parse_hunks(lines, source, endings, check):
    contextual = lines[0] == "@@"
    # Normalize the search view only. Replacement still uses original EOLs.
    context_source = "\n" + "".join(body + ("\n" if ending else "") for body, ending in source) if contextual else ""
    edits, cursor, delta, previous_end, previous_start = [], 0, 0, 0, -1
    previous_context_only = False
    while cursor < len(lines):
        check()
        hunk = len(edits) + 1
        header_line = cursor + 1
        marker_line = _patch_line(lines, cursor, hunk)
        header = HEADER.fullmatch(marker_line)
        if len(edits) == 32 or (header is None and marker_line != "@@"):
            raise PatchFailure("patch requires 1-32 @@ hunks with no file headers, fences or routing directives",
                               hunk, "patch_format")
        if contextual != (marker_line == "@@"):
            raise PatchFailure("patch cannot mix numbered and context hunks", hunk, "patch_format")
        cursor += 1
        payload = []
        bare_blank = None
        old_size = new_size = 0
        while cursor < len(lines) and not lines[cursor].startswith('@@'):
            if len(payload) % 256 == 0:
                check()
            line = _patch_line(lines, cursor, hunk)
            if not line:
                # Git diff.suppressBlankEmpty omits the space on unchanged empty
                # lines. Count both sides and verify the original line as usual.
                if cursor + 1 < len(lines) and lines[cursor + 1] == NO_NEWLINE:
                    raise _prefix_failure(hunk, cursor + 1)
                bare_blank = bare_blank or cursor + 1
                line = " "
            elif line[0] not in ' +-':
                raise _prefix_failure(hunk, cursor + 1)
            kind, body = line[0], line[1:]
            old_size += kind != "+"
            new_size += kind != "-"
            cursor += 1
            unterminated = cursor < len(lines) and lines[cursor] == NO_NEWLINE
            if unterminated:
                cursor += 1
            payload.append((kind, body, unterminated))
        if contextual:
            old_lines = [(body, unterminated) for kind, body, unterminated in payload if kind != "+"]
            # A separate, nonblank source precondition may precede a change.
            # Keep it in the hunk list for exact matching, ordering and limits.
            # The next hunk must still be unique across the entire source.
            context_only = all(kind == " " for kind, _, _ in payload)
            can_precede_change = (not previous_context_only and cursor < len(lines) and lines[cursor] == "@@"
                                  and any(body.strip() for body, _ in old_lines))
            if not old_lines or (context_only and not can_precede_change):
                issue = "missing_anchor" if not old_lines else "missing_change"
                if not payload:
                    issue = "empty_hunk"
                raise PatchFailure(FORMAT_ERRORS[issue], hunk, "patch_format",
                                   issue=issue, patch_line=header_line)
            start = _context_start(context_source, old_lines, check, hunk, source, bare_blank)
            previous_context_only = context_only
            old_count, new_count = old_size, new_size
        else:
            old_start, old_count, new_start, new_count = [int(value) if value is not None else 1 for value in header.groups()]
            start = old_start - bool(old_count)
            target = new_start - bool(new_count)
            counts_wrong = (old_count, new_count) != (old_size, new_size) or not (old_count or new_count)
            if counts_wrong or target != start + delta:
                candidate = None
                if old_count and old_size and old_start:
                    expected = start + delta + bool(new_size)
                    candidate = f"@@ -{old_start},{old_size} +{expected},{new_size} @@"
                if counts_wrong:
                    raise PatchFailure("patch hunk counts must match complete payload lines", hunk, "patch_counts",
                                       payload_old=old_size, payload_new=new_size, patch_line=header_line, candidate=candidate)
                raise PatchFailure("invalid new hunk position after earlier changes", hunk, "patch_coordinates",
                                   patch_line=header_line, candidate=candidate)
            if (max(old_start, old_count, new_start, new_count) > 1000000
                    or (old_count and not old_start) or (new_count and not new_start)):
                raise PatchFailure("invalid patch line coordinates", hunk, "patch_coordinates")
        if start < previous_end or start == previous_start or start + old_count > len(source):
            raise PatchFailure("patch hunks overlap, are out of order, or have invalid coordinates",
                               hunk, "patch_coordinates")
        old_seen, replacement = 0, []
        for index, (kind, body, unterminated) in enumerate(payload):
            if index % 256 == 0:
                check()
            if kind != '+':
                position = start + old_seen
                original, ending = source[position]
                if original != body or bool(ending) == unterminated:
                    raise PatchFailure(f'patch context/deletion mismatch at physical line {position + 1}; reread, no fuzzy matching',
                                       hunk, "patch_mismatch", line=position + 1, total_lines=len(source),
                                       eof_marker_mismatch=bool(ending) == unterminated)
                old_seen += 1
            if kind != '-':
                if kind == '+':
                    if len(endings) > 1 and not unterminated:
                        raise PatchFailure('mixed source line endings require explicit edits instead of patch additions',
                                           hunk, "patch_format")
                    ending = '' if unterminated else next(iter(endings), '\n')
                if replacement and not replacement[-1].endswith(('\r', '\n')):
                    raise PatchFailure('unterminated patch line must be the final output line', hunk, "patch_format")
                replacement.append(body + ending)
        edits.append({'start_line': start + 1, 'end_line': start + old_count, 'new': ''.join(replacement)})
        previous_start, previous_end = start, start + old_count
        delta += new_count - old_count
    check()
    return edits


def apply(text, patch, maximum, check):
    return replace_lines(text, parse_edits(text, patch, maximum, check), check)
