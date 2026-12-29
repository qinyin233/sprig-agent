"""Decode model data without silently choosing between conflicting instructions."""

import json
import math

OMITTED_ARGUMENTS_KEY = "invalid_arguments_omitted"


class _InvalidValue(ValueError):
    pass


class _DuplicateKey(_InvalidValue):
    def __init__(self, key):
        super().__init__("duplicate_key")
        self.field = key if key in {"path", "read_id", "files", "edits", "patch", "start_line",
                                     "end_line", "new", "old", "lines"} else None


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey(key)
        result[key] = value
    return result


def _finite(text):
    value = float(text)
    if not math.isfinite(value):
        raise _InvalidValue("nonfinite_number")
    return value


def model_json(raw):
    """Check the envelope too, before a Messages input object loses duplicate keys."""
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=_finite, parse_float=_finite)


def argument_value(raw, *, depth=0):
    """Decode one complete JSON value subject to the model argument limits."""
    value = model_json(raw)
    _validate(value, depth)
    return value


def _validate(value, depth=0):
    # Bound recursion independently of the interpreter's JSON decoder and avoid
    # allocating a second list proportional to the width of a large array.
    if isinstance(value, str):
        if not value.isascii():
            value.encode("utf-8")
    elif isinstance(value, (dict, list)):
        if depth >= 64:
            raise _InvalidValue("too_deep")
        if isinstance(value, dict):
            for key in value:
                _validate(key, depth + 1)
            value = value.values()
        for child in value:
            _validate(child, depth + 1)


_HINTS = {
    "duplicate_key": "Use each object key only once.",
    "nonfinite_number": "Use finite JSON numbers.",
    "invalid_unicode": "Use valid Unicode without unpaired surrogates.",
    "too_deep": "Keep objects and arrays within 64 levels.",
    "not_object": "Send one JSON object with named fields.",
    "omitted": "Replace the history marker with a fresh proposal.",
    "syntax": "Check quotes, commas and brackets.",
    "escape": "Escape backslashes and quotes.",
    "control": "Escape control characters and newlines.",
    "unfinished_string": "Close strings. Split large edits.",
    "extra_data": "Send one JSON object per tool call.",
}
ARGUMENT_ERRORS = frozenset(_HINTS)


def _edit_hint(name, field):
    # Select only fixed instructions. Unrecognized keys and their values are private.
    if name == "patch_files" and field in {"files", "path", "read_id"}:
        return "One files[] array. Use one object per path."
    if name in {"edit_lines", "edit_file"} and field in {"path", "read_id"}:
        return "Target one file per call. Use one path."
    if name == "edit_file" and field in {"edits", "old", "new"}:
        return "One edits[] array. One old/new pair per object."
    if name == "patch_files" and field in {"old", "replacements"}:
        return "One replacements[] array per file. One old/new pair per object."
    if name in {"patch_files", "edit_lines"} and field in {"start_line", "end_line", "edits", "new", "lines"}:
        return "Use edits[] with one range per object. Combine lines in lines[]."
    if name in {"patch_files", "edit_lines"} and field == "patch":
        return "One patch per file. Separate hunks with @@."
    return None


def _duplicate_error(name, field=None):
    hint = _edit_hint(name, field)
    advice = "Duplicate key. " + hint if hint else _HINTS["duplicate_key"]
    return {"error": f"tool arguments are not valid JSON. {advice} Propose again.",
            "argument_error": "duplicate_key"}


def tool_arguments(function):
    """Return an executable object or a bounded, content-free rejection. Never repair input."""
    name = function["name"]
    position = ""
    try:
        value = argument_value(function["arguments"])
        if not isinstance(value, dict):
            raise _InvalidValue("not_object")
        if OMITTED_ARGUMENTS_KEY in value:
            raise _InvalidValue("omitted")
        return name, value, None
    except json.JSONDecodeError as exc:
        position = f" at line {exc.lineno}, column {exc.colno}"
        if exc.msg.startswith("Invalid control character"):
            reason = "control"
        elif "escape" in exc.msg:
            reason = "escape"
        elif exc.msg.startswith("Unterminated string"):
            reason = "unfinished_string"
        elif exc.msg == "Extra data":
            reason = "extra_data"
        else:
            reason = "syntax"
    except _DuplicateKey as exc:
        return name, None, _duplicate_error(name, exc.field)
    except _InvalidValue as exc:
        reason = str(exc)
    except RecursionError:
        reason = "too_deep"
    except UnicodeError:
        reason = "invalid_unicode"
    except ValueError:
        reason = "syntax"
    hint = _HINTS[reason]
    if name == "edit_lines" and reason in ("syntax", "escape", "control", "unfinished_string"):
        hint += " Prefer lines[]."
    if reason == "omitted":
        return name, None, {"error": hint, "argument_error": reason}
    problem = "tool arguments must be an object" if reason == "not_object" else "tool arguments are not valid JSON"
    return name, None, {"error": f"{problem}{position}. {hint} Propose again.", "argument_error": reason}


def argument_receipts(calls, requests):
    """Account for known failures while sizing a preceding valid read."""
    return {call["id"]: json.dumps(error, ensure_ascii=False)
            for call, (_, _, error) in zip(calls, requests) if error}


def edit_batch_error(error):
    return {**error, "batch_preflight": "failed", "batch_writes_completed": 0}


def matches_argument_error(function, content, *, batch):
    """Check an exact receipt. Older duplicate-key receipts predate edit-specific guidance."""
    _, _, error = tool_arguments(function)
    if error is None:
        return False

    def matches(row):
        return content == json.dumps(edit_batch_error(row) if batch else row, ensure_ascii=False)

    return matches(error) or (error["argument_error"] == "duplicate_key" and matches(_duplicate_error(function["name"])))
