"""Validate fixed repository task inventories and disclose only predefined failure names."""

import hashlib
import json


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate result key")
        result[key] = value
    return result


def decode(result):
    if (type(result.get("returncode")) is not int or result["returncode"] not in (0, 1)
            or any(result.get(key) for key in ("timed_out", "output_limited", "output_truncated", "error", "outcome"))
            or not isinstance(result.get("output"), str) or len(result["output"]) > 65536):
        raise ValueError("invalid process result")
    data = json.loads(result["output"], object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise ValueError("expected an object")
    return data


def validate(result, contract):
    """The supervisor derives counts and releases only predefined test names."""
    rows = decode(result)
    if (len(rows) != contract["count"] or any(len(name) > 1024 for name in rows)
            or hashlib.sha256("\n".join(sorted(rows)).encode()).hexdigest() != contract["suite"]
            or any(v not in ("passed", "failed", "skipped") for v in rows.values())):
        raise ValueError("unexpected test inventory")
    failed = {k for k, v in rows.items() if v == "failed"}
    skipped = sum(v == "skipped" for v in rows.values())
    if bool(result["returncode"]) != bool(failed):
        raise ValueError("inconsistent test return code")
    known = sorted(failed.intersection(contract["missing"]))
    return {"schema": 1, "passed": not failed and not skipped, "collected": len(rows),
            "checks_passed": len(rows) - len(failed) - skipped, "skipped": skipped, "failed": known,
            "other_failures": len(failed) - len(known)}


def post_check(result, contract):
    if result.get("approved") is False:
        return {"status": "rejected"}
    try:
        data = decode(result)
        count = contract["count"]
        if (result.get("approved") is not True or set(data) != {
                "schema", "passed", "collected", "checks_passed", "skipped", "failed", "other_failures"}
                or type(data["schema"]) is not int or data["schema"] != 1
                or any(type(data[key]) is not int or not 0 <= data[key] <= count
                       for key in ("collected", "checks_passed", "skipped", "other_failures"))
                or data["collected"] != count or not isinstance(data["failed"], list)
                or any(name not in contract["missing"] for name in data["failed"])
                or data["failed"] != sorted(set(data["failed"]))
                or data["checks_passed"] + len(data["failed"]) + data["other_failures"] + data["skipped"] != count
                or data["passed"] is not (data["checks_passed"] == count)
                or data["passed"] is not (result["returncode"] == 0)):
            raise ValueError
        return {"status": "passed" if data.pop("passed") else "failed", **data}
    except (KeyError, ValueError, TypeError, RecursionError):
        return {"status": "incomplete"}
