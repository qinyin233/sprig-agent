"""One full privacy scan per selected text file, keeping only bounded excerpts."""

import codecs
from collections import deque
import re

from .text_tail import reverse_spans


_EOL = re.compile(br"\r\n?|\n")


def _checked_blocks(chunks, policy, secrets):
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    # All built-in credential patterns are detectable within 64 characters.
    # Include the real preceding character for the negative lookbehind. A
    # configured value may span several blocks, even in unselected text.
    keep = max(64, max(map(len, secrets), default=0))
    overlap, shifted = "", False
    cr = b""
    try:
        for chunk in chunks:
            if b"\0" in chunk:
                raise ValueError("binary files are not supported")
            sample = overlap + decoder.decode(chunk)
            policy.check_text(sample, start=int(shifted))
            if any(secret in sample for secret in secrets):
                raise ValueError("range attachment source contains a configured secret")
            shifted = shifted or len(sample) > keep
            overlap = sample[-keep:]
            block = cr + chunk
            # Never count CRLF as two line breaks across a chunk boundary.
            if block.endswith(b"\r"):
                cr = b"\r"
                block = block[:-1]
            else:
                cr = b""
            if block:
                yield block
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        raise ValueError("file must be UTF-8 text") from None
    if cr:
        yield cr


def _portions(data, first, breaks, intervals):
    """Return slices of this block belonging to requested physical lines."""
    spans = {key: (max(0, key[0] - first), min(breaks + 1, key[1] + 1 - first))
             for key in intervals if key[0] <= first + breaks and key[1] >= first}
    offsets = {0: 0, breaks + 1: len(data)}
    needed = {n for pair in spans.values() for n in pair} - offsets.keys()
    if needed:
        for number, match in enumerate(_EOL.finditer(data), 1):
            if number in needed:
                offsets[number] = match.end()
                needed.remove(number)
                if not needed:
                    break
    for key, (start, end) in spans.items():
        yield key, data[offsets[start]:offsets[end]]


def selected_text(chunks, ranges, tails, *, policy, secrets, ready, limit, remaining, size_error):
    """Decode requested lines only after the entire bounded stream was accepted."""
    windows = {pair: bytearray() for pair in ranges}
    recent = deque()
    retained, first, unfinished = 0, 1, False
    for block in _checked_blocks(chunks, policy, secrets):
        ready()
        breaks = block.count(b"\r") + block.count(b"\n") - block.count(b"\r\n")
        if windows:
            for pair, piece in _portions(block, first, breaks, windows):
                remaining -= len(piece)
                if remaining < 0 or len(windows[pair]) + len(piece) > limit:
                    raise ValueError(size_error)
                windows[pair].extend(piece)
        if tails:
            recent.append(block)
            retained += len(block)
            # An extra byte distinguishes a full first line from a clipped one.
            while retained - len(recent[0]) > limit:
                retained -= len(recent.popleft())
        first += breaks
        unfinished = not block.endswith((b"\r", b"\n"))
    total = first - 1 + int(unfinished)
    if any(end > total for _, end in windows):
        raise ValueError("file range ends after EOF; choose lines within the file")
    lines = {pair: data.decode("utf-8") for pair, data in windows.items()}
    endings = {}
    if tails:
        suffix = b"".join(recent)
        required = {min(n, total) for n in tails}
        if not total:
            endings[0] = ""
        for number, (start, _) in enumerate(reverse_spans(suffix, max(required), ready), 1):
            if number not in required:
                continue
            size = len(suffix) - start
            remaining -= size
            if size > limit or remaining < 0:
                raise ValueError(size_error)
            endings[number] = suffix[start:].decode("utf-8")
        if not required.issubset(endings):
            raise ValueError(size_error)
    return lines, endings, total
