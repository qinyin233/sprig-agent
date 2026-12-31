"""Local cards for app-owned fixed check observations, indexed by result message."""

from datetime import datetime, timedelta, timezone
from itertools import chain
import json
import locale
import os
from pathlib import PurePosixPath, PureWindowsPath
import re
import sys
import time
from urllib.parse import quote

from .config import redact, terminal_text
from .check_failures import comparison_report, failure_delta, failure_profile
from .json_budget import JSON_OPTIONS, JsonBudgetExceeded, encoded_size


OBSERVATION_KEY = "sprig_check_observation"
CHECK_PATHS_HIDDEN = "check_paths_hidden"
FAILURES = {"failed", "timed_out", "output_limited", "incomplete"}
USAGE = "Use /repro [OFFSET], show MESSAGE, source MESSAGE, run MESSAGE, report MESSAGE, or export MESSAGE PATH"


def command(argument):
    parts = argument.split(None, 2)
    if not parts:
        return {"offset": 0}
    if len(parts) == 1 and re.fullmatch(r"[0-9]{1,4}", parts[0]):
        return {"offset": int(parts[0])}
    if len(parts) >= 2 and re.fullmatch(r"[1-9][0-9]{0,3}", parts[1]):
        action, position = parts[0], int(parts[1])
        if len(parts) == 2 and action in {"show", "source", "run", "report"}:
            return {"action": action, "position": position}
        if len(parts) == 3 and action == "export" and parts[2].strip():
            return {"action": action, "position": position, "path": parts[2].strip()}
    raise ValueError(USAGE)


def check_observation(before, after):
    return {"before": None if before is None else [int.from_bytes(row[2], "big") for row in before],
            "after": None if after is None else [int.from_bytes(row[2], "big") for row in after],
            "platform": sys.platform, "python": list(sys.version_info[:3]), "time": int(time.time())}


def validate_observation(value):
    if (isinstance(value, dict) and set(value) == {"before", "after", "platform", "python", "time"}
            and isinstance(value["platform"], str) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", value["platform"])
            and isinstance(value["python"], list) and len(value["python"]) == 3
            and all(type(part) is int and 0 <= part <= 999 for part in value["python"])
            and type(value["time"]) is int and 0 <= value["time"] <= 253402239999):
        sizes = set()
        for hashes in (value["before"], value["after"]):
            if hashes is None:
                continue
            if (not isinstance(hashes, list) or not 1 <= len(hashes) <= 16
                    or any(type(digest) is not int or not 0 <= digest < 2 ** 256 for digest in hashes)):
                break
            sizes.add(len(hashes))
        else:
            if len(sizes) <= 1:
                return value
    raise ValueError("invalid fixed check observation metadata")


def _object(value):
    try:
        result = json.loads(value)
    except (ValueError, TypeError, RecursionError):
        return {}
    return result if isinstance(result, dict) else {}


def check_command(args):
    argv = args.get("argv")
    cwd = args.get("cwd", ".")
    if (set(args) in ({"argv"}, {"argv", "cwd"}) and isinstance(cwd, str) and cwd
            and isinstance(argv, list) and argv and all(isinstance(arg, str) for arg in argv)):
        return tuple(argv), cwd
    return None


def absolute_check_paths(argv):
    paths = set()
    for argument in argv:
        if not argument.startswith(("/", "\\")) and not (len(argument) >= 3 and argument[1] == ":"):
            continue
        windows, posix = PureWindowsPath(argument), PurePosixPath(argument)
        if windows.is_absolute() and len(windows.parts) > 1:
            paths.update((argument, argument.replace("\\", "/"), argument.replace("/", "\\")))
        elif posix.is_absolute() and len(posix.parts) > 1:
            paths.add(argument)
    if os.name == "nt":
        # Captured Windows programs may emit the system code page. The command
        # result decodes those bytes as UTF-8, with replacement for invalid data.
        paths.update(path.encode(locale.getencoding(), errors="replace").decode("utf-8", errors="replace")
                     for path in tuple(paths))
    return paths


def mask_check_paths(content, paths, *, plain_text=False):
    # Command output can contain either literal paths or serialized strings.
    # Also handle source log text being wrapped in a JSON tool result.
    spellings = set(paths) if plain_text else set()
    for path in paths:
        if "file:///" in content:
            # Python's Path.as_uri and Node's pathToFileURL disagree about
            # escaping characters such as parentheses. Mask both on the wire.
            local = path.replace("\\", "/")
            if not local.startswith("/"):
                local = "/" + local
            for safe in ("/:", "/:;@&=+$,!~*'()"):
                spellings.add("file://" + quote(local, safe=safe, errors="replace"))
        escaped = {json.dumps(path)[1:-1], json.dumps(path, ensure_ascii=False)[1:-1]}
        spellings.update(escaped)
        if not plain_text:
            spellings.update(json.dumps(value, ensure_ascii=False)[1:-1] for value in escaped)
    for spelling in sorted(spellings, key=len, reverse=True):
        content = content.replace(spelling, "[check path]")
    return content


def hide_check_paths(content, argv):
    return mask_check_paths(content, absolute_check_paths(argv))


def model_check_message(config, messages, index):
    """Show application checks by number while keeping the original argv local."""
    from .session import application_check
    row = messages[index]
    if "sprig_check" in row:
        phase = application_check(row)
        call = row["tool_calls"][0]
        command = check_command(_object(call["function"]["arguments"]))
        numbers = [number for number, check in enumerate(config.fixed_checks(), 1) if check == command]
        number = numbers[0] if len(numbers) == 1 else None
        description = f"Application fixed-check observation ({phase}" + (f", check {number}" if number else "")
        if number is not None and command[1] != ".":
            description += ", cwd " + json.dumps(command[1], ensure_ascii=False)
        description += ")."
        arguments = {"index": number} if number is not None else {}
        return {"role": "assistant", "content": description, "tool_calls": [
            {"id": call["id"], "type": "function", "function": {
                "name": "run_check", "arguments": json.dumps(arguments)}}]}
    if index and row.get("role") == "tool":
        intent = messages[index - 1]
        if application_check(intent) is not None and intent["tool_calls"][0]["id"] == row.get("tool_call_id"):
            command = check_command(_object(intent["tool_calls"][0]["function"]["arguments"]))
            output = hide_check_paths(row["content"], command[0] if command else ())
            if output is not row["content"]:
                return {**row, "content": output}
        content = row.get("content")
        if config.checks and isinstance(content, str) and '"historical"' in content and '"text"' in content:
            parent = index - 1
            while parent > 0 and messages[parent].get("role") == "tool":
                parent -= 1
            if any(call["id"] == row["tool_call_id"] and call["function"]["name"] == "read_log"
                   for call in messages[parent].get("tool_calls", ())):
                result = _object(content)
                if (isinstance(result.get("text"), str) and result.get(CHECK_PATHS_HIDDEN) is not True
                        and absolute_check_paths(chain.from_iterable(config.checks))):
                    # A legacy page may end in the middle of a private path.
                    # Keep its receipt and local text, but make the model reread
                    # a page from the path-projected view.
                    for key in ("text", "offset", "next_offset", "match_offset", "complete"):
                        result.pop(key, None)
                    result["note"] = "This old log page is available locally. Reread the log from offset 0 for a model-visible page."
                    return {**row, "content": json.dumps(result, ensure_ascii=False)}
    return row


def _status(result):
    if result.get("approved") is False:
        return "rejected"
    for flag in ("interrupted", "cancelled", "skipped", "timed_out", "output_limited"):
        if result.get(flag) is True:
            return flag
    if (result.get("approved") is not True or "error" in result or result.get("outcome")
            or type(result.get("returncode")) is not int or result["returncode"] < 0):
        return "incomplete"
    return "passed" if result["returncode"] == 0 else "failed"


def observation(messages, position):
    from .session import application_check
    if not 2 <= position <= len(messages):
        return None
    intent, observed = messages[position - 2:position]
    phase = application_check(intent)
    if phase is None or observed.get("role") != "tool":
        return None
    call = intent["tool_calls"][0]
    if call["id"] != observed.get("tool_call_id"):
        return None
    command = check_command(_object(call["function"]["arguments"]))
    if command is None:
        return None
    argv, cwd = command
    result = _object(observed.get("content"))
    return {"message": position, "phase": phase, "argv": list(argv), "cwd": cwd, "outcome": _status(result),
            "result": result, "samples": observed.get(OBSERVATION_KEY)}


def failure(messages, position):
    row = observation(messages or [], position)
    if row is None or row["outcome"] not in FAILURES:
        raise ValueError("select a failed or incomplete application fixed check result from /repro")
    return row


def retry_check(config, messages, position):
    observed = failure(messages, position)
    command = (tuple(observed["argv"]), observed["cwd"])
    if command not in config.fixed_checks():
        raise ValueError("this exact argv and cwd are not a current configured fixed check")
    return command


def source_preview(tools, messages, position):
    from .check_sources import display
    row = failure(messages, position)
    return display(tools, (tuple(row["argv"]), row["cwd"]), row["result"])


def _summary(row, *, runtime=False):
    result = {key: row[key] for key in ("message", "phase", "outcome")}
    status = row["result"].get("returncode")
    if type(status) is int:
        result["exit_code"] = status
    if runtime and row["samples"]:
        data = row["samples"]
        result["sprig_runtime"] = {"platform": data["platform"], "python": ".".join(map(str, data["python"]))}
        result["recorded_at_utc"] = (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=data["time"])).isoformat()
    return result


def catalog(config, messages, offset, *, limit=12):
    messages = messages or []
    rows = []
    checks = config.fixed_checks()
    for position in range(len(messages), 1, -1):
        row = observation(messages, position)
        if row is not None and row["outcome"] in FAILURES:
            program = row["argv"][0].replace("\\", "/").rsplit("/", 1)[-1]
            rows.append({**_summary(row), "program": redact(program[:40], config.secrets),
                         "rerun_available": (tuple(row["argv"]), row["cwd"]) in checks})
    page = {"failures": [], "offset": offset, "total": len(rows), "next_offset": None}
    budget = min(config.max_output, 8192)
    for row in rows[offset:offset + limit]:
        page["failures"].append(row)
        page["next_offset"] = offset + len(page["failures"])
        if len(json.dumps(page, **JSON_OPTIONS).encode("utf-8")) > budget:
            page["failures"].pop()
            break
    end = offset + len(page["failures"])
    if end < len(rows) and end == offset:
        raise ValueError("fixed check list exceeds the display budget")
    page["next_offset"] = end if end < len(rows) else None
    return page


def display_catalog(page):
    if not page["failures"]:
        return "这一页没有已记录的固定检查失败。"
    labels = {"failed": "失败", "timed_out": "超时", "output_limited": "输出超限", "incomplete": "未结算"}
    lines = ["固定检查失败 · /repro show 消息号 · /repro source 消息号"]
    for row in page["failures"]:
        label = labels[row["outcome"]]
        if "exit_code" in row:
            label += f" · 退出码 {row['exit_code']}"
        if not row["rerun_available"]:
            label += " · 当前配置不可复跑"
        lines.append(f"消息 {row['message']} · {label}")
    if page["next_offset"] is not None:
        lines.append(f"下一页 /repro {page['next_offset']}")
    return "\n".join(lines)


def _file_changes(config, before, after):
    if (before is None or after is None or len(before) != len(config.check_files)
            or len(after) != len(config.check_files)):
        return None
    return [redact(path, config.secrets) for path, left, right in zip(config.check_files, before, after) if left != right]


def card(config, messages, position):
    source = failure(messages, position)
    latest = None
    for index in range(len(messages), position, -1):
        row = observation(messages, index)
        if row is not None and row["argv"] == source["argv"] and row["cwd"] == source["cwd"]:
            latest = row
            break
    original = source["samples"] or {}
    recent = (latest["samples"] or {}) if latest else {}
    result = {"argv": redact(source["argv"], config.secrets), "cwd": redact(source["cwd"], config.secrets),
              "source": _summary(source, runtime=True),
              "latest_same_check": None if latest is None else _summary(latest, runtime=True),
              "rerun_available": (tuple(source["argv"]), source["cwd"]) in config.fixed_checks(),
              "tracked_files_changed_between_runs": _file_changes(config, original.get("before"), recent.get("before")),
              "tracked_files_changed_during_source": _file_changes(config, original.get("before"), original.get("after")),
              "tracked_files_changed_during_latest": _file_changes(config, recent.get("before"), recent.get("after"))}
    budget = min(config.max_output, 16384)
    if latest:
        delta = failure_delta(comparison_report(redact(source["result"], config.secrets)),
                              comparison_report(redact(latest["result"], config.secrets)))
        if delta and encoded_size({**result, "failure_delta": delta}) <= budget:
            result["failure_delta"] = delta
    for label, row in (("source", source), ("latest_same_check", latest)):
        if row is None:
            continue
        data = row["result"]
        text = data.get("output") or data.get("error")
        if not isinstance(text, str) or not text:
            continue
        excerpt = terminal_text(redact(text, config.secrets)[-2048:])
        result[label]["output_excerpt"] = excerpt
        result[label]["excerpt_truncated"] = (len(text) > 2048 or data.get("output_truncated") is True
                                                or data.get("output_limited") is True)
    for label, row in (("source", source), ("latest_same_check", latest)):
        if row and (profile := failure_profile(redact(row["result"], config.secrets))):
            entry = {**result[label], "failure_profile": profile}
            if redact(profile, config.secrets) == profile and encoded_size({**result, label: entry}) <= budget:
                result[label] = entry
    for entry in (result.get("latest_same_check"), result.get("source")):
        if len(json.dumps(result, **JSON_OPTIONS).encode("utf-8")) <= budget:
            return result
        if entry and entry.pop("output_excerpt", None) is not None:
            entry["excerpt_truncated"] = True
    try:
        encoded_size(result, max_bytes=budget)
    except JsonBudgetExceeded:
        raise ValueError(f"fixed check card exceeds the display budget; use /history {position}") from None
    return result


def _code_block(text, language="text"):
    runs = [max(map(len, re.findall(pattern, text)), default=0) for pattern in (r"`+", r"~+")]
    mark, length = ("`", runs[0]) if runs[0] <= runs[1] else ("~", runs[1])
    fence = mark * max(3, length + 1)
    return fence + language + "\n" + text + "\n" + fence


def markdown(report):
    command = {"argv": report["argv"], "cwd": report["cwd"]}
    lines = ["# Fixed check reproduction", "", "The check used merged stdout/stderr.",
             "", "## Command and workspace-relative directory", "",
             _code_block(json.dumps(command, ensure_ascii=False, indent=2), "json")]
    for title, row in (("Original failure", report["source"]), ("Latest later observation", report["latest_same_check"])):
        lines += ["", "## " + title, ""]
        if row is None:
            lines.append("No later observation of this command.")
            continue
        lines.append(f"Result message {row['message']} · {row['phase']} · {row['outcome']}")
        if "exit_code" in row:
            lines.append(f"Exit code {row['exit_code']}")
        if "sprig_runtime" in row:
            runtime = row["sprig_runtime"]
            lines.append(f"Recorded {row['recorded_at_utc']} · Sprig host {runtime['platform']}, Python {runtime['python']}")
        if row.get("output_excerpt"):
            lines += ["", _code_block(row["output_excerpt"])]
        if row.get("excerpt_truncated"):
            lines.append("Output excerpt is incomplete.")
        if "failure_profile" in row:
            lines += ["", "Failure groups in the complete report", "",
                      _code_block(json.dumps(row["failure_profile"], ensure_ascii=False), "json")]
    if "failure_delta" in report:
        lines += ["", "## Reported test failures", "",
                  "Compared with the original failure. Missing IDs alone do not prove that tests passed.",
                  "", _code_block(json.dumps(report["failure_delta"], ensure_ascii=False), "json")]
    lines += ["", "## Tracked file contents", ""]
    for title, field in (("During original check", "tracked_files_changed_during_source"),
                         ("Between checks", "tracked_files_changed_between_runs"),
                         ("During latest check", "tracked_files_changed_during_latest")):
        observed = report[field]
        if observed:
            lines += ["", title + " · changed files", "", _code_block(json.dumps(observed, ensure_ascii=False), "json")]
        else:
            lines += ["", title + (" · unavailable" if observed is None else " · unchanged")]
    return "\n".join(lines) + "\n"


def export(agent, messages, position, path):
    from .session import MAX_HISTORY_MESSAGES
    if len(messages or []) >= MAX_HISTORY_MESSAGES:
        raise ValueError("session history is full; preview with /repro report instead")
    text = markdown(card(agent.config, messages, position))
    result = agent.tools.execute("edit_file", {"path": path, "old": "", "new": text})
    return {**result, "action": "export check reproduction report", "path": result.get("path", path)}
