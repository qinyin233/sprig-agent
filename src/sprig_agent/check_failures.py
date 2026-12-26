"""Compare reported test identifiers, without making an acceptance decision."""

import json
import re

from .node_checks import node_report
from .rust_checks import rust_report


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate field")
        value[key] = item
    return value


def _json_report(text, code):
    try:
        data = json.loads(text, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("failed"), list):
        return None
    failed = data["failed"]
    if (data.get("passed") is not (code == 0) or data.get("other_failures", 0) != 0
            or type(data.get("other_failures", 0)) is not int or type(data.get("pytest_returncode", code)) is not int
            or data.get("pytest_returncode", code) != code):
        return None
    if "collected" in data:
        counts = (data.get("checks_passed"), data.get("skipped", 0), data["collected"])
        if (any(type(n) is not int or n < 0 for n in counts)
                or counts[0] + counts[1] + len(failed) != counts[2] or counts[2] == 0):
            return None
    return "json", failed


def _pytest(lines):
    # Only the final short summary contains case IDs. Tracebacks may contain
    # arbitrary lines starting with FAILED, including quoted examples.
    summary = re.fullmatch(r"(.+) in [0-9.]+s(?: \([0-9:]+\))?", lines[-1].strip("= "))
    if not summary:
        return None
    counts = {}
    for item in summary[1].split(", "):
        row = re.fullmatch(r"([0-9]{1,9}) (failed|passed|skipped|xfailed|xpassed|deselected|warnings?|errors?)", item)
        if not row or row[2] in counts:
            return None
        counts[row[2]] = int(row[1])
    if any(key.startswith("error") for key in counts):
        return None
    expected = counts.get("failed", 0)
    if not expected:
        return ("pytest", []) if counts.get("passed") else None
    header = next((i for i in range(len(lines) - 2, -1, -1)
                   if lines[i].strip("= ") == "short test summary info"), None)
    if header is None:
        return None
    failed = []
    for line in lines[header + 1:-1]:
        if line.startswith("FAILED "):
            name = line[7:].split(" - ", 1)[0]
            if "::" not in name or "..." in name or name.count("[") != name.count("]"):
                return None
            failed.append(name)
    return ("pytest", failed) if len(failed) == expected else None


def _unittest(lines):
    if len(lines) < 3 or not re.fullmatch(r"Ran [1-9][0-9]* tests? in [0-9.]+s", lines[-3]):
        return None
    summary = re.fullmatch(r"(OK|FAILED)(?: \((.+)\))?", lines[-1])
    if not summary:
        return None
    counts = {}
    for item in summary[2].split(", ") if summary[2] else ():
        match = re.fullmatch(r"(failures|errors|skipped|expected failures)=([0-9]{1,9})", item)
        if not match or match[1] in counts:
            return None
        counts[match[1]] = int(match[2])
    failed = [line.partition(": ")[2] for line in lines if line.startswith(("FAIL: ", "ERROR: "))]
    if (len(failed) != counts.get("failures", 0) + counts.get("errors", 0)
            or bool(failed) != (summary[1] == "FAILED")):
        return None
    return "unittest", failed


def complete_output(result):
    """Bounded output from a completed, approved check."""
    code, text = result.get("returncode"), result.get("output")
    if (result.get("approved") is not True or type(code) is not int or not 0 <= code <= 255
            or "error" in result or not isinstance(text, str) or not 0 < len(text) <= 65536
            or any(result.get(flag, False) is not False for flag in (
                "timed_out", "output_limited", "output_truncated", "output_context_truncated",
                "interrupted", "skipped", "cancelled", "outcome", "context_elided"))):
        return None
    return text.strip() or None


def failure_details(result):
    """Return comparable identifiers and, separately, current test locations."""
    text, code = complete_output(result), result.get("returncode")
    if not text or code not in (0, 1, 101):
        return None, ()
    cases = ()
    if code in (0, 101) and "test result: " in text and (rust := rust_report(text.splitlines(), code)) is not None:
        cases = rust
        report = "rust", [case.identifier for case in cases]
    elif code == 101:  # Cargo also returns 101 for build and toolchain failures.
        return None, ()
    elif text.startswith("{"):
        report = _json_report(text, code)
    else:
        lines = text.splitlines()
        report = _unittest(lines) or _pytest(lines)
        if report is None and (node := node_report(lines)):
            kind, cases = node
            report = kind, [case.identifier for case in cases]
    if report is None:
        return None, ()
    kind, names = report
    if (bool(names) != bool(code) or len(names) > 128
            or any(not isinstance(name, str) or not name.strip() or len(name) > 512 or not name.isprintable()
                   or "[REDACTED]" in name or "[check path]" in name or "\ufffd" in name for name in names)
            or len(set(names)) != len(names)):
        return None, ()
    return (kind, tuple(names)), cases


def failure_list(result):
    """Never retain old stack frames for comparison."""
    return failure_details(result)[0]


def failure_delta(previous, current):
    """Positions refer to the current report. Never replay strings from an older check."""
    if not previous or not current or previous[0] != current[0] or not (previous[1] or current[1]):
        return None
    old = set(previous[1])
    new = [i for i, name in enumerate(current[1], 1) if name not in old]
    repeated = len(current[1]) - len(new)
    delta = {"format": current[0], "new": len(new), "repeated": repeated, "no_longer_listed": len(old) - repeated}
    if new and repeated:
        delta["first_new_positions_1based"] = new[:8]
    return delta
