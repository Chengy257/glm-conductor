#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""glm-conductor 主会话续跑纯函数面。

职责：
    主会话被额度耗尽暂停后的「续跑规划 / 后台睡眠唤醒命令 / 再武装
    决策」纯函数面：解析 ISO 时刻、按 reset 时刻 + 宽限分钟规划唤醒
    （自动续跑默认跳过 provider 高峰时段；六小时上限按
    到重置的距离判定，高峰推迟之后另设三十小时绝对上限）、生成后台
    睡眠命令与唤醒消息、按状态与续跑档位决策。供状态机与 CLI 的 wake 链路调用。本模块是纯函数模块：不读写磁盘，
    不 import 运行时其它模块，仅 Python 3.7 标准库（datetime / math / re），零 I/O。
    唤醒载体为宿主 Bash 的后台模式（sleep N; echo '<message>'）
    ——宿主一个会话至多允许一条定时任务链，链式再武装不可行。
    唤醒行里的 cli_path / repo_root 路径若含安全字符集之外的字符
    （空格、引号、$ …）则在唤醒行里包成单引号字面量——安全集内的
    路径逐字输出，含空格的检出 / 缓存路径照样能被宿主 shell 读成一个词。
"""

import math
import re
import uuid
from datetime import datetime, timedelta, timezone

# —— 词汇表常量 ——

# 终态任务状态（命中即不再续跑）
TERMINAL_STATUSES = ("completed", "cancelled", "failed")
# 决策词汇（decide 的 action 取值）
ACTION_NOOP = "noop"
ACTION_RESUME_CANDIDATE = "resume_candidate"
ACTION_WAITING_USER = "waiting_user"
ACTION_BUDGET_EXHAUSTED = "budget_exhausted"

# 续跑再武装的拒绝原因码（单一出处）：arm_instruction 的 none 原因
# 与 plan_wake 的 peak_unresolved 标记共用这套词汇
ARM_REASONS = (
    "terminal",
    "waiting_user",
    "manual",
    "budget_zero",
    "budget_exhausted",
    "no_reset_at",
    "reset_too_far",
    "peak_window_unresolved",
)
(REASON_TERMINAL, REASON_WAITING_USER, REASON_MANUAL, REASON_BUDGET_ZERO,
 REASON_BUDGET_EXHAUSTED, REASON_NO_RESET_AT, REASON_RESET_TOO_FAR,
 REASON_PEAK_WINDOW_UNRESOLVED) = ARM_REASONS

# plan_wake 判定「无法推出高峰」时的标记键：恰一键
# {PEAK_UNRESOLVED_KEY: True}；arm_instruction 据此转译为
# REASON_PEAK_WINDOW_UNRESOLVED
PEAK_UNRESOLVED_KEY = "peak_unresolved"

# 到额度重置的距离上限（高峰推迟不计入）：超过它（例如只剩 weekly
# 窗口的 reset）不武装；推迟后的睡眠另有 MAX_WAKE_DELAY_WITH_PEAK_
# SECONDS 这个绝对上限
MAX_WAKE_DELAY_SECONDS = 21600  # 6 小时

# 高峰推迟可以把单次后台睡眠拉长到六小时以上（六小时上限按「到重置
# 的距离」判定，推迟不计入）；推迟之后的睡眠另设绝对上限三十小时，
# 只在病态的窗口配置下触发。
MAX_WAKE_DELAY_WITH_PEAK_SECONDS = MAX_WAKE_DELAY_SECONDS + 86400  # 30 小时

# 唤醒消息模板（规格逐字模板）：宿主后台睡眠结束时宿主把该行输出带
# 回主会话，主会话据此执行 wake 链路。carrier_id 由规划方（本模块）
# 生成——旧计时器 / 重复通知拿不到与盘上一致的载体标识，冒充不了自
# 动续跑；主会话照消息执行 wake <task> --resume --carrier <id>，
# CLI 块据一致性计数
WAKE_MESSAGE_TEMPLATE = (
    "[glm-conductor wake] task {task_id}: run python3 {cli_path}"
    " wake {task_id} --resume --carrier {carrier_id} --repo {repo_root}"
)

# 任务前计时器的唤醒消息模板（规格逐字模板）：任何分析开始之前主会话
# 就先武装一条计时器（wake --pre-task），它在任务不存在时到点唤醒——
# 唤醒行自带 carrier_id，主会话照消息执行 wake --pre-task --carrier <id>
PRE_TASK_WAKE_MESSAGE_TEMPLATE = (
    "[glm-conductor wake] pre-task timer: run python3 {cli_path}"
    " wake --pre-task --carrier {carrier_id} --repo {repo_root}"
)


def parse_iso_utc(value):
    """ISO8601 字符串 → aware datetime（UTC）；失败 → None。

    接受 Z 形式 / 时区偏移 / 无时区（按 UTC 处理）三种形态；None /
    空串 / 非 str / 不可解析 → None。Python 3.7 的 fromisoformat 不
    认 Z 后缀，先改写为 +00:00（口径与 runtime.quota.time_utils 一致，
    本模块禁止 import 运行时模块，故就地实现）。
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


# —— 高峰期跳过 ——

# provider 以 UTC+8 定义高峰时段（智谱官方口径：周一至周五
# 14:00–18:00），该时区无夏令时——星期与当日时刻的判定、窗口结束
# 时刻恒按 PEAK_UTC 取
PEAK_UTC = timezone(timedelta(hours=8))


def in_peak(moment, peak_days, peak_windows) -> bool:
    """moment（aware datetime）是否落在高峰窗口内。

    按 PEAK_UTC 取 ISO 星期（1 = 星期一 … 7 = 星期日，须在 peak_days
    内）与当日 "HH:MM" 时刻判定；窗口左闭右开（14:00 算窗口内、
    18:00 不算）。peak_days / peak_windows 的形状校验归
    config.validate_config，本函数按合法形状直接消费。
    """
    local = moment.astimezone(PEAK_UTC)
    if local.isoweekday() not in peak_days:
        return False
    local_text = local.strftime("%H:%M")
    for window in peak_windows:
        if window[0] <= local_text < window[1]:
            return True
    return False


def peak_end(moment, peak_days, peak_windows):
    """moment 在某个高峰窗口内 → 该窗口的结束时刻（aware datetime，
    PEAK_UTC）；否则返回 None。"""
    local = moment.astimezone(PEAK_UTC)
    if local.isoweekday() not in peak_days:
        return None
    local_text = local.strftime("%H:%M")
    for window in peak_windows:
        if window[0] <= local_text < window[1]:
            return local.replace(
                hour=int(window[1][:2]), minute=int(window[1][3:]),
                second=0, microsecond=0)
    return None


def shift_out_of_peak(moment, peak_days, peak_windows,
                      grace_minutes) -> "tuple":
    """把 moment 推出高峰窗口 → (新 moment, skipped, unresolved)。

    循环至多 len(peak_windows) + 1 次：end = peak_end(...)，为 None
    即停；否则 moment = end + grace_minutes 分钟、skipped = True
    （相邻窗口被连续跳过——窗口切换经同一循环吸收；上限取窗口数
    + 1，恰够把落在最坏相邻窗口链上的唤醒一路推出所有窗口）。循环
    走完后若 peak_end(...) 仍非 None（窗口之间只隔一个宽限分钟数、
    或 peak_days 覆盖全周时会发生）→ 无法推出高峰：unresolved 为
    True，moment 是仍落在窗口内的时刻，调用方不得当作可武装时刻
    使用。moment 恒为 aware datetime。
    """
    skipped = False
    unresolved = False
    for _ in range(len(peak_windows) + 1):
        end = peak_end(moment, peak_days, peak_windows)
        if end is None:
            return moment, skipped, unresolved
        moment = end + timedelta(minutes=grace_minutes)
        skipped = True
    if peak_end(moment, peak_days, peak_windows) is not None:
        unresolved = True
    return moment, skipped, unresolved


def plan_wake(now, reset_at, grace_minutes, peak=None) -> "dict | None":
    """按 reset 时刻 + 宽限分钟规划一次唤醒 → 决策 dict 或 None。

    参数：now 为 aware datetime；reset_at 为 ISO 字符串或 None；
    grace_minutes 为 int >= 0；peak 为含 skip_peak_hours / peak_days /
    peak_windows 三键的 dict 或 None。wake_at = parse_iso_utc(reset_at)
    + grace_minutes 分钟；reset_at 无法解析或 wake_at <= now → None；
    否则返回 {"delay_seconds": >= 1 的整数（整秒上取整），
    "wake_at": wake_at 的 ISO 字符串（UTC、毫秒精度、Z 结尾）}。
    peak 为 None 或 peak.get("skip_peak_hours") 不为真 → 行为与不跳
    峰逐字段相同（返回 dict 恰两键）；启用时在 wake_at 算出后调用
    shift_out_of_peak，落在高峰窗口内的唤醒被推迟到窗口结束 + 宽限
    分钟，返回 dict 增加 "skipped_peak"（bool）与
    "reset_delay_seconds"（推迟前的唤醒时刻到 now 的秒数，整秒上
    取整、至少 1——六小时上限按这个「到重置的距离」判定，推迟
    不计入）。推迟循环耗尽后时刻仍落在某个高峰窗口内（窗口之间
    只隔一个宽限分钟数、或 peak_days 覆盖全周的病态配置）→ 无法
    推出高峰：返回恰一键 {"peak_unresolved": True}（仍不返回
    None——None 已经表示「没有可规划的唤醒」）。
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
    peak_on = peak is not None and peak.get("skip_peak_hours")
    skipped_peak = False
    if peak_on:
        pre_shift_wake_at = wake_at
        wake_at, skipped_peak, peak_unresolved = shift_out_of_peak(
            wake_at, peak.get("peak_days"), peak.get("peak_windows"),
            grace_minutes)
        if peak_unresolved:
            return {PEAK_UNRESOLVED_KEY: True}
    seconds = (wake_at - now).total_seconds()
    delay_seconds = max(int(math.ceil(seconds)), 1)
    result = {
        "delay_seconds": delay_seconds,
        "wake_at": _format_iso_ms_z(wake_at),
    }
    if peak_on:
        reset_delay_seconds = max(
            int(math.ceil((pre_shift_wake_at - now).total_seconds())), 1)
        result["skipped_peak"] = skipped_peak
        result["reset_delay_seconds"] = reset_delay_seconds
    return result


def shell_single_quote(text) -> str:
    """把 text 包成 bash 单引号字面量：内部的 ' 替换为 '"'"'，前后加
    单引号。"""
    text = str(text)
    return "'" + text.replace("'", "'\"'\"'") + "'"


# 一个路径不经引号就能被 POSIX shell 读成一个词时，所允许的全部字符。
# 其余路径（空格、引号、$、括号、非 ASCII …）在唤醒消息里包成单引号字面量
_UNQUOTED_WORD_RE = re.compile(r"\A[A-Za-z0-9_./:@%+=,-]+\Z")


def shell_word(text) -> str:
    """text 原样可被 shell 读成一个词 → 原样返回（字节不变）；否则 →
    shell_single_quote(text)。"""
    text = str(text)
    if _UNQUOTED_WORD_RE.match(text):
        return text
    return shell_single_quote(text)


def wake_message(task_id, repo_root, cli_path, carrier_id) -> str:
    """唤醒消息：WAKE_MESSAGE_TEMPLATE.format(...)，cli_path /
    repo_root 先经 shell_word——安全集内的路径逐字填入（消息与既有
    输出字节一致），其余（含空格、引号 …）包成单引号字面量，宿主
    shell 照样把它读成一个词；task_id 与 carrier_id 原样填入。
    message 是 command 中 echo 的参数，也是宿主把后台睡眠输出
    带回主会话的那一行；carrier_id 由调用方（arm_instruction）mint
    并同时落盘 resume 块，两次规划必不相同。"""
    return WAKE_MESSAGE_TEMPLATE.format(
        task_id=task_id,
        repo_root=shell_word(repo_root),
        cli_path=shell_word(cli_path),
        carrier_id=carrier_id,
    )


def decide(status, resume_block) -> str:
    """主会话恢复入口的续跑动作决策。

    判定顺序（首中即返）：
      1. status ∈ TERMINAL_STATUSES → ACTION_NOOP；
      2. status == "waiting_user" → ACTION_WAITING_USER（等用户期间
         计时器到点不是续跑候选）；
      3. resume_block["mode"] != "auto"（resume_block 为 None 或非
         dict 时按 mode="manual"）→ ACTION_NOOP；
      4. count 或 max 不是普通 int（bool 不算；手改或损坏的账本字段
         不抛 TypeError）→ ACTION_NOOP；
      5. count（缺省 0）< max（缺省 0）→ ACTION_RESUME_CANDIDATE；
      6. 否则（auto 且预算用完的活动任务）→ ACTION_BUDGET_EXHAUSTED
         （进行中但预算用完 ≠ 已停下等用户——wake 链路据此把任务停
         泊进 waiting_user 并给出停计时器的 stop 指令）。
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
    if status == "waiting_user":
        return ACTION_WAITING_USER
    if mode != "auto":
        return ACTION_NOOP
    if not _is_plain_int(count) or not _is_plain_int(max_resumes):
        return ACTION_NOOP
    if count < max_resumes:
        return ACTION_RESUME_CANDIDATE
    return ACTION_BUDGET_EXHAUSTED


def plan_timer(now, reset_at, grace_minutes, peak=None) -> "tuple":
    """arm_instruction 第 8-11 步的规划核心 → (planned, reason)。

    可武装 → (plan_wake 的决策 dict, None)；否则 (None, 原因码)，
    原因码 ∈ {no_reset_at, peak_window_unresolved, reset_too_far}。
    判定序与 arm_instruction 的第 8-11 步完全一致：
      8. plan_wake(now, reset_at, grace_minutes, peak=peak) 为 None →
         no_reset_at；
      9. planned 带 peak_unresolved 标记 → peak_window_unresolved；
      10. reset_delay = planned.get("reset_delay_seconds",
         planned["delay_seconds"])；reset_delay > MAX_WAKE_DELAY_
         SECONDS → reset_too_far（六小时上限按「到重置的距离」判定，
         高峰推迟不计入）；
      11. planned["delay_seconds"] > MAX_WAKE_DELAY_WITH_PEAK_SECONDS →
         同样 reset_too_far（推迟后的睡眠另设三十小时绝对上限）。
    """
    if not isinstance(now, datetime):
        raise ValueError(
            "plan_timer: now must be a datetime, got %r" % (now,))
    if not _is_plain_int(grace_minutes) or grace_minutes < 0:
        raise ValueError(
            "plan_timer: grace_minutes must be an int >= 0, got %r"
            % (grace_minutes,))
    planned = plan_wake(now, reset_at, grace_minutes, peak=peak)
    if planned is None:
        return None, REASON_NO_RESET_AT
    if planned.get(PEAK_UNRESOLVED_KEY):
        return None, REASON_PEAK_WINDOW_UNRESOLVED
    reset_delay = planned.get("reset_delay_seconds", planned["delay_seconds"])
    if reset_delay > MAX_WAKE_DELAY_SECONDS:
        return None, REASON_RESET_TOO_FAR
    if planned["delay_seconds"] > MAX_WAKE_DELAY_WITH_PEAK_SECONDS:
        return None, REASON_RESET_TOO_FAR
    return planned, None


def _background_carrier(message, planned) -> "dict":
    """构造后台睡眠载体对象（arm_instruction 与 pre_task_instruction
    共用的同一构造面）。

    planned 是 plan_timer 给出的可武装决策 dict；message 是「载体 id →
    唤醒消息」的回调——载体 id 由本助手 mint（uuid.uuid4().hex），而
    唤醒消息必须携带它，故先 mint 再以回调格式化消息。返回恰六键
    {"action": "background", "carrier_id", "delay_seconds", "wake_at",
    "command", "message"}；command 恰为 "sleep %d; echo %s" %
    (delay_seconds, shell_single_quote(message))。高峰跳过启用且唤醒
    被推迟时额外带 "skipped_peak": True；未推迟（或 peak 未启用）时
    不带这个键。
    """
    carrier_id = uuid.uuid4().hex
    delay_seconds = planned["delay_seconds"]
    text = message(carrier_id) if callable(message) else str(message)
    instruction = {
        "action": "background",
        "carrier_id": carrier_id,
        "delay_seconds": delay_seconds,
        "wake_at": planned["wake_at"],
        "command": "sleep %d; echo %s" % (delay_seconds,
                                          shell_single_quote(text)),
        "message": text,
    }
    if planned.get("skipped_peak"):
        instruction["skipped_peak"] = True
    return instruction


def pre_task_instruction(cli_path, repo_root, *, now, reset_at, grace_minutes,
                         peak=None, auto=True, max_resumes=3) -> "dict":
    """任务不存在时的「任务前计时器」规划（决策链，首中即返）。

    与 arm_instruction 同一个规划核心（plan_timer）与同一个载体构造面
    （_background_carrier），但没有任务状态可判——决策链只剩预算与
    规划两关：
      1. auto 不为真 → {"action": "none", "reason": "manual"}；
      2. max_resumes <= 0 → {"action": "none", "reason": "budget_zero"}；
      3. plan_timer(...) 给出原因码 → {"action": "none", "reason":
         <原因>}；
      4. 否则后台睡眠载体对象，message 用 PRE_TASK_WAKE_MESSAGE_
         TEMPLATE 填 cli_path / 载体 id / repo_root（两个路径先经
         shell_word——安全集内逐字填入，其余单引号包字面量，与
         wake_message 同一口径）——键形状与
         arm_instruction 的对象相同（含条件性 skipped_peak 键）。
    now、reset_at、grace_minutes 与 peak 的校验与 plan_wake 完全一致：
    非 datetime 的 now 或非法的 grace_minutes → ValueError（英文）。
    """
    if not isinstance(now, datetime):
        raise ValueError(
            "pre_task_instruction: now must be a datetime, got %r" % (now,))
    if not _is_plain_int(grace_minutes) or grace_minutes < 0:
        raise ValueError(
            "pre_task_instruction: grace_minutes must be an int >= 0,"
            " got %r" % (grace_minutes,))
    if not auto:
        return {"action": "none", "reason": REASON_MANUAL}
    if max_resumes <= 0:
        return {"action": "none", "reason": REASON_BUDGET_ZERO}
    planned, reason = plan_timer(now, reset_at, grace_minutes, peak=peak)
    if planned is None:
        return {"action": "none", "reason": reason}
    return _background_carrier(
        lambda carrier_id: PRE_TASK_WAKE_MESSAGE_TEMPLATE.format(
            cli_path=shell_word(cli_path), carrier_id=carrier_id,
            repo_root=shell_word(repo_root)),
        planned)


def armed_line(cli_path, task_id, carrier_id, wake_at, *, pre_task=False) -> str:
    """登记计时器的命令行（纯字符串拼接，零校验）。

    pre_task=False → "python3 <cli_path> wake <task_id> --armed <id>
    --wake-at <iso>"；pre_task=True → 任务前计时器的登记形态
    "python3 <cli_path> wake --pre-task --armed <id> --wake-at <iso>"。
    """
    if pre_task:
        return ("python3 %s wake --pre-task --armed %s --wake-at %s"
                % (cli_path, carrier_id, wake_at))
    return ("python3 %s wake %s --armed %s --wake-at %s"
            % (cli_path, task_id, carrier_id, wake_at))


def arm_instruction(task_id, goal, status, resume_block, repo_root,
                    cli_path, *, now, reset_at, grace_minutes, peak=None):
    """按序判定续跑再武装决策（命中即短路的决策链）。

    依次判定，命中即返回 {"action": "none", "reason": <原因>}：
      1. status ∈ TERMINAL_STATUSES → "terminal"；
      2. status == "waiting_user" → "waiting_user"（等用户期间计时
         器到点不是续跑候选——排在 manual 之前）；
      3. mode != "auto"（resume_block 为 None / 非 dict 时 mode 按
         "manual"）→ "manual"；
      4. max 不是普通 int（bool 不算；手改或损坏的账本字段不抛
         TypeError）→ "budget_zero"；
      5. count 不是普通 int（同上）→ "budget_exhausted"；
      6. max <= 0 → "budget_zero"；
      7. count >= max → "budget_exhausted"；
      8. plan_wake(now, reset_at, grace_minutes, peak=peak) 为 None →
         "no_reset_at"；
      9. planned 带 peak_unresolved 标记（推迟循环耗尽后时刻仍落在
         某个高峰窗口内——窗口之间只隔一个宽限分钟数、或 peak_days
         覆盖全周的病态配置）→ "peak_window_unresolved"；
      10. reset_delay = planned.get("reset_delay_seconds",
         planned["delay_seconds"])；reset_delay > MAX_WAKE_DELAY_
         SECONDS → "reset_too_far"（六小时上限按「到重置的距离」判
         定——高峰推迟不计入）；
      11. planned["delay_seconds"] > MAX_WAKE_DELAY_WITH_PEAK_SECONDS
         → 同样 "reset_too_far"（推迟后的睡眠另设三十小时绝对上限，
         只在病态的窗口配置下触发）。
    否则返回后台睡眠载体对象（action="background"）：
      - "carrier_id"：uuid.uuid4().hex（32 位十六进制；每次武装重新
        mint——旧计时器 / 重复通知拿不到与盘上一致的载体标识，冒充
        不了自动续跑）；
      - "delay_seconds"：>= 1 的整数；
      - "wake_at"：ISO 字符串（UTC、毫秒精度、Z 结尾）；
      - "command"：恰为 "sleep %d; echo %s" % (delay_seconds,
        shell_single_quote(message))；
      - "message"：wake_message(task_id, repo_root, cli_path,
        carrier_id)。
      - 高峰跳过启用且唤醒被推迟时额外带 "skipped_peak": True；未
        推迟（或 peak 未启用）时不带这个键（现有输出形状不变）。
    goal 参数不再参与决策（后台睡眠载体没有提示词面），保留在签名中
    以维持调用方兼容。第 8-11 步经 plan_timer 实现（与 pre_task_
    instruction 共用的规划核心），后台对象经 _background_carrier 构造
    （与 pre_task_instruction 共用的载体构造面）。
    """
    mode = "manual"
    count = 0
    max_resumes = 0
    if isinstance(resume_block, dict):
        mode = resume_block.get("mode")
        count = resume_block.get("count", 0)
        max_resumes = resume_block.get("max", 0)
    if status in TERMINAL_STATUSES:
        return {"action": "none", "reason": REASON_TERMINAL}
    if status == "waiting_user":
        return {"action": "none", "reason": REASON_WAITING_USER}
    if mode != "auto":
        return {"action": "none", "reason": REASON_MANUAL}
    if not _is_plain_int(max_resumes):
        return {"action": "none", "reason": REASON_BUDGET_ZERO}
    if not _is_plain_int(count):
        return {"action": "none", "reason": REASON_BUDGET_EXHAUSTED}
    if max_resumes <= 0:
        return {"action": "none", "reason": REASON_BUDGET_ZERO}
    if count >= max_resumes:
        return {"action": "none", "reason": REASON_BUDGET_EXHAUSTED}
    planned, reason = plan_timer(now, reset_at, grace_minutes, peak=peak)
    if planned is None:
        return {"action": "none", "reason": reason}
    return _background_carrier(
        lambda carrier_id: wake_message(task_id, repo_root, cli_path,
                                        carrier_id),
        planned)
