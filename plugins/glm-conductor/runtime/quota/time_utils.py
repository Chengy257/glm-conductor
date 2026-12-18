#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor quota 时间原语落点。

职责：
    承载 quota 域语义稳定的 ISO-8601 UTC 解析原语 _parse_iso_utc：
    ISO8601 时刻文本 → aware datetime（UTC）。parser（观测 reset 的
    时刻比较）与 resolver（缓存 fetched_at 解析）共用这一个实现。

    同名近亲（各自留驻原模块，不合并——微差即非重复，错误合并才是
    失败模式）：
      - runtime.quota.resolver._normalize_now：now 注入归一；
      - runtime.durable_io / runtime.writer_guard / runtime.quota.
        _http 的 _utc_now_iso(_ms)：各自模块的落盘时刻口径。

依赖：
    仅 Python 3.7 标准库（datetime），零第三方依赖，零 I/O；
    不 import 任何 runtime 模块——时间原语是 quota 依赖图的最底层
    （parser / resolver 均可向下依赖本模块，本模块绝不反向）。
"""

from datetime import datetime, timezone


def _parse_iso_utc(text):
    """把 ISO8601 时刻文本解析为 aware datetime（UTC）；失败 → None。

    统一 Z 形式（"2026-08-28T06:45:02Z"，reset_at 的输出形式）；
    Python 3.7 的 fromisoformat 不认 Z 后缀，先改写为 +00:00。
    非 str / 空 / 不可解析 → None（调用方一律按「未知」fail-open）。
    """
    if not isinstance(text, str) or text == "":
        return None
    raw = text.strip()
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment
