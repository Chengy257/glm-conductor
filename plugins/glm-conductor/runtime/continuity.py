#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""glm-conductor 延续性判定面：「这个任务此刻有没有武装好的续跑计时器」。

职责：
    回答一个问题——一个自动续跑（resume.mode == "auto"）的任务此刻
    是否带着武装好的续跑计时器。判定（evaluate）是纯函数决策表：任
    务终态 / 等用户 → not_applicable；手动档 → off；armed 且 wake_at
    在未来且探针不报 absent → armed；armed 但载体进程不在 →
    unarmed / carrier_not_running（wake 带上现成的新计时器计划，主会
    话照 wake.command 重新武装）；没武装 → unarmed / not_armed 或
    expired；规划不出计时器 → waived（插件自己给不出计时器，闸门不
    拦，改走提示面）。规则一句话：有活 outstanding 的任务必须有续跑
    计时器，除非插件自己规划不出计时器。供 hooks/stop_gate 的完成闸、
    task.reserve 的延续性闸与 CLI 的 reserve / wake 链路消费。判定产
    物 verdict 恰 VERDICT_KEYS 七键；required 为真当且仅当 state ==
    unarmed（required = 「必须有计时器且规划得出计时器」——有闸可
    拦）。

纪律：
    - 本模块可以 import runtime.resume（纯函数面）于模块顶部；其余
      运行时依赖（config / timer_probe / quota.resolver / durable_io）在
      使用它们的函数体内 import（与 runtime/cli.py 同款纪律，纯函数
      面不拖重依赖）。
    - 任务前计时器记录（pre-task timer record）落盘在
      <repo_root>/.glm-conductor/pre-task-timer.json，经
      runtime.durable_io 的原子原语读写，绝无固定 .tmp 名。
    - 仅 Python 3.7 标准库（os / pathlib / time / datetime），零第三
      方依赖；不读写网络。
"""

import os
import pathlib
import time
from datetime import datetime, timezone

from runtime import resume

# —— 词汇表常量 ——

# 判定状态词汇（verdict 的 state 取值）：off = 手动档不适用；
# not_applicable = 终态 / 等用户（计时器问题不成立）；armed = 计时器
# 武装且有效；unarmed = 需要计时器而没武装好（required=True，闸门拦
# 截）；waived = 需要计时器但插件规划不出（required=False，不拦）。
STATE_OFF = "off"
STATE_NOT_APPLICABLE = "not_applicable"
STATE_ARMED = "armed"
STATE_UNARMED = "unarmed"
STATE_WAIVED = "waived"
CONTINUITY_STATES = (STATE_OFF, STATE_NOT_APPLICABLE, STATE_ARMED,
                     STATE_UNARMED, STATE_WAIVED)

# 判定原因词汇（verdict 的 reason 取值）：not_armed / expired 出现在
# required=True 的拦截行；carrier_not_running 是 armed 但载体进程不在
# 的拦截行；config_error / no_plan 是 waived 行的原因。
REASON_NOT_ARMED = "not_armed"
REASON_EXPIRED = "expired"
REASON_CARRIER_NOT_RUNNING = "carrier_not_running"
REASON_CONFIG_ERROR = "config_error"
REASON_NO_PLAN = "no_plan"

# 唤醒到点时给主会话派活的 next_action 取值：只有这些才消耗自动续跑预算
WORK_ACTIONS = ("await_submit", "verify_submit", "unknown", "await_accept",
                "await_review", "review_verify")

# 任务前计时器记录的文件名（恒在 <repo_root>/.glm-conductor/ 下——与
# 账本同目录，不新增顶层散落文件）与恰三键的记录形状
PRE_TASK_FILE_NAME = "pre-task-timer.json"
PRE_TASK_KEYS = ("armed_at", "carrier_id", "wake_at")

# verdict 恰七键（键冻结；verdict_ok 按此防守）
VERDICT_KEYS = ("carrier_id", "liveness", "reason", "required", "state",
                "wake", "wake_at")

# 进程探针的缺省超时（秒）与保留量（秒）：Stop 钩子预算五秒——探针
# 本身只给 2 秒，_probe_allowed 另留 1 秒保留量（探针连自身超时加保
# 留量都放得进剩余预算才发起）
DEFAULT_PROBE_TIMEOUT_SECONDS = 2.0
PROBE_RESERVE_SECONDS = 1.0

# 进程探针的模块级 deadline（time.monotonic() 即刻值或 None）：Stop
# 钩子入场时 set、finally 时 clear；_probe_allowed 据此在余量放不下
# 探针超时加保留量时跳过探针
_PROBE_DEADLINE = None


def set_probe_deadline(deadline) -> None:
    """登记进程探针的 monotonic deadline（None = 不设限）。"""
    global _PROBE_DEADLINE
    _PROBE_DEADLINE = deadline


def clear_probe_deadline() -> None:
    """清除进程探针的 monotonic deadline。"""
    global _PROBE_DEADLINE
    _PROBE_DEADLINE = None


def _probe_allowed(probe_timeout=DEFAULT_PROBE_TIMEOUT_SECONDS) -> bool:
    """此刻允许发起进程探针 → True。

    未设 deadline → 恒允许；设了 deadline → 仅当 time.monotonic() +
    probe_timeout + PROBE_RESERVE_SECONDS < deadline：探针连自己的
    超时加保留量都放得进剩余预算才发起，绝不越过调用方的预算。
    """
    if _PROBE_DEADLINE is None:
        return True
    return (time.monotonic() + probe_timeout + PROBE_RESERVE_SECONDS
            < _PROBE_DEADLINE)


def cli_path_posix() -> str:
    """runtime/cli.py 的绝对路径，正斜杠形态。

    与 cli.py 自报家门的方式同款（Path(__file__).resolve()），正斜杠
    形态供 Git Bash 类宿主 shell 的后台命令直接使用（Windows 反斜杠
    路径不加引号粘进命令行会丢分隔符）。"""
    return (pathlib.Path(__file__).resolve().parent / "cli.py").as_posix()


def repo_path_posix(repo_root) -> str:
    """repo 根的归一绝对路径的正斜杠形态：同 runtime/cli.py 的
    _carrier_posix(_repo_absolute(repo)) 口径。"""
    resolved = str(pathlib.Path(os.path.abspath(str(repo_root))).resolve())
    return pathlib.Path(resolved).as_posix()


def _plan_moment(now) -> datetime:
    """plan_for / pre_task_plan / evaluate_task 的 now 注入归一。

    None → 当前 UTC 时刻；datetime 原样；字符串经 resume.parse_iso_utc
    解析（失败 → ValueError，英文）。
    """
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        return now
    moment = resume.parse_iso_utc(str(now))
    if moment is None:
        raise ValueError(
            "continuity: now must be None, a datetime or an ISO8601"
            " string, got %r" % (now,))
    return moment


def plan_for(repo_root, task_id, st, cfg, reset_at, *, now=None) -> dict:
    """规划任务的续跑计时器 → resume.arm_instruction 的决策 dict。

    直接把任务状态 dict 与合并配置交给 resume.arm_instruction（路径
    按载体口径转正斜杠：repo_path_posix(repo_root) 与 cli_path_posix()
    ——唤醒消息里的命令要粘进宿主 shell 的后台命令文本）。now=None
    表示 datetime.now(timezone.utc)；datetime 或 ISO 串均可；无法解析
    → ValueError（英文）。
    """
    moment = _plan_moment(now)
    return resume.arm_instruction(
        task_id, st.get("goal"), st.get("status"), st.get("resume"),
        repo_path_posix(repo_root), cli_path_posix(),
        now=moment, reset_at=reset_at,
        grace_minutes=cfg["wake_grace_minutes"], peak=cfg)


def pre_task_plan(repo_root, cfg, reset_at, *, now=None) -> dict:
    """规划任务前计时器 → resume.pre_task_instruction 的决策 dict。

    任务还不存在时的计时器（覆盖「任何分析开始之前」的空窗）：auto
    取 cfg 的 auto_resume、预算取 cfg 的 max_resumes（缺省按 0——配
    置缺键时保守不给计时器）。
    """
    moment = _plan_moment(now)
    return resume.pre_task_instruction(
        cli_path_posix(), repo_path_posix(repo_root),
        now=moment, reset_at=reset_at,
        grace_minutes=cfg["wake_grace_minutes"], peak=cfg,
        auto=bool(cfg.get("auto_resume")),
        max_resumes=cfg.get("max_resumes", 0))


def _is_background(plan) -> bool:
    """plan 是否为后台载体对象（action == "background" 的 dict）。"""
    return isinstance(plan, dict) and plan.get("action") == "background"


def _plan_reason(plan) -> "str | None":
    """plan 的拒绝原因：「the plan's reason」= dict 且 action ==
    "none" 时取 plan.get("reason")；其余一律 REASON_NO_PLAN。"""
    if isinstance(plan, dict) and plan.get("action") == "none":
        return plan.get("reason")
    return REASON_NO_PLAN


def _verdict(required, state, reason, block, liveness_state, wake) -> dict:
    """七键 verdict 的统一构造（block 为任务自己的 resume 块；carrier
    标识与 wake_at 取任务自己的登记值，缺 None）。"""
    return {
        "required": required,
        "state": state,
        "reason": reason,
        "carrier_id": block.get("carrier_id"),
        "wake_at": block.get("wake_at"),
        "liveness": liveness_state,
        "wake": wake,
    }


def not_required(state, reason=None) -> dict:
    """全空 verdict（恰 VERDICT_KEYS 七键，其余键全 None/False）。

    闸门没有可拦的东西时（off / not_applicable / waived / 配置坏）
    的标准产物；state 须属于 CONTINUITY_STATES，否则 ValueError。
    """
    if state not in CONTINUITY_STATES:
        raise ValueError(
            "continuity: unknown state %r; expected one of %s"
            % (state, ", ".join(CONTINUITY_STATES)))
    return {
        "required": False,
        "state": state,
        "reason": reason,
        "carrier_id": None,
        "wake_at": None,
        "liveness": None,
        "wake": None,
    }


def evaluate(st, *, now, plan, liveness=None) -> dict:
    """纯函数判定 → 恰 VERDICT_KEYS 七键的 verdict。

    参数：st 任务状态 dict（最小读 status 与 resume 两键）；now 为
    aware datetime；plan 是 resume.arm_instruction 的决策 dict（或
    None）；liveness 是 timer_probe.running 的结果 dict（或
    None）。判定表（首中即返）：
      1. status 终态或 waiting_user → not_applicable；
      2. resume.mode 非 "auto" → off；
      3. wake_state == "armed" 且 wake_at 可解析且严格在未来且探针不
         报 absent → armed；
      4. armed-且-未来但探针报 absent 且有后台计划 → unarmed /
         carrier_not_running（wake 带上现成计划）；
      5. armed-且-未来但探针报 absent 且无后台计划 → waived（计划的
         拒绝原因，无计划 → no_plan）；
      6. 非 armed-且-未来且有后台计划 → unarmed：wake_state 为
         "armed" → expired，否则 not_armed；
      7. 非 armed-且-未来且无后台计划 → waived（计划的拒绝原因，无
         计划 → no_plan）。
    carrier_id / wake_at 取任务自己的 resume 块（缺 None；waived 两
    行也带任务自己的登记值）；liveness 取 liveness["state"] 或 None。
    第 1 / 2 行经 not_required 产出全空 verdict（这两行连「任务的
    计时器问题」都不成立）。
    """
    from runtime import timer_probe
    status = st.get("status")
    if status in resume.TERMINAL_STATUSES or status == "waiting_user":
        return not_required(STATE_NOT_APPLICABLE)
    block = st.get("resume") if isinstance(st.get("resume"), dict) else {}
    if block.get("mode") != "auto":
        return not_required(STATE_OFF)
    wake_state = block.get("wake_state")
    wake_moment = resume.parse_iso_utc(block.get("wake_at"))
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    armed_and_future = (wake_state == "armed" and wake_moment is not None
                        and wake_moment > now)
    liveness_state = (liveness.get("state")
                      if isinstance(liveness, dict) else None)
    if armed_and_future:
        if liveness_state != timer_probe.ABSENT:
            return _verdict(False, STATE_ARMED, None, block,
                            liveness_state, None)
        if _is_background(plan):
            return _verdict(True, STATE_UNARMED, REASON_CARRIER_NOT_RUNNING,
                            block, liveness_state, plan)
        return _verdict(False, STATE_WAIVED, _plan_reason(plan), block,
                        liveness_state, None)
    if _is_background(plan):
        reason = (REASON_EXPIRED if wake_state == "armed"
                  else REASON_NOT_ARMED)
        return _verdict(True, STATE_UNARMED, reason, block, liveness_state,
                        plan)
    return _verdict(False, STATE_WAIVED, _plan_reason(plan), block,
                    liveness_state, None)


def verdict_ok(verdict) -> bool:
    """verdict 形状防守 → bool（绝不抛异常）。

    合法当且仅当：dict 且键集合恰为 VERDICT_KEYS；required 是 bool；
    state ∈ CONTINUITY_STATES；required 为真当且仅当 state 是 unarmed
    （双向：required=True 必 unarmed、unarmed 必 required=True）；
    reason 为 None 或非空 str；wake 为 None 或 dict。
    """
    if not isinstance(verdict, dict):
        return False
    if set(verdict) != set(VERDICT_KEYS):
        return False
    if not isinstance(verdict["required"], bool):
        return False
    if verdict["state"] not in CONTINUITY_STATES:
        return False
    if verdict["required"] != (verdict["state"] == STATE_UNARMED):
        return False
    reason = verdict["reason"]
    if reason is not None and (not isinstance(reason, str) or reason == ""):
        return False
    if verdict["wake"] is not None and not isinstance(verdict["wake"], dict):
        return False
    return True


def evaluate_task(repo_root, st, *, now=None, reset_at=None, verify=True,
                  probe_timeout=DEFAULT_PROBE_TIMEOUT_SECONDS) -> dict:
    """任务级判定 → verdict（配置装载 / reset_at 解析 / 进程探针齐上）。

    流程：load_config 装载配置——config.ConfigError →
    not_required(STATE_WAIVED, REASON_CONFIG_ERROR)（闸门绝不因评估不
    出而拦截）；now 归一（None → 当前 UTC）；reset_at 为 None 时经
    resolver.cached_reset_at 只读缓存文件（离线口径）；plan_for 规划
    计时器；verify 为真且 cfg["verify_carrier"] 为真、任务的
    resume.wake_state 为 "armed"、resume.carrier_id 是非空字符串且
    _probe_allowed(probe_timeout)（探针连自身超时加保留量都放得进剩
    余预算）时发起 timer_probe.running(carrier_id,
    timeout=probe_timeout) 进程探针（探针任何异常 → liveness=None，
    绝不因探针炸掉判定）；最后 evaluate 判定。
    """
    from runtime import timer_probe, config
    from runtime.quota import resolver
    try:
        cfg = config.load_config(repo_root)
    except config.ConfigError:
        return not_required(STATE_WAIVED, REASON_CONFIG_ERROR)
    moment = _plan_moment(now)
    if reset_at is None:
        reset_at = resolver.cached_reset_at(repo_root, now=moment)
    plan = plan_for(repo_root, st.get("task_id"), st, cfg, reset_at,
                    now=moment)
    liveness = None
    block = st.get("resume") if isinstance(st.get("resume"), dict) else {}
    carrier_id = block.get("carrier_id")
    if (verify and cfg.get("verify_carrier")
            and block.get("wake_state") == "armed"
            and isinstance(carrier_id, str) and carrier_id != ""
            and _probe_allowed(probe_timeout)):
        try:
            liveness = timer_probe.running(carrier_id,
                                           timeout=probe_timeout)
        except Exception:
            liveness = None
    return evaluate(st, now=moment, plan=plan, liveness=liveness)


def pre_task_path(repo_root) -> str:
    """任务前计时器记录的路径：<repo_root>/.glm-conductor/
    pre-task-timer.json（str）。"""
    return os.path.join(str(repo_root), ".glm-conductor",
                        PRE_TASK_FILE_NAME)


def _utc_now_iso() -> str:
    """当前 UTC 时刻的 ISO8601 串（毫秒精度、Z 结尾——任务前计时器
    记录 armed_at 的统一落盘形态）。"""
    moment = datetime.now(timezone.utc)
    return "%s.%03dZ" % (moment.strftime("%Y-%m-%dT%H:%M:%S"),
                         moment.microsecond // 1000)


def record_pre_task(repo_root, carrier_id, wake_at, *, armed_at=None) -> dict:
    """登记任务前计时器：原子写恰三键记录并返回该 payload。

    carrier_id 与 wake_at 须为非空字符串，否则 ValueError（英文）；
    armed_at 缺省取当前 UTC ISO 时刻。落盘经 durable_io.atomic_write_
    json（唯一临时名 + os.replace，绝无固定 .tmp 名）。
    """
    from runtime import durable_io
    if not isinstance(carrier_id, str) or carrier_id == "":
        raise ValueError(
            "record_pre_task: carrier_id must be a non-empty string,"
            " got %r" % (carrier_id,))
    if not isinstance(wake_at, str) or wake_at == "":
        raise ValueError(
            "record_pre_task: wake_at must be a non-empty string,"
            " got %r" % (wake_at,))
    payload = {
        "carrier_id": carrier_id,
        "wake_at": wake_at,
        "armed_at": armed_at if armed_at else _utc_now_iso(),
    }
    durable_io.atomic_write_json(pre_task_path(repo_root), payload)
    return payload


def load_pre_task(repo_root) -> "dict | None":
    """读任务前计时器记录 → 恰三键 dict 或 None。

    经 durable_io.atomic_read_json(path, default=None) 容错读：恰
    PRE_TASK_KEYS 三键且 carrier_id / wake_at 是非空字符串才返回该
    dict；文件缺失 / 损坏 / 键形状不符 / 标识为空 → None（绝不抛）。
    """
    from runtime import durable_io
    payload = durable_io.atomic_read_json(pre_task_path(repo_root),
                                          default=None)
    if not isinstance(payload, dict):
        return None
    if set(payload) != set(PRE_TASK_KEYS):
        return None
    carrier_id = payload.get("carrier_id")
    wake_at = payload.get("wake_at")
    if not isinstance(carrier_id, str) or carrier_id == "":
        return None
    if not isinstance(wake_at, str) or wake_at == "":
        return None
    return payload


def clear_pre_task(repo_root) -> bool:
    """移除任务前计时器记录 → 文件存在且删除成功 True；文件不存在或
    删除遇 OSError → False（绝不抛）。"""
    path = pre_task_path(repo_root)
    if not os.path.exists(path):
        return False
    try:
        os.remove(path)
    except OSError:
        return False
    return True


def take_pre_task(repo_root, *, now, verify=True) -> "dict | None":
    """start 收编任务前计时器 → 存好的恰三键记录 dict 或 None。

    start（auto 档）建任务时读一次任务前计时器记录：无记录 → None；
    记录的 wake_at 解析失败或不严格晚于 now，或——verify 为真时——
    载体进程探针报 absent（timer_probe.running），都视为不可用：
    记录移除并返回 None；可用的记录同样移除（计时器已完成它的职
    责）并原样返回（恰 PRE_TASK_KEYS 三键的 dict）。now 为 aware
    datetime（无 tzinfo 的 naive 值按 UTC 处理）；探针任何异常按
    「不缺在」处理（绝不因探针炸掉 start）。
    """
    record = load_pre_task(repo_root)
    if record is None:
        return None
    if now is not None and getattr(now, "tzinfo", None) is None:
        now = now.replace(tzinfo=timezone.utc)
    moment = resume.parse_iso_utc(record.get("wake_at"))
    if moment is None or moment <= now:
        # 解析失败或已到点（严格晚于 now 才可用）：移除并放弃
        clear_pre_task(repo_root)
        return None
    if verify:
        from runtime import timer_probe
        try:
            liveness = timer_probe.running(record["carrier_id"],
                                           retry_seconds=0.5)
        except Exception:
            liveness = None
        if liveness is not None \
                and liveness.get("state") == timer_probe.ABSENT:
            clear_pre_task(repo_root)
            return None
    clear_pre_task(repo_root)
    return record


def task_owning_carrier(repo_root, carrier_id) -> "str | None":
    """查哪个未完成的任务此刻以这个载体 id 武装着计时器 → task_id | None。

    经 recovery.build_recovery_summary 只读扫描账本（任务条目按
    task_id 排序，只含未完成任务）：首个 resume.carrier_id 等于
    carrier_id 且 resume.wake_state 为 "armed" 的条目的 task_id；
    没有这样的任务、carrier_id 不是非空 str、或扫描出任何异常 →
    None（绝不抛）。用途：start 收编任务前计时器后，那条后台命令
    里的唤醒行仍写 `wake --pre-task --carrier <id>`——到点应答时据
    此找到该任务，按任务的 `--resume --carrier` 路径记账。
    """
    from runtime import recovery
    if not isinstance(carrier_id, str) or carrier_id == "":
        return None
    try:
        summary = recovery.build_recovery_summary(repo_root)
    except Exception:
        return None
    for entry in summary.get("tasks") or []:
        if not isinstance(entry, dict):
            continue
        resume_block = entry.get("resume")
        if not isinstance(resume_block, dict):
            continue
        if (resume_block.get("carrier_id") == carrier_id
                and resume_block.get("wake_state") == "armed"):
            task_id = entry.get("task_id")
            if isinstance(task_id, str) and task_id != "":
                return task_id
    return None
