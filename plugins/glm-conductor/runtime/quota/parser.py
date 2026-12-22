#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor quota 标准化解析与评估层（纯函数）。

职责：
    把 provider 监控端点的原始响应体解析为标准化 snapshot dict，
    并在此之上做四态评估与观测 reset 选择：
      - parse_quota_body()：envelope → snapshot；容忍加性未知字段，
        容忍 weekly 缺席（lite 套餐实测只有 five_hour 窗）；
      - coerce_percent()：percentage / 剩余比例 → 0..100 的两位小数
        float，任何不可信输入一律 None（不静默造数）；
      - epoch_ms_to_iso()：nextResetTime（epoch 毫秒）→ UTC
        ISO8601 秒精度字符串（"2026-08-28T06:45:02Z" 形式）；
      - evaluate()：四态评估（snapshot → 逐窗 AVAILABLE /
        PRESSURE / EXHAUSTED / UNKNOWN + 总体 status + 英文 reason）；
      - earliest_future_reset_at()：已识别窗口中最早的有效未来观测
        reset_at，UTC instant 显式比较、与窗口状态无关的纯函数。

判窗纪律（本模块的核心规则）：
    绝不按 type 字段或数组位置判窗（TOKENS_LIMIT / CREDIT_LIMIT /
    TIME_LIMIT 都可能出现语义窗），只用语义字段：
        unit == 3 且 number == 5 → five_hour
        unit == 6 且 number == 1 → weekly
    其他 unit/number 组合（含缺语义字段的任何条目）→ 跳过，容忍
    不报错；同一 kind 重复出现时保留第一条，后续同 kind 跳过。
    snapshot 的 windows 按 five_hour 在前、weekly 在后排序；
    weekly 是可选的——解析层绝不假设双窗必然存在。

status 纪律：
    snapshot 的 status 恒为 None——解析（parse_quota_body）不判断
    状态、不猜测；AVAILABLE / PRESSURE / EXHAUSTED / UNKNOWN 的
    四态评估由本模块 evaluate() 承担。

不透明纪律：
    snapshot 不透出任何原始响应字段（usageDetails / currentValue /
    usage 等一律不透出），不含任何秘密；plan_generation 由条目
    type 词汇推断（任一 CREDIT_LIMIT → "v3"，否则有 TOKENS_LIMIT →
    "v2"，否则 None）——这是套餐代际标签，与判窗无关。

依赖：
    仅 Python 3 标准库（datetime / math）+ runtime.quota.time_utils
    （ISO-8601 UTC 时间原语，导入方向 parser → time_utils，本模块
    绝不被其反向依赖），零第三方依赖。
"""

import math
from datetime import datetime, timedelta, timezone

from runtime.quota.provider import QuotaProviderError
from runtime.quota.time_utils import _parse_iso_utc

# —— 词汇表常量 ——

# 标准化窗口种类（five_hour 在前 weekly 在后）
WINDOW_KINDS = ("five_hour", "weekly")
# quota 状态词汇（解析层不判断，snapshot.status 恒 None）
QUOTA_STATUSES = ("AVAILABLE", "PRESSURE", "EXHAUSTED", "UNKNOWN")

# 判窗语义字段映射（实测映射；与 type 无关）
_FIVE_HOUR_UNIT = 3
_FIVE_HOUR_NUMBER = 5
_WEEKLY_UNIT = 6
_WEEKLY_NUMBER = 1

# epoch 毫秒起点（UTC）
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)

# epoch 毫秒可信下限：低于 10**11 的毫秒值落在 1973-03-03 之前——
# 几乎总是毫秒位给了秒级时间戳（单位错误）——一律 None（不猜单位）
_MIN_EPOCH_MS = 10 ** 11


# —— 数值归一助手（纯函数） ——

def coerce_percent(value):
    """把 percentage 类输入归一为 0..100 的 float（四舍五入到 2 位小数）。

    - int / float（bool 除外）且 0 <= value <= 100 → float(value)；
    - 其余一律 None：None / str / 越界 / nan / inf / 其他类型。
    数据不完整时宁可 None 也不造数。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    if value < 0 or value > 100:
        return None
    return round(float(value), 2)


def epoch_ms_to_iso(value):
    """把 epoch 毫秒时间戳转为 UTC ISO8601 秒精度字符串。

    - 数值（bool 除外）且 ≥ _MIN_EPOCH_MS（10**11；1973-03-03 之前
      的毫秒时刻几乎总是毫秒位给了秒级时间戳——单位错误，不猜）→
      "YYYY-MM-DDTHH:MM:SSZ" 形式（如 "2026-08-28T06:45:02Z"，
      秒精度，毫秒截断）；
    - 其余一律 None：None / 非数值 / <= 0 / 低于 _MIN_EPOCH_MS /
      nan / inf / 超出 datetime 可表示范围。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    if value <= 0:
        return None
    if value < _MIN_EPOCH_MS:
        # 低于 10**11 ms（1973-03-03 之前）：秒级时间戳给错单位，不猜
        return None
    total_seconds = int(value) // 1000
    try:
        moment = _EPOCH_UTC + timedelta(seconds=total_seconds)
    except (OverflowError, ValueError, OSError):
        return None
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


# —— 判窗与条目解析（内部助手） ——

def _window_kind(item):
    """按语义字段判窗（与 type 无关）；不匹配 → None。"""
    unit = item.get("unit")
    number = item.get("number")
    if isinstance(unit, bool) or isinstance(number, bool):
        return None
    if not isinstance(unit, (int, float)) or not isinstance(number, (int, float)):
        return None
    if unit == _FIVE_HOUR_UNIT and number == _FIVE_HOUR_NUMBER:
        return "five_hour"
    if unit == _WEEKLY_UNIT and number == _WEEKLY_NUMBER:
        return "weekly"
    return None


def _used_percent(item):
    """条目的已用百分比：percentage 优先，缺失时走 remaining 回退。

    - coerce_percent(percentage) 非 None → 直接用；
    - None 时回退：remaining 为数值且 0 <= r <= 100 → used =
      coerce_percent(100 - r)（remaining 语义是「剩余百分比」）；
    - 再无 → None（数据不完整，窗口保留但 used_percent=None）。
    """
    used = coerce_percent(item.get("percentage"))
    if used is not None:
        return used
    remaining = item.get("remaining")
    if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
        return None
    if not math.isfinite(remaining) or remaining < 0 or remaining > 100:
        return None
    return coerce_percent(100 - remaining)


def _parse_window(item):
    """把单个语义条目解析为标准化窗口 dict。"""
    used = _used_percent(item)
    return {
        "kind": _window_kind(item),
        "used_percent": used,
        "remaining_percent":
            coerce_percent(100 - used) if used is not None else None,
        "reset_at": epoch_ms_to_iso(item.get("nextResetTime")),
    }


def _plan_generation(limits):
    """由条目 type 词汇推断套餐代际：CREDIT_LIMIT → v3，
    否则有 TOKENS_LIMIT → v2，否则 None（与判窗无关的标签推断）。"""
    has_credit = False
    has_tokens = False
    for item in limits:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "CREDIT_LIMIT":
            has_credit = True
        elif item_type == "TOKENS_LIMIT":
            has_tokens = True
    if has_credit:
        return "v3"
    if has_tokens:
        return "v2"
    return None


# —— 主入口 ——

def parse_quota_body(body, *, provider, fetched_at):
    """把监控端点原始响应体解析为标准化 snapshot dict。

    参数：
      - body：json.load 后的响应体（任意类型，结构错误 → malformed）；
      - provider：provider 标识，原样进入 snapshot["provider"]；
      - fetched_at：抓取时刻标记，原样进入 snapshot["fetched_at"]。

    行为：
      - body 非 dict → QuotaProviderError(kind="malformed")；
      - data = body.get("data") 非 dict 时，若 body 自身含 limits
        键则直接用 body 当 data（裸 limits 形态），否则 malformed；
      - limits 非 list 或为空 → malformed；
      - 逐条目判窗（语义字段，与 type 无关）：非 dict 条目跳过；
        unit/number 不映射任何 kind 的条目跳过；同 kind 重复保留
        第一条；windows 按 five_hour 在前 weekly 在后排序；
      - percentage 缺失走 remaining 回退（见 _used_percent），两者
        都不可信时窗口保留但 used_percent / remaining_percent 为
        None（显式未知优于伪造数值）；
      - plan_generation / plan_level / status 规则见模块 docstring
        （status 恒 None——评估属本模块 evaluate()）。

    返回（不含任何原始响应字段与秘密）：
        {"provider": ..., "plan_generation": ..., "plan_level": ...,
         "fetched_at": ..., "status": None,
         "windows": [{"kind", "used_percent", "remaining_percent",
                      "reset_at"}, ...]}
    """
    if not isinstance(body, dict):
        raise QuotaProviderError(
            "quota response body must be a JSON object, got %s"
            % type(body).__name__,
            "malformed")
    data = body.get("data")
    if not isinstance(data, dict):
        if "limits" in body:
            # 裸 limits 形态：无 data envelope，body 自身承载条目
            data = body
        else:
            raise QuotaProviderError(
                "quota response lacks the data.limits structure"
                " (not a successful-response shape)",
                "malformed")
    limits = data.get("limits")
    if not isinstance(limits, list) or not limits:
        raise QuotaProviderError(
            "quota response data.limits must be a non-empty array",
            "malformed")

    windows = []
    seen_kinds = set()
    for item in limits:
        if not isinstance(item, dict):
            continue  # 条目级容错：非 dict 条目跳过，不影响其余条目
        kind = _window_kind(item)
        if kind is None or kind in seen_kinds:
            continue  # 不映射任何 kind / 重复 kind：跳过，容忍不报错
        seen_kinds.add(kind)
        window = _parse_window(item)
        window["kind"] = kind
        windows.append(window)
    windows.sort(key=lambda window: WINDOW_KINDS.index(window["kind"]))

    level = data.get("level")
    return {
        "provider": provider,
        "plan_generation": _plan_generation(limits),
        "plan_level": level if isinstance(level, str) else None,
        "fetched_at": fetched_at,
        "status": None,  # 恒 None：状态评估见本模块 evaluate()
        "windows": windows,
    }


# —— 四态评估 ——

# PRESSURE 判定阈值缺省值（remaining <= 阈值即接近耗尽）
DEFAULT_PRESSURE_THRESHOLD_PERCENT = 10.0

# 四态严重度：数值越大越严重，总体 = 最严重者
_SEVERITY = {"AVAILABLE": 0, "UNKNOWN": 1, "PRESSURE": 2, "EXHAUSTED": 3}


# —— 内部小助手（纯函数） ——

def _is_number(value):
    """值是否为可信数值：int/float（bool 除外）且有限。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _fmt_number(value):
    """把数值格式化为紧凑文本（300.0 → "300"，12.34 → "12.34"），
    用于 reason 中的剩余百分比与宽限秒数。"""
    value = round(float(value), 2)
    if value == int(value):
        return str(int(value))
    return str(value)


def _kind_names(windows):
    """把窗口列表的 kind 拼为清单（如 "five_hour, weekly"；空清单回退
    "window"）。"""
    names = [str(w.get("kind")) for w in windows
             if isinstance(w, dict) and w.get("kind")]
    return ", ".join(names) if names else "window"


# —— 四态评估 ——

def _evaluate_window(item, threshold):
    """评估单个窗口 → {"kind","status","used_percent",
    "remaining_percent","reset_at"}；原始字段原样透传，仅新增 status。

    - item 非 dict → 整窗 UNKNOWN（fail-open，明细保留）；
    - used_percent 未知（None / 非数值）→ 该窗 UNKNOWN（锁定规则
      第一优先；显式未知优于猜测）；
    - used >= 100 或 remaining <= 0 → EXHAUSTED；
    - 0 < remaining <= threshold → PRESSURE；
    - 否则 AVAILABLE。remaining 取 snapshot 的 remaining_percent，
      缺失时用 100 - used 推导；两者都不可得已并入 UNKNOWN 分支。
    """
    if not isinstance(item, dict):
        return {"kind": None, "status": "UNKNOWN", "used_percent": None,
                "remaining_percent": None, "reset_at": None}
    used = item.get("used_percent")
    has_used = _is_number(used)
    remaining = item.get("remaining_percent")
    if _is_number(remaining):
        remaining = float(remaining)
    elif has_used:
        remaining = 100.0 - float(used)  # 快照缺 remaining 时推导
    else:
        remaining = None
    if not has_used or remaining is None:
        status = "UNKNOWN"
    elif float(used) >= 100 or remaining <= 0:
        status = "EXHAUSTED"
    elif remaining <= threshold:
        status = "PRESSURE"
    else:
        status = "AVAILABLE"
    return {
        "kind": item.get("kind"),
        "status": status,
        "used_percent": used,
        "remaining_percent": item.get("remaining_percent"),
        "reset_at": item.get("reset_at"),
    }


# 语言耦合提醒：evaluate 输出的 reason 以英文直出为唯一口径；
# 未识别形状会诚实降级为英文 reason 直出，不虚构中文。
def _overall_reason(status, windows):
    """按总体状态构造英文一句话 reason。"""
    exhausted = [w for w in windows if w["status"] == "EXHAUSTED"]
    pressure = [w for w in windows if w["status"] == "PRESSURE"]
    unknown = [w for w in windows if w["status"] == "UNKNOWN"]
    parts = []
    if exhausted:
        parts.append("%s exhausted" % _kind_names(exhausted))
    if pressure:
        segments = []
        for w in pressure:
            segment = "%s near threshold" % (
                w["kind"] if w.get("kind") else "window")
            if _is_number(w["remaining_percent"]):
                # join 空格 + 钉定片段 '(%s%% remaining)'
                segment += " " + "(%s%% remaining)" % _fmt_number(
                    w["remaining_percent"])
            segments.append(segment)
        parts.append(", ".join(segments))
    if status == "EXHAUSTED":
        return ", ".join(parts)
    if status == "PRESSURE":
        return parts[0] if parts else "quota near threshold"
    if status == "UNKNOWN":
        if unknown:
            return "window data incomplete (used/remaining missing for %s)" \
                   % _kind_names(unknown)
        return "window data incomplete"
    return "window headroom sufficient"


def evaluate(snapshot, *, pressure_threshold_percent=
             DEFAULT_PRESSURE_THRESHOLD_PERCENT):
    """对标准化 snapshot 做四态评估（纯函数，零 I/O）。

    参数：
      - snapshot：parser.parse_quota_body 产出的标准化形状 dict
        （也接受同形状的手写 dict）；非 dict / windows 非 list /
        windows 为空 → 总体 UNKNOWN（windows 输出 []，reason 注明
        无可用窗口数据）；
      - pressure_threshold_percent：PRESSURE 阈值，缺省 10.0；非
        有限数值（bool / str / nan / inf / None）→ ValueError。

    返回：
      {"status": <四态之一>,
       "windows": [{"kind", "status", "used_percent",
                    "remaining_percent", "reset_at"}, ...],
       "reason": <英文一句话>}
    windows 与输入逐窗一一对应（原始字段原样透传，仅新增 status），
    坏窗明细保持可见；总体 = 最严重窗口的状态，但任一窗 UNKNOWN 且
    其余窗无 EXHAUSTED/PRESSURE 时总体 UNKNOWN（fail-open）。
    """
    if not _is_number(pressure_threshold_percent):
        raise ValueError(
            "evaluate: pressure_threshold_percent must be a finite number,"
            " got %r" % (pressure_threshold_percent,))
    threshold = float(pressure_threshold_percent)

    no_window_result = {
        "status": "UNKNOWN",
        "windows": [],
        "reason": "no usable window data, status unknown",
    }
    if not isinstance(snapshot, dict):
        return no_window_result
    raw_windows = snapshot.get("windows")
    if not isinstance(raw_windows, list) or not raw_windows:
        return no_window_result

    windows = [_evaluate_window(item, threshold) for item in raw_windows]
    overall = max((w["status"] for w in windows),
                  key=lambda name: _SEVERITY[name])
    return {
        "status": overall,
        "windows": windows,
        "reason": _overall_reason(overall, windows),
    }


# —— 观测 reset 选择 ——

def _observation_now(now):
    """归一 earliest_future_reset_at 的 now 注入参数（None → 当前
    UTC；datetime / ISO8601 串 → 时刻；非法 → ValueError）。"""
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now
    moment = _parse_iso_utc(now)
    if moment is None:
        raise ValueError(
            "earliest_future_reset_at: now must be a datetime or ISO8601"
            " string, got %r" % (now,))
    return moment


def earliest_future_reset_at(evaluation, *, now=None):
    """已识别窗口中最早的有效未来观测 reset_at（纯函数，零 I/O）。

    参数：
      - evaluation：parser.evaluate() 的输出 dict；None / 形状不全
        （非 dict / windows 非 list）一律按「无候选」返回 None，
        绝不抛错；
      - now：参考时刻注入（None → 当前 UTC；datetime / ISO8601
        字符串），供测试与调用方注入；非法 → ValueError。

    选择规则：
      - 只认已识别窗口（kind ∈ WINDOW_KINDS）；非 dict 窗口跳过；
      - reset_at 必须可解析为 UTC instant（_parse_iso_utc 显式时刻
        比较——绝不依赖字符串字典序巧合）且严格晚于 now；
      - 多个候选取更早（按时刻取 min，返回该窗口的观测字符串
        原样——绝不重排格式、绝不虚构）；
      - 已过期 / 无效（缺失 / 不可解析）的 reset 一律不参与；
      - 无候选 → None（调用方按无 reset 降级如实披露，绝不虚构）。
    """
    moment = _observation_now(now)
    if not isinstance(evaluation, dict):
        return None
    windows = evaluation.get("windows")
    if not isinstance(windows, list):
        return None
    best_moment = None
    best_raw = None
    for window in windows:
        if not isinstance(window, dict):
            continue
        if window.get("kind") not in WINDOW_KINDS:
            continue  # 只认已识别窗口（five_hour / weekly）
        raw = window.get("reset_at")
        parsed = _parse_iso_utc(raw)
        if parsed is None or not parsed > moment:
            continue  # 无效 / 已过期：绝不参与、绝不虚构
        if best_moment is None or parsed < best_moment:
            best_moment = parsed
            best_raw = raw
    return best_raw

