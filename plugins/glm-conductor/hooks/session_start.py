#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor SessionStart 钩子——纯本地恢复上下文注入。

职责：
    以 ZCode 插件钩子（hooks/hooks.json 声明，matcher
    "startup|resume|clear|compact"）挂在 SessionStart 事件上：新会话
    启动 / resume / compact / clear 时，查 runtime.recovery 的恢复发
    现（纯本地：state.json 只读）：每未完成任务一条事实条目（task_id
    / goal / status / 逐批事实 batches / validation_status /
    review_verdict / review_dispatch_state / fix_rounds /
    max_fix_rounds / policy 投影 / resume / cancel_requested / 下一步
    动作 next_action——由批次 / 验收 / 终审的事实派生，NEXT_ACTIONS
    恰十一值，每值一条可操作提示），并显式报告 corrupt /
    needs_migration / orphaned 三个发现桶。存在任何内容时把 resume
    context 文本（头部逐字 "GLM CONDUCTOR RESUME CONTEXT"）以
    additionalContext 注入新会话，使主会话无需依赖模型记忆即可续作
    ——连续性缺口的机械修复。

    无任何内容（无未完成任务、无 corrupt / needs_migration /
    orphaned）→ stdout 恒空（完全安静，零噪音）；有 → stdout 单行
    JSON hookSpecificOutput（hookEventName="SessionStart"，
    additionalContext=恢复文本；ZCode 对钩子 stdout 做 Zod 严格校验，
    只接受标准形态，绝不夹带多余顶层键）。

纯本地红线：
    本钩子不调模型、不联网、不执行 implementation、不消耗 quota、
    无 git subprocess——只调 recovery.build_recovery_summary /
    render_resume_context 两个本地读取面函数（timeoutMs 5000 内完成；
    两函数签名沿袭不变，恢复渲染细节归 runtime.recovery，本钩子只
    注入其渲染文本、不动调用形状）。
    git 操作不做：恢复建议里提示由模型后续执行。

stdin 纪律：
    SessionStart 事件输入（source matcher 值等）不消费——事件发生即
    工作。stdin 读取只做容错（空串 / 非法 JSON / 读取异常一律不影响
    流程，与既有钩子外壳的 read_payload 同口径）；最多读
    MAX_STDIN_BYTES（1 MiB）+ 1 字节，超出部分直接丢弃（M11：大载荷
    不拖垮钩子）。

会话见证：
    hooks.json 本条目 args 在脚本路径后追加 "${CLAUDE_SESSION_ID}"
    模板参数：宿主派发钩子进程时把该占位展开为当前会话 id；宿主未
    展开（老宿主 / 语义缺失）时脚本侧收到占位原文，作兜底跳过（见
    下）。main 读 sys.argv[1]（可能缺省 / 空串 / 占位原文）：仅当值
    形如 "sess_" 前缀 + 非空余量、且不含 "{"/"}" 占位残留时，把
    {"session_id": <id>, "updated_at": <UTC ISO>} 原子写
    <repo_root>/.glm-conductor/session-witness.json（经
    runtime.durable_io.atomic_write_json：每次调用唯一临时名 + os.
    replace，仍为单行 JSON 且 session_id 键在前——两个会话同时启动
    不再共抢一个固定临时名，M14）。
    该见证文件是 OS 载体唤醒命令取会话 id 的唯一可靠来源。fail-open
    同口径：任何异常 / 形态不符 → 跳过见证写、主流程恢复注入照常
    （绝不因见证写失败影响注入）。

fail-open 契约（与既有钩子外壳一致）：
    本钩子属恢复提示层，全路径 fail-open：任何内部异常（含 runtime
    模块不可用、stdin 异常）都不得阻塞会话启动——一律向 stderr 输出
    一行 "ENFORCEMENT DEGRADED: session_start failed: ..." 后 exit 0。

repo_root 口径：
    ZCODE_PROJECT_DIR 优先（ZCode 钩子进程注入），缺失回退当前工作
    目录——与 stop_gate 同口径。
"""

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# 接线插件根以复用 runtime.recovery（钩子脚本与 runtime/ 同插件，
# 与 stop_gate 一致）
PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT))

# —— 钩子预算与 stdin 上限（hooks.json SessionStart timeoutMs=5000 的
#    进程内镜像，不读文件；与 permission_request_workflow 同口径） ——
HOOK_TIMEOUT_MS = 5000.0
RESERVE_MS = 600.0
# stdin 字节上限（M11）：载荷再大也只读这么多，超出部分直接丢弃
MAX_STDIN_BYTES = 1024 * 1024

# 降级报文模板（fail-open 契约的 stderr 一行；ENFORCEMENT DEGRADED
# 前缀不变）
DEGRADED_FAILURE_MESSAGE_TEMPLATE = (
    "ENFORCEMENT DEGRADED: session_start failed: %r\n")

# 恢复上下文被预算截停的降级报文（M11：预算耗尽 → 跳过注入，stdout
# 恒空，fail-open 不阻塞会话启动）
BUDGET_EXHAUSTED_MESSAGE = (
    "ENFORCEMENT DEGRADED: session_start skipped the resume context: "
    "hook budget exhausted")


def warn_stderr(message):
    """向 stderr 写一行提示（M14：UTF-8 字节写，失败吞掉）。

    走 sys.stderr.buffer 显式 UTF-8 字节写：Windows 管道默认 locale 编
    码（如 cp936）对非 ASCII 报文可能编码失败——本钩子的降级报文带
    %r 异常原文，非 ASCII 的仓库路径在文本流上会再抛，把 fail-open 外
    壳本身打破（M14 的破口）。写入本身也容错——提示失败绝不能反过来
    让钩子崩溃。
    """
    text = message.rstrip("\n") + "\n"
    try:
        stream = getattr(sys.stderr, "buffer", None)
        if stream is not None:
            stream.write(text.encode("utf-8", "replace"))
            stream.flush()
        else:  # 防御：无 buffer（如被重载的文本流）时退回文本写
            sys.stderr.write(text)
    except Exception:
        pass


def repo_root():
    """返回被检查的仓库根：优先 ZCODE_PROJECT_DIR（ZCode 钩子进程注入），
    缺失时回退当前工作目录。"""
    return os.environ.get("ZCODE_PROJECT_DIR") or os.getcwd()


def read_stdin_tolerant():
    """容错读取 stdin 并返回已解码文本（内容不消费，仅为事件形态兼容）。

    SessionStart 的恢复决策只依赖本地任务状态，事件输入（含 source
    matcher 值）一律不解读；读取异常 / 非文本输入返回 ""，绝不因
    stdin 形态异常降级。M11 字节上限：最多读 MAX_STDIN_BYTES + 1 字节
    （载荷再大也不拖垮钩子），超出部分直接丢弃——本钩子不解读 stdin，
    截断无损语义。
    """
    try:
        stream = getattr(sys.stdin, "buffer", None)
        if stream is not None:
            return stream.read(MAX_STDIN_BYTES + 1).decode("utf-8",
                                                           "replace")
        return sys.stdin.read(MAX_STDIN_BYTES + 1)
    except Exception:
        return ""


def write_session_witness(raw_session_id):
    """argv[1] 会话见证写（fail-open：形态不符 / 任何
    异常都静默跳过，绝不影响主流程恢复注入）。

    仅当 raw_session_id 形如 "sess_" 前缀 + 非空余量、且不含 "{"/"}"
    占位残留（宿主未展开 "${CLAUDE_SESSION_ID}" 模板变量时脚本收到
    占位原文，兜底跳过）才写；载荷 {"session_id": <id>, "updated_at":
    <UTC ISO>} 经 runtime.durable_io.atomic_write_json 原子写
    <repo_root>/.glm-conductor/session-witness.json——目录不存在即
    建，唯一临时名 + os.replace（读者只见完整旧文或完整新文；两个
    会话同时启动各自拿唯一临时名，不再共抢固定临时名，M14）。任何异常吞掉返回：见证写是
    纯增量面，OS 载体唤醒命令的会话 id 来源，缺它只降级载体创建，
    与恢复注入零耦合。
    """
    try:
        raw = raw_session_id if isinstance(raw_session_id, str) else ""
        if not raw or raw == "sess_":
            return
        if "{" in raw or "}" in raw:
            return
        if not raw.startswith("sess_"):
            return
        witness_dir = Path(repo_root()) / ".glm-conductor"
        witness_dir.mkdir(parents=True, exist_ok=True)
        witness_path = witness_dir / "session-witness.json"
        payload = {
            "session_id": raw,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        # M14: runtime 只在函数内导入——唯一临时名 + os.replace 原子替换
        import runtime.durable_io
        runtime.durable_io.atomic_write_json(
            str(witness_path), payload, indent=None, sort_keys=False)
    except Exception:
        return


def main():
    """主流程：读 stdin（容错，不消费）→ 会话见证写（fail-open）→
    本地恢复发现 → 有内容即注入。

    - sys.argv[1] 为 hooks.json 追加的 "${CLAUDE_SESSION_ID}" 模板
      参数（宿主展开语义，未展开时占位原文）——仅作会话见证写，
      形态不符 / 异常静默跳过；
    - 恢复文本以 hookSpecificOutput 形态单行 JSON 注入；无 active
      任务 → 静默 exit 0（stdout 恒空）；
    - 任何异常由模块入口 fail-open 兜底（stderr 降级标记 + exit 0，
      绝不阻塞会话启动）。
    """
    # 共享单调截止期先行（M11）：5000 ms 宿主预算 − 600 ms 安全余量
    deadline = time.monotonic() + (HOOK_TIMEOUT_MS - RESERVE_MS) / 1000.0

    read_stdin_tolerant()

    # 会话见证写：argv[1] 形态合规才落盘；自吞异常，
    # 见证写失败绝不影响后续恢复注入
    raw_session_id = sys.argv[1] if len(sys.argv) > 1 else ""
    write_session_witness(raw_session_id)

    # import 放在函数内（模块顶部 sys.path 接线已就绪），
    # import 失败会被外层 fail-open 捕获
    from runtime import recovery

    if time.monotonic() >= deadline:
        # M11：预算耗尽 → 跳过恢复注入（stdout 恒空，stderr 一行降级
        # 报文，exit 0）——绝不因恢复面的耗时把会话启动拖过宿主硬杀
        warn_stderr(BUDGET_EXHAUSTED_MESSAGE)
        return 0

    text = recovery.render_resume_context(
        recovery.build_recovery_summary(repo_root()))
    if not text:
        return 0  # 无 active 任务 → 完全安静（零噪音）
    output = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": text,
        }
    }
    sys.stdout.write(json.dumps(output) + "\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # fail-open：恢复提示层降级可见，绝不阻塞启动
        warn_stderr(DEGRADED_FAILURE_MESSAGE_TEMPLATE % (exc,))
        sys.exit(0)
