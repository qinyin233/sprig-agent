"""Session-local goal receipts. No scheduler, permissions or persisted live state."""
from dataclasses import dataclass, replace
import json
import unicodedata

from .message_origin import ORIGIN, application_message

GOAL_KEY = "sprig_goal"
START = {"start", "edit", "resume"}
REVIEW = {"answer", "checks_passed"}
PAUSE = {"step_limit", "check_rejected", "check_incomplete", "check_scope", "background", "declined",
         "question", "superseded", "stalled", "open_plan", "incomplete", "cancelled"}
_RECORD = "[Local goal record]"
_RESUME = "Continue my goal, subject to my later guidance and corrections:\n"
FRAME = ("Bounded goal run. Follow the latest user guidance. Work through any open plan, verify when possible, "
         "and describe remaining blockers. A plan or answer is not acceptance. Never infer approval.")


@dataclass(frozen=True)
class Goal:
    text: str
    revision: int
    runs: int
    steps: int
    interrupted: int
    run: int
    limit: int
    status: str = "paused"
    reason: str = "interrupted"
    last_steps: int | None = None
    checks: int = 0


@dataclass
class GoalRun:
    """Only the current invocation can add a terminal observation for its run."""
    source: int
    action: str
    limit: int
    reviewed: bool = False
    guided: bool = False
    open_plan: bool = False
    repeats: int = 0

    def marker(self):
        return {"action": self.action, "limit": self.limit}

    def stop(self, reason, steps, checks=0):
        return _record("stop", self.source, reason=reason, steps=steps, checks=checks)


def _record(action, run, **data):
    return {**application_message(_RECORD), GOAL_KEY: {"action": action, "run": run, **data}}


def local_record(row):
    return GOAL_KEY in row and ORIGIN in row


def _objective(text):
    if (not isinstance(text, str) or not text.strip() or len(text) > 4096
            or any(unicodedata.category(char).startswith("C") and char not in "\n\t" for char in text)
            or len(text.encode()) > 4096):
        raise ValueError("enter a plain-text goal of 1–4096 UTF-8 bytes without control codes")
    return text


def _new_text(state, action, text):
    if action == "start":
        if state and state.status != "done":
            raise ValueError("a goal already exists. Use /goal resume, /goal edit TEXT or /goal clear")
    elif not state or state.status == "done":
        raise ValueError("no open goal. Use /goal TEXT to start one")
    elif action == "resume":
        if text is not None:
            raise ValueError("/goal resume takes no other input")
        return _RESUME + state.text
    elif action != "edit":
        raise ValueError("invalid goal action")
    return _objective(text)


def begin(messages, action, text, limit):
    history = messages or []
    task = _new_text(goal_state(history), action, text)
    return task, GoalRun(max(1, len(history)) + 1, action, limit)


def control(messages, action):
    state = goal_state(messages)
    if not state:
        raise ValueError("no goal. Use /goal TEXT to start one")
    if action == "done" and state.status != "review":
        raise ValueError("only a goal awaiting human review can be confirmed. Use /goal resume or /goal clear")
    if action not in ("done", "clear"):
        raise ValueError("invalid local goal action")
    return _record(action, state.run)


def _passed(messages, index, run, checks):
    if not 1 <= checks or index - checks * 2 < run:
        return False
    for i in range(index - checks * 2, index, 2):
        intent, observed = messages[i:i+2]
        if intent.get("sprig_check") != "acceptance" or observed.get("role") != "tool":
            return False
        try:
            data = json.loads(observed["content"])
        except (ValueError, TypeError, KeyError, RecursionError):
            return False
        if (not isinstance(data, dict) or data.get("approved") is not True or type(data.get("returncode")) is not int
                or data["returncode"] or "error" in data or any(data.get(key) for key in (
                    "skipped", "cancelled", "outcome", "interrupted", "timed_out", "output_limited"))):
            return False
    return True


def _finish(messages, index, state, marker):
    reason, steps, checks = marker.get("reason"), marker.get("steps"), marker.get("checks")
    if (set(marker) != {"action", "run", "reason", "steps", "checks"} or state.last_steps is not None
            or not isinstance(reason, str) or reason not in REVIEW | PAUSE
            or type(steps) is not int or not 0 <= steps <= state.limit or type(checks) is not int
            or (reason in REVIEW and not steps)
            or (reason == "checks_passed" and not _passed(messages, index, state.run, checks))
            or (reason != "checks_passed" and checks != 0)):
        raise ValueError("invalid goal outcome")
    if reason == "answer":
        last = messages[index-1]
        if last.get("role") != "assistant" or last.get("tool_calls") or not last.get("content"):
            raise ValueError("missing goal answer")
    return replace(state, status="review" if reason in REVIEW else "paused", reason=reason,
                   last_steps=steps, steps=state.steps + steps, interrupted=state.interrupted - 1, checks=checks)


def goal_state(messages):
    """Replay bounded local markers once. An unclosed run is paused, even after restart."""
    state = None
    for index, row in enumerate(messages or ()):
        if GOAL_KEY not in row:
            continue
        marker = row[GOAL_KEY]
        if not isinstance(marker, dict) or row.get("role") != "user" or index == 0:
            raise ValueError("invalid goal record")
        action = marker.get("action")
        if not isinstance(action, str):
            raise ValueError("invalid goal action")
        if action in START:
            limit = marker.get("limit")
            if (set(row) != {"role", "content", GOAL_KEY} or set(marker) != {"action", "limit"}
                    or type(limit) is not int or not 1 <= limit <= 100):
                raise ValueError("invalid goal request")
            text = _new_text(state, action, None if action == "resume" else row["content"])
            if text != row["content"]:
                raise ValueError("goal request differs from its saved objective")
            if action == "start":
                state = Goal(text, 1, 1, 0, 1, index + 1, limit)
            else:
                state = Goal(state.text if action == "resume" else text, state.revision + int(action == "edit"),
                             state.runs + 1, state.steps, state.interrupted + 1, index + 1, limit)
            continue
        if (state is None or type(marker.get("run")) is not int or marker["run"] != state.run
                or row != {**application_message(_RECORD), GOAL_KEY: marker}):
            raise ValueError("goal record does not match a run")
        if action == "stop":
            state = _finish(messages, index, state, marker)
        elif set(marker) != {"action", "run"}:
            raise ValueError("invalid goal control")
        elif action == "done" and state.status == "review":
            state = replace(state, status="done")
        elif action == "clear":
            state = None
        else:
            raise ValueError("invalid goal transition")
    return state


def command(argument):
    parts = argument.strip().split(None, 1)
    if not parts:
        return "show", None
    name = parts[0]
    if name in ("start", "edit"):
        if len(parts) < 2:
            raise ValueError(f"use /goal {name} TEXT")
        return name, _objective(parts[1])
    if name in ("show", "resume", "pause", "done", "clear"):
        if len(parts) > 1:
            raise ValueError(f"/goal {name} takes no other input")
        return name, None
    return "start", _objective(argument.strip())


def work_prefix(text):
    """Only an explicitly typed objective prefix can opt a large paste into a command."""
    import re
    match = re.match(r"^\s*/goal[ \t]+(?:start|edit)[ \t]+", text)
    return text[:match.end()] if match else None


_LABELS = {
    "interrupted": "上轮中断，用量未知", "cancelled": "用户暂停", "answer": "模型已回答，未固定验收",
    "checks_passed": "本轮固定检查通过", "step_limit": "轮次耗尽", "check_rejected": "检查未获批准",
    "check_incomplete": "检查未完成", "check_scope": "检查文件已变化", "background": "后台任务未结束",
    "declined": "操作未获批准", "question": "待用户答复", "superseded": "收到新要求",
    "stalled": "重复读取相同内容", "open_plan": "计划仍有未完成项", "incomplete": "本轮未完成",
}


def describe(messages, budget, *, zh=False, running=None):
    state = goal_state(messages)
    if state is None:
        text = ("没有目标。用 /goal 目标内容 开始。" if zh else "No goal. Start with /goal TEXT.")
    else:
        active = running is not None and state.last_steps is None
        status = "running" if active else state.status
        if zh:
            label = {"review": "待你确认", "paused": "已暂停", "done": "用户已确认", "running": "执行中"}[status]
            result = f"本轮 {running}/{state.limit}" if active else _LABELS[state.reason]
            history = f"版本 {state.revision}，已启动 {state.runs} 次，已记录 {state.steps} 轮"
            unknown = state.interrupted - int(active)
            if unknown:
                history += f"，另有 {unknown} 次中断未计轮次"
            heading = f"目标 · {label} · {result}\n{history}"
        else:
            result = f"step {running}/{state.limit}" if active else state.reason
            heading = (f"Goal · {status} · {result}\nRevision {state.revision}, {state.runs} runs, "
                       f"{state.steps} recorded steps, {state.interrupted - int(active)} interrupted")
        if not active and state.checks:
            heading += f" · {state.checks} " + ("项历史检查" if zh else "historical checks")
        options = {
            "running": "/goal pause",
            "paused": "/goal resume · /goal edit TEXT · /goal clear",
            "review": "/goal done · /goal resume · /goal edit TEXT · /goal clear",
            "done": "/goal TEXT · /goal clear",
        }[status]
        text = f"{heading}\n{options}\n{state.text}"
    data = text.encode()
    return text if len(data) <= budget else data[:max(0, budget-3)].decode("utf-8", "ignore") + "…"
