"""Ephemeral application observations, never model context or authorization."""

from dataclasses import asdict, dataclass
from typing import Literal

from .work_progress import INSPECTION_REMINDER_ROUNDS, WorkSummary


Phase = Literal["starting", "preparing", "model", "steering", "tool", "approval", "question", "check", "summary", "finished"]
Outcome = Literal["running", "waiting", "approved", "rejected", "delivered", "completed", "passed",
                  "failed", "incomplete", "cancelled", "skipped", "uncertain", "unverified"]


@dataclass(frozen=True, slots=True)
class RuntimeEvent:
    run_id: str
    sequence: int
    phase: Phase
    outcome: Outcome
    step: int
    max_steps: int
    action: int = 0
    tool: str | None = None
    check: Literal["baseline", "edit-check", "acceptance", "requirement", "reproduction"] | None = None
    check_index: int = 0
    check_total: int = 0
    reason: str | None = None
    work: WorkSummary = WorkSummary()
    fast_request: bool = False

    def snapshot(self):
        data = asdict(self)
        data["work"]["edit_outcomes"] = dict(self.work.edit_outcomes)
        data["work"]["unoffered_tools"] = dict(self.work.unoffered_tools)
        data["work"]["patch_retries"] = dict(self.work.patch_retries)
        return data


def tool_outcome(result):
    if result.get("answered") is False:
        return "incomplete"
    if result.get("skipped"):
        return "skipped"
    if result.get("cancelled") or result.get("interrupted"):
        return "cancelled"
    if result.get("outcome") or result.get("partial"):
        return "uncertain"
    if result.get("approved") is False:
        return "rejected"
    if ("error" in result or result.get("timed_out") or result.get("output_limited")
            or ("returncode" in result and (type(result["returncode"]) is not int or result["returncode"] != 0))):
        return "failed"
    return "completed"


_EDIT_LABELS = {
    "invalid_arguments": "参数解析失败", "skipped": "跳过", "declined": "拒绝批准",
    "preflight_failed": "批量预检失败", "failed": "失败", "unchanged": "没有变更",
    "combined": "合并到后续提案", "changed": "已改动", "partial": "部分完成",
    "uncertain": "结果不确定", "unsettled": "尚无结果",
}


def work_label(snapshot, *, chinese=False):
    work = snapshot.get("work") if snapshot else None
    if not work or not work["model_responses"]:
        return ""
    offered = f"{work['text_edit_offered_rounds']}/{work['model_responses']}"
    missing = ", ".join(f"{name} ×{count}" for name, count in work.get("unoffered_tools", {}).items())
    detail = f" ({missing})" if missing else ""
    if chinese:
        parts = [f"源码调查 {work['inspection_rounds']} 轮", f"提供文本编辑工具 {offered} 轮"]
        if work.get("inspection_focus_step"):
            parts.append(f"第 {work['inspection_focus_step']} 轮集中处理")
        if work.get("repeated_inspection_rounds"):
            parts.append(f"重复调查 {work['repeated_inspection_rounds']} 轮")
        if work['unoffered_calls']:
            parts.append(f"请求未提供的工具 {work['unoffered_calls']} 次{detail}")
        if work['command_proposals']:
            parts.append(f"模型命令提案 {work['command_proposals']} 次，批准 {work['approved_commands']} 次，"
                         f"收到退出码 {work['command_exit_codes']} 次")
        parts.append(f"编辑提案 {work['edit_proposals']} 次，首次第 {work['first_edit_step']} 轮"
                     if work['edit_proposals'] else "未提出编辑")
        if work['first_change_step'] is not None:
            parts.append(f"首次确认改动第 {work['first_change_step']} 轮")
    else:
        parts = [f"inspection rounds {work['inspection_rounds']}", f"text edits offered {offered}"]
        if work.get("inspection_focus_step"):
            parts.append(f"focused at step {work['inspection_focus_step']}")
        if work.get("repeated_inspection_rounds"):
            parts.append(f"repeated inspections {work['repeated_inspection_rounds']}")
        if work['unoffered_calls']:
            parts.append(f"unoffered tool calls {work['unoffered_calls']}{detail}")
        if work['command_proposals']:
            parts.append(f"model commands {work['command_proposals']} proposed, {work['approved_commands']} approved, "
                         f"{work['command_exit_codes']} exit codes")
        parts.append(f"edit proposals {work['edit_proposals']}, first at step {work['first_edit_step']}"
                     if work['edit_proposals'] else "no edit proposal")
        if work['first_change_step'] is not None:
            parts.append(f"first confirmed change at step {work['first_change_step']}")
    if count := work.get("repair_source_windows"):
        parts.append(f"修改后源码 {count} 段" if chinese else f"post-edit excerpts {count}")
    if count := work.get("failure_hints"):
        parts.append(f"重复错误提示 {count} 次" if chinese else f"failure hints {count}")
    if retries := work.get("patch_retries"):
        counts = "/".join(str(retries.get(key, 0)) for key in ("offered", "requested", "expanded"))
        parts.append(f"补丁重提 提供/请求/展开 {counts}" if chinese else f"patch retry offered/requested/expanded {counts}")
    if work['edit_outcomes']:
        parts.append(", ".join(f"{_EDIT_LABELS[key] if chinese else key} {count}"
                               for key, count in work['edit_outcomes'].items()))
    return " | ".join(parts)


def runtime_label(event, *, chinese=False):
    """Render only application-owned enums/numbers and allowlisted tool names."""
    if chinese:
        phases = {"starting": "准备任务", "preparing": "准备模型上下文", "model": "等待模型响应",
                  "steering": "新要求已加入对话", "tool": "工具", "approval": "操作批准",
                  "question": "澄清问题", "check": "检查", "summary": "会话摘要", "finished": "本轮结束"}
        outcomes = {"running": "进行中", "waiting": "等待确认", "approved": "已批准，仍需执行",
                    "rejected": "已拒绝", "delivered": "已递送", "completed": "已结束",
                    "passed": "检查通过", "failed": "失败", "incomplete": "未完成 / 未验收",
                    "cancelled": "已取消", "skipped": "未执行", "uncertain": "结果不确定",
                    "unverified": "模型本轮结束，未配置验收命令"}
        checks = {"baseline": "任务前基线", "edit-check": "编辑后检查", "acceptance": "最终验收",
                  "requirement": "单项需求检查", "reproduction": "失败复跑"}
        reason = "；会话保存失败，内存状态不代表已保存" if event.reason == "checkpoint" else ""
        budget = f"模型步骤 {event.step}/{event.max_steps}，剩余 {event.max_steps - event.step}"
    else:
        phases, outcomes, checks = {}, {}, {}
        reason = "; conversation checkpoint failed" if event.reason == "checkpoint" else ""
        budget = f"model steps {event.step}/{event.max_steps}; remaining {event.max_steps - event.step}"
    label = phases.get(event.phase, event.phase) + ": " + outcomes.get(event.outcome, event.outcome)
    if chinese and event.phase == "question" and event.outcome == "waiting":
        label = "澄清问题：等待回答"
    if event.phase == "model" and event.reason == "repair_with_feedback":
        label = ("可提交修改，留一轮修正" if chinese else "one follow-up for check feedback") + " | " + label
    if event.phase == "model" and event.reason == "check_repair":
        label = ("检查失败，最后一轮可提出修改或说明缺少的证据" if chinese else
                 "failed check, final response for edits or findings") + " | " + label
    if event.phase == "model" and event.reason == "probe_repair":
        label = ("诊断结束，最后一轮可修正或说明缺少的证据" if chinese else
                 "after a diagnostic, final response for edits or findings") + " | " + label
    if event.phase == "model" and event.reason == "inspection_cycle":
        label = ("调查结果重复，本轮可定向读取或提出修改" if chinese else
                 "repeated results, targeted reads or edits this step") + " | " + label
    if event.phase == "model" and event.reason == "inspection_focus":
        label = ("本轮集中处理，可定向读取、提议编辑或说明发现" if chinese else
                 "focused step for targeted reads, edits or findings") + " | " + label
    if event.phase == "model" and event.fast_request:
        label = ("快速模式" if chinese else "fast mode") + " | " + label
    if event.tool:
        label += f" | #{event.action} {event.tool}"
    if event.check:
        label += f" | {checks.get(event.check, event.check)} {event.check_index}/{event.check_total}"
    label += " | " + budget + reason
    if event.phase == "finished" and event.work.model_responses:
        label += " | " + work_label(event.snapshot(), chinese=chinese)
    elif (event.phase == "model" and event.work.inspection_rounds >= INSPECTION_REMINDER_ROUNDS
          and not event.work.edit_proposals and event.work.text_edit_offered_rounds):
        label += " | " + ("尚未提出编辑" if chinese else "no edit proposal yet")
    return label
