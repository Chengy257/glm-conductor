#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""glm-conductor v3.0 主会话续跑纯函数面（v3 P1-A）。

职责：
    主会话被额度耗尽暂停后的「续跑规划 / 唤醒提示词 / 再武装决策」
    纯函数面：截断目标文本、解析 ISO 时刻、按 reset 时刻 + 宽限分钟
    规划唤醒、生成唤醒 title / prompt、按状态与续跑档位决策。供
    P1-B 状态机与 P1-C CLI 的 wake 链路调用。本模块是纯函数模块：
    不读写磁盘，不 import 运行时其它模块，仅 Python 3.7 标准库
    （datetime / math），零 I/O。
"""

import math
from datetime import datetime, timedelta, timezone

# —— 词汇表常量 ——

# 终态任务状态（命中即不再续跑）
TERMINAL_STATUSES = ("completed", "cancelled", "failed")
# 决策词汇（decide / arm_instruction 的 action 取值）
ACTION_NOOP = "noop"
ACTION_RESUME_CANDIDATE = "resume_candidate"
ACTION_WAITING_USER = "waiting_user"

# 唤醒 prompt 模板（v3 P1-A 规格逐字模板；占位符经 str.format 填入，
# goal 一律先经 truncate_goal 截断）。四行以 \n 连接。
WAKE_PROMPT_TEMPLATE = (
    '[glm-conductor wake] task {task_id} "{goal}" auto-resume'
    " {count}/{max_resumes}, repo {repo_root}.\n"
    "Step 1: run `python3 {cli_path} wake {task_id}"
    " --repo {repo_root}`.\n"
    "- action=resume_candidate: the previous turn was interrupted by a"
    " quota stop. Re-run that command with --resume, then continue the"
    " task from repository facts (never redo finished blocks). If the"
    ' output contains a "rearm" object whose action is "create",'
    " create that one-shot automation and record it with"
    " `python3 {cli_path} wake {task_id} --armed <automation_id>"
    " --repo {repo_root}`.\n"
    "- action=noop or action=waiting_user: reply with one short line"
    " only; call no other tools; create no automation."
)


def truncate_goal(goal, limit=60):
    """None / 空串 / 纯空白 → "(no goal)"；去首尾空白；超过 limit
    个字符时截到 limit 并追加 "..."。"""
    if goal is None:
        return "(no goal)"
    text = str(goal).strip()
    if text == "":
        return "(no goal)"
    if len(text) > limit:
        text = text[:limit] + "..."
    return text


def parse_iso_utc(value):
    """ISO8601 字符串 → aware datetime（UTC）；失败 → None。

    接受 Z 形式 / 时区偏移 / 无时区（按 UTC 处理）三种形态；None /
    空串 / 非 str / 不可解析 → None。Python 3.7 的 fromisoformat 不
    认 Z 后缀，先改写为 +00:00（口径对齐 runtime.quota.time_utils
    的规范实现，本模块禁止 import 运行时模块，故就地实现）。
    """
    if not isinstance(value, str) or value == "":
        return None
    raw = value.strip()
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _format_iso_ms_z(moment):
    """aware datetime → UTC ISO8601 毫秒精度 Z 形式字符串
    （"2026-09-01T10:10:30.000Z"）。"""
    moment = moment.astimezone(timezone.utc)
    return "%s.%03dZ" % (moment.strftime("%Y-%m-%dT%H:%M:%S"),
                         moment.microsecond // 1000)


def _is_plain_int(value):
    """int 且 bool 不算。"""
    return isinstance(value, int) and not isinstance(value, bool)


def plan_wake(now, reset_at, grace_minutes) -> "dict | None":
    """按 reset 时刻 + 宽限分钟规划一次唤醒 → 决策 dict 或 None。

    参数：now 为 aware datetime；reset_at 为 ISO 字符串或 None；
    grace_minutes 为 int >= 0。wake_at = parse_iso_utc(reset_at) +
    grace_minutes 分钟；reset_at 无法解析或 wake_at <= now → None；
    否则返回 {"delay_minutes": >=1 的整数（ceil(秒数 / 60)），
    "wake_at": wake_at 的 ISO 字符串（UTC、毫秒精度、Z 结尾）}。
    """
    if not isinstance(now, datetime):
        raise ValueError(
            "plan_wake: now must be a datetime, got %r" % (now,))
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if not _is_plain_int(grace_minutes) or grace_minutes < 0:
        raise ValueError(
            "plan_wake: grace_minutes must be an int >= 0, got %r"
            % (grace_minutes,))
    wake_at = parse_iso_utc(reset_at)
    if wake_at is None:
        return None
    wake_at = wake_at + timedelta(minutes=grace_minutes)
    if wake_at <= now:
        return None
    seconds = (wake_at - now).total_seconds()
    delay_minutes = max(int(math.ceil(seconds / 60.0)), 1)
    return {
        "delay_minutes": delay_minutes,
        "wake_at": _format_iso_ms_z(wake_at),
    }


def wake_title(goal, wake_at_iso, count, max_resumes) -> str:
    """唤醒 title：`22:33 resume "<goal>" after quota reset (1/3)`。

    HH:MM 取 wake_at 的本地时间（astimezone 到本地时区后取
    时:分）；goal 经 truncate_goal；wake_at_iso 不可解析 →
    ValueError（英文，模板输入契约由调用方保证）。
    """
    moment = parse_iso_utc(wake_at_iso)
    if moment is None:
        raise ValueError(
            "wake_title: cannot parse wake_at_iso %r" % (wake_at_iso,))
    local = moment.astimezone()
    return '%s resume "%s" after quota reset (%d/%d)' % (
        local.strftime("%H:%M"), truncate_goal(goal), count, max_resumes)


def wake_prompt(task_id, goal, repo_root, count, max_resumes, cli_path):
    """唤醒 prompt：规格逐字模板（goal 经 truncate_goal）。"""
    return WAKE_PROMPT_TEMPLATE.format(
        task_id=task_id,
        goal=truncate_goal(goal),
        count=count,
        max_resumes=max_resumes,
        repo_root=repo_root,
        cli_path=cli_path,
    )


def decide(status, resume_block) -> str:
    """主会话恢复入口的续跑动作决策（P1-B 状态机消费）。

    status ∈ TERMINAL_STATUSES → ACTION_NOOP；resume_block["mode"]
    != "auto" → ACTION_NOOP；count（缺省 0）< max（缺省 0）→
    ACTION_RESUME_CANDIDATE；否则 → ACTION_WAITING_USER。
    resume_block 为 None 或非 dict 时按 mode="manual" 处理。
    """
    mode = "manual"
    count = 0
    max_resumes = 0
    if isinstance(resume_block, dict):
        mode = resume_block.get("mode")
        count = resume_block.get("count", 0)
        max_resumes = resume_block.get("max", 0)
    if status in TERMINAL_STATUSES:
        return ACTION_NOOP
    if mode != "auto":
        return ACTION_NOOP
    if count < max_resumes:
        return ACTION_RESUME_CANDIDATE
    return ACTION_WAITING_USER

def arm_instruction(task_id, goal, status, resume_block, repo_root, cli_path, *,
                    now, reset_at, grace_minutes):
    """按序判定续跑再武装决策（命中即短路的决策链）。

    依次判定，命中即返回 {"action": "none", "reason": <原因>}：
      1. status ∈ TERMINAL_STATUSES → "terminal"；
      2. mode != "auto"（resume_block 为 None / 非 dict 时 mode 按
         "manual"）→ "manual"；
      3. max <= 0 → "budget_zero"；
      4. count >= max → "budget_exhausted"；
      5. plan_wake(now, reset_at, grace_minutes) 为 None →
         "no_reset_at"。
    否则 k = count + 1，返回 {"action": "create", "delay_minutes",
    "wake_at", "title"（wake_title(goal, wake_at, k, max)）,
    "prompt"（wake_prompt(task_id, goal, repo_root, k, max,
    cli_path)）}。
    """
    mode = "manual"
    count = 0
    max_resumes = 0
    if isinstance(resume_block, dict):
        mode = resume_block.get("mode")
        count = resume_block.get("count", 0)
        max_resumes = resume_block.get("max", 0)
    if status in TERMINAL_STATUSES:
        return {"action": "none", "reason": "terminal"}
    if mode != "auto":
        return {"action": "none", "reason": "manual"}
    if max_resumes <= 0:
        return {"action": "none", "reason": "budget_zero"}
    if count >= max_resumes:
        return {"action": "none", "reason": "budget_exhausted"}
    planned = plan_wake(now, reset_at, grace_minutes)
    if planned is None:
        return {"action": "none", "reason": "no_reset_at"}
    wake_at = planned["wake_at"]
    k = count + 1
    return {
        "action": "create",
        "delay_minutes": planned["delay_minutes"],
        "wake_at": wake_at,
        "title": wake_title(goal, wake_at, k, max_resumes),
        "prompt": wake_prompt(task_id, goal, repo_root, k, max_resumes,
                              cli_path),
    }
