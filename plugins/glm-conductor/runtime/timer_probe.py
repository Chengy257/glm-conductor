#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""glm-conductor 续跑计时器载体（carrier）进程探针。

职责：
    回答一个问题：某个续跑计时器的后台进程（「载体」）此刻是否真的
    还在本机运行。读取一次进程表（Windows：PowerShell CIM；
    Linux：/proc；macOS：ps），在各进程命令行里查找载体标识，由
    running() 给出 running / absent / unknown 三态判定。发问的 CLI
    进程自身命令行带着载体标识（wake <task> --resume --carrier
    <id>），启动它的 shell 链同样如此，故 find() 恒排除发问进程及
    其全部祖先。本模块不写任何文件、不用网络，仅 Python 3.7 标准库
    （json / os / subprocess / sys / time）；由 runtime.continuity
    在函数内 import。宿主事实一行：ZCode 4.2.1 for Windows 的后台
    Bash 命令以 bash.exe -c 运行，命令文本连同其中的载体标识一并
    进入 Win32_Process.CommandLine。
"""

import json
import os
import subprocess
import sys
import time

# —— 词汇表与数值常量 ——

# running() 的三态判定词汇
RUNNING = "running"
ABSENT = "absent"
UNKNOWN = "unknown"

# 进程表来源词汇（snapshot / running 结果里的 method 取值）
METHOD_CIM = "cim"
METHOD_PROCFS = "procfs"
METHOD_PS = "ps"
METHOD_NONE = "none"

# 词汇表单一出处：LIVENESS_STATES 是 state 取值集合，METHODS 是
# method 取值集合（后续批次的 config / doctor 校验可复用，避免
# 字面量散落）
LIVENESS_STATES = (RUNNING, ABSENT, UNKNOWN)
METHODS = (METHOD_CIM, METHOD_PROCFS, METHOD_PS, METHOD_NONE)

# 进程表查询的缺省超时（秒）：CIM 全表查询实测约 0.4 s（约 450 个
# 进程），8 s 留足余量
DEFAULT_TIMEOUT_SECONDS = 8.0

# find() 上溯祖先链的跳数上限：ppid 链的环路与超长链的保险丝
MAX_ANCESTOR_HOPS = 16

# Linux 进程表根目录（模块常量；测试以 patch 注入临时目录）
PROC_ROOT = "/proc"


def windows_command() -> list:
    """Windows 进程表查询命令（规格逐字 argv）：PowerShell CIM 一次
    取全表的 pid / ppid / 命令行，JSON 压缩输出。-NoProfile +
    -NonInteractive 防宿主 profile 干扰与交互挂起；输出编码固定
    UTF8，防非 ASCII 命令行被转码成乱码。"""
    return [
        "powershell", "-NoProfile", "-NonInteractive", "-Command",
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
        " Get-CimInstance Win32_Process"
        " | Select-Object ProcessId,ParentProcessId,CommandLine"
        " | ConvertTo-Json -Compress",
    ]


def find(carrier_id, rows, own_pid=None) -> list:
    """在进程表行里找命令行含 carrier_id 的 pid（纯函数）。

    rows 是 (pid, ppid, cmdline) 行的 list / tuple；返回升序 pid
    列表。own_pid 非 None 时排除 own_pid 及其全部祖先（沿 rows 的
    ppid 链上溯，至多 MAX_ANCESTOR_HOPS 跳；ppid 为 0、pid 已访问
    过（环路）、或父 pid 不在 rows 中即停）。排除的原因：发问的
    CLI 进程自身命令行带着载体标识，启动它的 shell 链同样如此。
    carrier_id 须为非空 str、rows 须为 list / tuple，否则
    ValueError。
    """
    if not isinstance(carrier_id, str) or carrier_id == "":
        raise ValueError(
            "carrier_id must be a non-empty str, got %r" % (carrier_id,))
    if not isinstance(rows, (list, tuple)):
        raise ValueError(
            "rows must be a list or tuple, got %r" % (type(rows),))
    excluded = set()
    if own_pid is not None:
        excluded.add(own_pid)
        rows_by_pid = dict((row[0], row[1]) for row in rows)
        current = own_pid
        for _ in range(MAX_ANCESTOR_HOPS):
            parent = rows_by_pid.get(current)
            if parent is None:
                break
            if parent == 0 or parent in excluded:
                break
            excluded.add(parent)
            current = parent
    return sorted(row[0] for row in rows
                  if carrier_id in row[2] and row[0] not in excluded)


def snapshot(timeout=DEFAULT_TIMEOUT_SECONDS) -> "tuple":
    """按 sys.platform 选进程表来源，读一次进程表 → (rows, method)。

    "win32" → PowerShell CIM（METHOD_CIM）；"linux" → /proc
    （METHOD_PROCFS）；"darwin" → ps（METHOD_PS）；其余平台 →
    (None, METHOD_NONE)。环境故障时 rows 为 None（method 仍标明
    所选来源）。timeout 原样传给所选 snapshotter。
    """
    if sys.platform == "win32":
        return _windows_snapshot(timeout), METHOD_CIM
    if sys.platform == "linux":
        return _procfs_snapshot(timeout), METHOD_PROCFS
    if sys.platform == "darwin":
        return _ps_snapshot(timeout), METHOD_PS
    return None, METHOD_NONE


def _windows_snapshot(timeout):
    """PowerShell CIM 读一次进程表 → rows | None。

    stdout 按 UTF-8（errors="replace"）解码后 json 解析：顶层 list
    为全表，顶层 dict 为单进程（ConvertTo-Json 对单元素集合的收
    缩形态）；每个条目取 ProcessId / ParentProcessId（int）与
    CommandLine（str，null / 缺失时取 ""）。环境故障（OSError /
    子进程超时 / 非 JSON / pid 非数值）→ None，绝不抛异常。
    """
    try:
        completed = subprocess.run(
            windows_command(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        data = json.loads(completed.stdout.decode("utf-8",
                                                  errors="replace"))
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            items = [data]
        else:
            return None
        rows = []
        for item in items:
            pid = int(item["ProcessId"])
            ppid = int(item["ParentProcessId"])
            cmdline = item.get("CommandLine")
            if not isinstance(cmdline, str):
                cmdline = ""
            rows.append((pid, ppid, cmdline))
        return rows
    except (OSError, subprocess.SubprocessError, ValueError, KeyError,
            TypeError, AttributeError):
        return None


def _procfs_snapshot(timeout):
    """直读一次 /proc 进程表 → rows | None。

    数字号目录 → (pid, ppid, cmdline)：cmdline 为
    /proc/<pid>/cmdline 按 b"\0" 切分、去空段、单空格重新拼接后
    解码；ppid 取 /proc/<pid>/status 的 PPid: 行数值。任一文件读
    不出（目录缺 cmdline / status、PPid 行缺失等）→ 该条目跳过；
    PROC_ROOT 目录不存在 → None。timeout 仅为三来源签名一致保留
    （/proc 直读，不 spawn 子进程）。"""
    try:
        names = os.listdir(PROC_ROOT)
    except OSError:
        return None
    rows = []
    for name in sorted(names):
        if not name.isdigit():
            continue
        base = os.path.join(PROC_ROOT, name)
        try:
            with open(os.path.join(base, "cmdline"), "rb") as handle:
                raw = handle.read()
            cmdline = b" ".join(
                part for part in raw.split(b"\0") if part).decode(
                "utf-8", errors="replace")
            ppid = None
            with open(os.path.join(base, "status"), "r",
                      encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if line.startswith("PPid:"):
                        ppid = int(line.split(":", 1)[1].strip())
                        break
        except (OSError, ValueError):
            continue
        if ppid is None:
            continue
        rows.append((int(name), ppid, cmdline))
    return rows


def _ps_snapshot(timeout):
    """ps 读一次进程表 → rows | None。

    每条非空输出行以 split(None, 2) 切分：不足三段 → cmdline 取
    ""，不足两段（残行）→ 整行跳过；pid / ppid 非数值 → None。
    creationflags 经 getattr 取（非 Windows 平台为 0，行为不变）。"""
    try:
        completed = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,command="],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        rows = []
        for line in completed.stdout.decode("utf-8",
                                            errors="replace").splitlines():
            if not line.strip():
                continue
            parts = line.split(None, 2)
            if len(parts) < 2:
                continue
            rows.append((int(parts[0]), int(parts[1]),
                         parts[2] if len(parts) > 2 else ""))
        return rows
    except (OSError, subprocess.SubprocessError, ValueError, KeyError,
            TypeError, AttributeError):
        return None


def running(carrier_id, *, rows=None, method=None,
            timeout=DEFAULT_TIMEOUT_SECONDS, retry_seconds=0.0) -> dict:
    """载体进程是否在运行 → 恰三键 {"state", "method", "pids"} 的
    dict；环境故障不抛异常。

    判定链：
      1. carrier_id 形状校验（非空 str，否则 ValueError，与 find
         一致）；
      2. 注入约定：rows / method 任一非 None 即视为调用方注入了
         数据，直接使用给定值、不 spawn 任何子进程；两者皆 None 才
         snapshot(timeout) 现读一次；
      3. rows 为 None → UNKNOWN（method 原样带回）；
      4. 否则 pids = find(carrier_id, rows, os.getpid())：非空 →
         RUNNING，空 → ABSENT；
      5. 判定为 ABSENT、retry_seconds > 0 且数据不是注入的 → 睡
         retry_seconds 后现读一次新快照并按 3/4 重算（新快照为
         None 也照 3 判 UNKNOWN）。
    注入约定取「任一给定即注入」：规格用例 running(cid, rows=None,
    method="cim") 须无确定性风险地返回 UNKNOWN——若要求两者同时
    给定才算注入，该用例会 spawn 真实进程表查询。"""
    if not isinstance(carrier_id, str) or carrier_id == "":
        raise ValueError(
            "carrier_id must be a non-empty str, got %r" % (carrier_id,))
    injected = rows is not None or method is not None
    if injected:
        rows_now, method_now = rows, method
    else:
        rows_now, method_now = snapshot(timeout)
    if rows_now is None:
        return {"state": UNKNOWN, "method": method_now, "pids": []}
    pids = find(carrier_id, rows_now, os.getpid())
    state = RUNNING if pids else ABSENT
    if state == ABSENT and retry_seconds > 0 and not injected:
        time.sleep(retry_seconds)
        rows_now, method_now = snapshot(timeout)
        if rows_now is None:
            return {"state": UNKNOWN, "method": method_now, "pids": []}
        pids = find(carrier_id, rows_now, os.getpid())
        state = RUNNING if pids else ABSENT
    return {"state": state, "method": method_now, "pids": pids}
