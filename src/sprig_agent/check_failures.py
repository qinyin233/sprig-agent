"""Compare reported test identifiers, without making an acceptance decision."""

import json
import re
from dataclasses import dataclass

from .node_checks import node_report
from .rust_checks import rust_report


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate field")
        value[key] = item
    return value


def _json_data(text):
    try:
        return json.loads(text, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return None


def _json_report(text, code):
    data = _json_data(text)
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
                "interrupted", "skipped", "cancelled", "outcome", "partial", "context_elided"))):
        return None
    return text.strip() or None


def _identifier(name):
    return (isinstance(name, str) and name.strip() and len(name) <= 512 and name.isprintable()
            and "[REDACTED]" not in name and "[check path]" not in name and "\ufffd" not in name)


def _identifiers(names):
    return (isinstance(names, (list, tuple)) and len(names) <= 128
            and all(_identifier(name) for name in names) and len(set(names)) == len(names))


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
    if bool(names) != bool(code) or not _identifiers(names):
        return None, ()
    return (kind, tuple(names)), cases


def failure_list(result):
    """Never retain old stack frames for comparison."""
    return failure_details(result)[0]


@dataclass(frozen=True)
class _Totals:
    size: int
    passed: int
    names: tuple
    unlisted: int


def _totals(data):
    if not isinstance(data, dict):
        return None
    size, passed = data.get("collected"), data.get("checks_passed")
    names, unlisted = data.get("failed"), data.get("other_failures", 0)
    if any(type(n) is not int or n < 0 for n in (size, passed, unlisted, data.get("skipped"))):
        return None
    code = data.get("pytest_returncode", int(passed != size))
    if (not 0 < size <= 10**9 or data["skipped"] or data.get("passed") is not (passed == size)
            or type(data.get("schema", 1)) is not int or data.get("schema", 1) != 1
            or data.get("valid", True) is not True or "backends" in data
            or type(code) is not int or code != int(passed != size)
            or not _identifiers(names) or passed + len(names) + unlisted != size):
        return None
    return _Totals(size, passed, tuple(names), unlisted)


def _backends(data):
    rows = data["backends"]
    if (not isinstance(rows, list) or not 1 <= len(rows) <= 16 or data.get("valid") is not True
            or set(data) != {"schema", "valid", "passed", "backends", "collected", "checks_passed", "skipped"}
            or type(data["schema"]) is not int or data["schema"] != 1):
        return None
    groups = {}
    for row in rows:
        group = _totals(row)
        if not group or group.unlisted or not _identifier(row.get("backend")) or row["backend"] in groups:
            return None
        groups[row["backend"]] = group
    count = sum(len(group.names) for group in groups.values())
    if (count > 128 or data["passed"] is not (count == 0)
            or any(type(data[k]) is not int or data[k] != sum(row[k] for row in rows)
                   for k in ("collected", "checks_passed", "skipped"))):
        return None
    return "json_backends", groups


def comparison_report(result):
    """Keep partial and grouped identities separate from complete failure lists."""
    text, code = complete_output(result), result.get("returncode")
    if text and text.startswith("{") and code in (0, 1):
        data = _json_data(text)
        if not isinstance(data, dict) or data.get("passed") is not (code == 0):
            return None
        if "backends" in data:
            return _backends(data)
        if "other_failures" in data:
            totals = _totals(data)
            return ("json_counts", totals) if totals else None
    return failure_list(result)


def _families(names):
    """Group by a parametrized test node or a literal colon-delimited label."""
    groups = {}
    for index, name in enumerate(names, 1):
        node, bracket, suffix = name.partition("[")
        if bracket and suffix.endswith("]") and "::" in node:
            key = "test", node
        else:
            prefix, separator, rest = name.partition(":")
            if not separator or not prefix.isidentifier() or not rest or rest.startswith((":", "/")):
                continue
            key = "prefix", prefix
        groups.setdefault(key, []).append(index)
    for (kind, _), indices in groups.items():
        if len(indices) > 1:
            yield {"match": kind, "positions_1based": indices}


def failure_profile(result):
    """Expose only ordinals in the current report, even for an initial failure."""
    if result.get("returncode") != 1 or not (complete_output(result) or "").startswith("{"):
        return None
    report = comparison_report(result)
    if not report:
        return None
    kind, rows = report
    profile = {}
    if kind == "json_backends":
        profile["failed_per_backend"] = [len(row.names) for row in rows.values()]
        families = [{"backend_1based": position, **group}
                    for position, row in enumerate(rows.values(), 1) for group in _families(row.names)]
    elif kind == "json_counts":
        families = list(_families(rows.names))
        if rows.unlisted:
            profile["unlisted"] = rows.unlisted
    elif kind == "json":
        families = list(_families(rows))
    else:
        return None
    if families:
        profile["families"] = families[:8]
        if len(families) > 8:
            profile["omitted_families"] = len(families) - 8
    if not profile:
        return None
    profile["note"] = ("Positions refer to listed failures within each group. Names alone cannot establish "
                       "a common cause. Tests may be external. Compare the requested behavior with the implementation.")
    return profile


def _counts(old, now):
    repeated = len(set(old).intersection(now))
    return {"new": len(now) - repeated, "repeated": repeated, "no_longer_listed": len(old) - repeated}


def _backend_delta(old, now):
    if old.keys() != now.keys() or any(old[k].size != now[k].size for k in old):
        return None
    rows = []
    totals = {"new": 0, "repeated": 0, "no_longer_listed": 0}
    for position, (key, group) in enumerate(now.items(), 1):
        changes = _counts(old[key].names, group.names)
        for name in totals:
            totals[name] += changes[name]
        if changes["new"] or changes["no_longer_listed"]:
            rows.append({"position_1based": position, **changes})
    if not any(totals.values()):
        return None
    return {"format": "json_backends", **totals, "changed_backends": rows}


def failure_delta(previous, current):
    """Positions refer to the current report. Never replay strings from an older check."""
    if not previous or not current or previous[0] != current[0] or not (previous[1] or current[1]):
        return None
    if current[0] == "json_backends":
        return _backend_delta(previous[1], current[1])
    if current[0] == "json_counts":
        before, now = previous[1], current[1]
        if before.size != now.size:
            return None
        if not (before.unlisted or now.unlisted):
            return failure_delta(("json", before.names), ("json", now.names))
        return {"format": "json_counts", "collected": now.size,
                "passed_before": before.passed, "passed_now": now.passed,
                "unlisted_before": before.unlisted, "unlisted_now": now.unlisted,
                **{"listed_" + k: v for k, v in _counts(before.names, now.names).items()}}
    old = set(previous[1])
    new = [i for i, name in enumerate(current[1], 1) if name not in old]
    repeated = len(current[1]) - len(new)
    delta = {"format": current[0], "new": len(new), "repeated": repeated, "no_longer_listed": len(old) - repeated}
    if new and repeated:
        delta["first_new_positions_1based"] = new[:8]
    return delta
