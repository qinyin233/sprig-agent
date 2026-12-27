"""Session limits derived from the private usage ledger, including its inherited snapshot."""

MAX_LIMIT = 2**53 - 1
MAX_PARALLEL_REQUESTS = 4
LIMIT_FIELDS = ("max_session_requests", "max_session_request_bytes", "stop_after_session_tokens")


class SessionLimitExceeded(Exception):
    """A local refusal before starting the HTTP attempt."""


def configured_limits(config):
    return {key: value for key in LIMIT_FIELDS if (value := getattr(config, key)) is not None}


def _reported_tokens(counts):
    # Some APIs report input and output without a total. A missing field in
    # one response cannot be filled with tokens from a different response.
    known, tokens = counts["known"], counts["tokens"]
    if known["total_tokens"] == counts["attempts"]:
        return tokens["total_tokens"]
    if known["prompt_tokens"] == known["completion_tokens"] == counts["attempts"]:
        return tokens["prompt_tokens"] + tokens["completion_tokens"]
    return None


def limit_report(state, limits):
    if not limits:
        return {}
    # A fork already contains the cumulative snapshot of its ancestors.
    parts = [state]
    if state["inherited"]:
        parts.append(state["inherited"])
    pending = state["pending"]
    starts = pending if isinstance(pending, list) else [pending] if pending else []
    uncertain = sum(part["uncertain"] for part in parts)
    unknown_history = any(part["coverage_gap"] for part in parts)
    totals = {}
    if not unknown_history:
        totals["max_session_requests"] = (sum(part["counts"]["attempts"] for part in parts)
                                          + uncertain + len(starts))
        if not uncertain:
            totals["max_session_request_bytes"] = (sum(part["counts"]["request_bytes"] for part in parts)
                                                   + sum(start["request_bytes"] for start in starts))
            tokens = [_reported_tokens(part["counts"]) for part in parts]
            if not pending and None not in tokens:
                totals["stop_after_session_tokens"] = sum(tokens)
    report = {}
    for key, limit in limits.items():
        used = totals.get(key)
        report[key] = {"limit": limit, "used": used, "remaining": None if used is None else max(0, limit - used)}
    return report


def check_limits(state, limits, request_bytes, *, requests=1):
    if requests > 1 and "stop_after_session_tokens" in limits:
        raise SessionLimitExceeded("A reported token threshold requires serial requests.")
    for key, row in limit_report(state, limits).items():
        remaining = row["remaining"]
        if remaining is None:
            reason = "usage is incomplete"
        elif remaining < (request_bytes if key == "max_session_request_bytes" else requests):
            reason = f'{row["used"]} used of {row["limit"]}'
            if key == "max_session_request_bytes":
                reason += f", next request needs {request_bytes} bytes"
        else:
            continue
        raise SessionLimitExceeded(f"Session limit {key} ({reason}). Request not sent. "
                                   "Use /usage limits to review the session and inherited usage.")


def limit_label(report, *, chinese=False):
    if not report:
        return "未设置会话限额。" if chinese else "No session limits configured."
    names = ("模型请求次数", "累计请求体字节", "已报告 token 停止阈值") if chinese else (
        "Model HTTP attempts", "Request body bytes", "Reported token stop threshold")
    lines = ["会话限额（含继承用量）" if chinese else "Session limits (including inherited usage)"]
    for key, label in zip(LIMIT_FIELDS, names):
        if key not in report:
            continue
        row = report[key]
        if row["remaining"] is None:
            count = "未知" if chinese else "unknown"
            rest = "暂停发送" if chinese else "sending paused"
        else:
            count = f'{row["used"]:,}'
            rest = ("剩余 " if chinese else "remaining ") + f'{row["remaining"]:,}'
        lines.append(f'{label}  {count} / {row["limit"]:,}  {rest}')
    return "\n".join(lines)
