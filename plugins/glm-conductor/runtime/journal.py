#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3 任务执行日志层（events.jsonl）。

职责：
    管理 v3 任务的本地执行日志 `.glm-conductor/tasks/<task-id>/events.jsonl`：
    append-only 追加、容错读取、尾部查询。用途是本地执行溯源
    （调试 / 恢复 / 审计），不是遥测。

约束：
    - append-only：append_event 是本模块唯一写入口，只以追加模式（"a"）
      打开文件，绝不重写 / 截断 / 清空已有内容；
    - 任务隔离：日志按任务目录存放，与 runtime.state 管理的 state.json
      同处一个任务目录（<repo_root>/.glm-conductor/tasks/<task-id>/），
      各管各的文件，互不越界；
    - 本地：纯本地文件操作，不做任何网络行为；
    - 无秘密值：调用方不得把凭证 / Authorization 头等秘密值写入事件；
    - 无完整 prompt：只记录结构化事实（事件名 + 少量字段），不落完整
      prompt、完整模型响应或完整源码。

并发限制：
    本模块不做文件锁，同一任务的 journal 写入由调用方串行化。

时间戳：
    每条事件的 "ts" 由 append_event 统一管理（UTC ISO8601，毫秒精度），
    调用方不得在事件中自带 "ts"；测试 / 回放可通过 ts 参数显式传入。

依赖：
    仅 Python 3 标准库（datetime / json / pathlib），零第三方依赖，
    `python3 -S` 可运行。
"""

import json
import re
from datetime import datetime, timezone
from pathlib import Path

JOURNAL_FILENAME = "events.jsonl"

# 任务标识词汇（唯一写入口 append_event 强制）：字母数字开头，仅含字
# 母数字与连字符。task_id 直接进 journal 路径的目录段——拒绝路径分
# 隔符（"../x"、"a/b"、"a\\b"）等任何能越出任务目录的形态；读者
# （journal_path / read_events / tail_events）保持宽容不校验（锚点 \Z：
# `$` 也匹配尾换行之前——"a\n" 不得过闸）
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*\Z")

# 任务级事件封闭词汇表（恰十三名；v3.2 为十二名，wake_patrol 为其后新
# 增）：append_event 在任何 I/O 之前强制成员资格——词汇外事件名抛
# JournalError（绝不写入半条非法事件）。
# 旧事件名 workflow_started（实施 run 记账）随批次事实模型退役：
# run 记账拆为 batch_compiled / batch_reserved / run_bound /
# run_recorded，取消请求拆出 cancel_requested。
TASK_EVENTS = (
    "task_started",         # 任务创建落盘
    "batch_compiled",       # 批次编译产物落盘
    "batch_reserved",       # 批次取得预约（--release 释放同记此事件）
    "run_bound",            # run 绑定到批次
    "run_recorded",         # run 终态事实登记
    "validation_recorded",  # 验收检查记录
    "review_recorded",      # 终审裁决记录
    "wake_armed",           # auto 模式唤醒武装
    "wake_resumed",         # 定时唤醒恢复记账
    "wake_patrol",          # 定时唤醒到点但主会话无事可做（不计数）
    "waiting_user",         # 迁入 waiting_user
    "cancel_requested",     # 取消请求登记
    "task_finished",        # 终态收尾（complete / fail / cancel）
)


class JournalError(Exception):
    """journal 读取/写入的结构性错误（strict 模式坏行、非法事件等）。"""


def journal_path(repo_root, task_id):
    """返回任务执行日志路径 <repo_root>/.glm-conductor/tasks/<task_id>/events.jsonl。"""
    return (Path(repo_root) / ".glm-conductor" / "tasks" / str(task_id)
            / JOURNAL_FILENAME)


def append_event(repo_root, task_id, event, *, ts=None):
    """向任务 journal 追加一条事件，返回写入的完整事件 dict（含 ts）。

    校验（结构性错误抛 JournalError，且在任何 I/O 之前完成）：
      - event 必须是 dict 且含非空 str 的 "event" 键；
      - 事件名必须 ∈ TASK_EVENTS（封闭词汇；词汇外拒绝，消息列出
        全部合法事件名）；
      - event 不得含 "ts" 键（时间戳由本函数管理，调用方不得伪造）；
      - task_id 必须是非空 str，字母数字开头、仅含字母数字与连字符
        （task_id 直接进 journal 路径的目录段，拒绝 "../x"、"a/b"
        等能越出任务目录的形态；读者不校验）。

    ts：缺省时自动生成 datetime.now(timezone.utc).isoformat(
        timespec="milliseconds")；也可显式传入 ISO8601 字符串
        （测试 / 回放用）。

    写入：单行 JSON（UTF-8、ensure_ascii=False、键序保持插入序，
    ts 为首键）+ "\\n"，目录不存在自动创建（parents=True）。
    I/O 异常（OSError 等）自然向上抛，不吞。
    """
    if not isinstance(event, dict):
        raise JournalError("event must be a dict, got %s" % type(event).__name__)
    name = event.get("event")
    if not isinstance(name, str) or not name:
        raise JournalError('event must contain a non-empty str "event" key')
    if name not in TASK_EVENTS:
        raise JournalError(
            "unknown event %r; allowed task events: %s"
            % (name, ", ".join(TASK_EVENTS)))
    if "ts" in event:
        raise JournalError(
            'event must not carry its own "ts" key'
            " (timestamps are managed by append_event)")

    # task_id 检查在事件检查之后、任何 I/O 之前：task_id 直接进 journal
    # 路径的目录段——路径分隔符 / ".." 等能越出任务目录的形态一律拒绝
    # （读者 journal_path / read_events / tail_events 不校验）
    if not isinstance(task_id, str) or not _TASK_ID_RE.match(task_id):
        raise JournalError(
            "task_id %.80r must start with a letter or digit and contain"
            " only letters, digits and hyphens" % (task_id,))

    if ts is None:
        ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")

    # 不改动调用方传入的 dict；ts 置首，其余键保持插入序
    record = {"ts": ts}
    record.update(event)

    path = journal_path(repo_root, task_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    # newline="\n"：Windows 下也不做换行翻译，保证文件恒为 "\n" 分隔的 jsonl
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def read_events(repo_root, task_id, *, strict=False):
    """按文件顺序读取任务 journal 的全部事件，返回 dict 列表。

    容错（默认）：文件不存在返回 []；空白行跳过；坏行（JSON 解析失败
    或解析结果非 dict）跳过——截断尾行常见于写入中断，不能让整个日志
    不可读。strict=True 时坏行抛 JournalError，消息含 1 起始行号。

    读取实现：
      - 按 "\\n" 切分行而非 splitlines：事件值中的 U+0085 / U+2028 /
        U+2029 经 json.dumps(ensure_ascii=False) 原样写入（合法 JSON
        单行内容），splitlines 会在这些字符处错误断行，把一条事件拆成
        两段、后段按坏行静默丢弃；写入端 newline="\\n" 已保证文件恒为
        "\\n" 分隔，按 "\\n" 切分即正确；
      - errors="replace"：尾部撕裂的多字节 UTF-8 字符（写入中断时部分
        落盘）解码为替换符而非抛 UnicodeDecodeError——撕裂字符所在行
        解析失败，按上述坏行逻辑处理（默认跳过 / strict 报错），
        整个日志仍可读。
    """
    path = journal_path(repo_root, task_id)
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
    events = []
    for lineno, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            item = None
        if not isinstance(item, dict):
            if strict:
                raise JournalError(
                    "%s line %d is not a valid event JSON object"
                    % (path, lineno))
            continue
        events.append(item)
    return events


def tail_events(repo_root, task_id, n=20, *, event=None):
    """返回最近 n 条事件（保持文件顺序，取尾部不反转）。

    n <= 0 或文件不存在返回 []；event 给出时只统计该事件类型的行。
    """
    if n <= 0:
        return []
    events = read_events(repo_root, task_id)
    if event is not None:
        events = [item for item in events if item.get("event") == event]
    return events[-n:]
