#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3 Stop 完成守卫（hooks/hooks.json Stop 事件）。

职责：
    以 ZCode 插件钩子（hooks/hooks.json 声明）挂在 Stop 事件上，对
    触发域内的 v3 任务按序做四查加一放行，全部通过时执行
    runtime.task.complete（置 completed + 释放仓库写者守卫 + journal
    task_finished 事件）并放行；任一失败则以 stdout 单行 block JSON
    请求模型续跑，reason 为恰好一条最严重、可操作的英文理由。本钩子
    只是最后防线——同一套判定经 evaluate_completion(repo_root, task_id)
    暴露为可导入函数，生命周期 API 侧（主会话）可显式调用。

检查序（按序，首败即返）：
      1. writer_guard：生效仓库根上 runtime.writer_guard.inspect——
         持有者是本任务放行（预约要到终态收尾才释放，完成门自身就
         是释放点）；被其他任务持有 → 拦截并逐字报出持有者 task_id
         与 workflow_run_id；没有持有者且 workflow_runs 非空 → 拦截
         （missing writer reservation——已记账实施 run 的任务完成前
         必须仍持有守卫）；
      2. 实施中放行：recovery.last_run_after_validation 为 True（最
         后一次实施 run 晚于最近一次验收）→ 返回 allow，不完成任务、
         不动状态与守卫。含义：实施工作流在后台运行，主会话必须能
         结束回合去等宿主的完成通知；工作流报告结果后由主会话验收
         （validate），守卫从下一查起重新生效。没有这一分支，主会话
         提交工作流后永远无法结束回合。放行时若 git 实际改动里有
         blocks ownership 并集之外的越界路径，stderr 一行英文警告
         列出这些路径（只提示，不拦截——越界最终仍会在验收之后的
         所有权检查被拦下，那时任务已不再实施中）。
      3. ownership：实际改动路径（ownership.git_touched_files）全部
         落在任务 blocks 全节点 ownership scope 并集内
         （task.ownership_scopes + ownership.classify_paths）；越界路径
         逐条列出，并附参与比对的 blocks 节点 id；
      4. 无 run 拦截：workflow_runs 为空 → block，check 恒为
         "validation"（COMPLETION_CHECKS 仍是四查名），detail 为
         {"no_run": true}——任务还没有任何实施 run，实施必须交给
         工作流（compile、CreateWorkflow、launch），“主会话不实施”
         由这一步获得机械保证；
      5. validation：validation.status == "passed" 且
         validation.change_id 等于当前 change_id.compute_change_id
         （相关改动文件集 = task.relevant_changed_files：ownership
         scope 并集 ∩ git 工作区实际改动，与记录侧同一派生与
         实现——任何 owned 文件变化都会使既有记录过期）；
      6. 终审：任务的 final_review 为 True 时，review.verdict 必须为
         "ship" 且 review.change_id 等于当前 change_id；final_review
         为 False 时跳过本检查。
    fix-first / rethink 永不满足完成；验证 / 评审的新鲜度统一锚定任
    务级 change_id；无任何实施 run 的任务同样永不满足（第 4 步拦截）。

触发域：
    账本根 discover_tasks 的 active 桶中 status == "active" 的 v3
    任务。waiting_user 是有意的停止点，收尾不发生在本回合，一律放
    行；终态任务无可评估；无活跃 conductor 任务静默放行（普通会话
    零干预）。corrupt / orphaned 任务目录不参与拦截，仅 stderr 一行
    提示。

进程 I/O 外壳（沿袭，逐字不变）：
    读 Stop 事件 JSON（read_stop_event，容错）、stdout 单行决策 JSON
    （emit_block_json，block 之外零输出）、stderr 提示（warn_stderr，
    UTF-8 字节写）、账本根定位（ledger_root）、钩子自身崩溃的
    fail-open 兜底（__main__ 包装：任何异常 stderr 报
    "ENFORCEMENT DEGRADED: stop_gate failed: ..." 后 exit 0，绝不
    阻断会话）。求值期结构性错误（非 git 仓库 / git 故障的
    ChangeIdError、非法 scope 模式的 OwnershipError 等）按任务隔离
    降级：stderr 一行 "ENFORCEMENT DEGRADED: ..." 报告后放行该任务
    （基础设施故障不是完成证据，沿用 fail-open 契约；前缀与
    session_start 一致，兑现 troubleshooting 的既有降级报文契约）。
    _run_guard 遇到实施中放行时，stderr 一行英
    文提示（含任务 id、last_run_id）后放行，不输出 block JSON。

守卫总预算（有界截止期，沿袭不变）：
    git 观察整体受共享单调截止期约束：main() 启动即取 time.monotonic
    截止期 = 启动时刻 + 总预算 − 安全余量。总预算默认 =
    HOOK_STOP_TIMEOUT_MS（hooks.json Stop timeoutMs=5000 的进程内
    镜像，不读文件），GUARD_BUDGET_ENV_VAR 只能收紧——上限钳制在
    钩子预算内、非法值回退默认；安全余量（GUARD_SAFETY_MARGIN_
    SECONDS）承担进程启动 / stdin 读取 / stderr 报错 / 宿主杀停延迟，
    总额（含余量）≤ 5000。截止期经 change_id.set_git_deadline /
    ownership.set_git_deadline 注册进 runtime：单次 git 子进程超时 =
    min(GLM_CONDUCTOR_GIT_TIMEOUT 配置值, 剩余总预算)，env 调大绝不
    击穿宿主 5 秒硬杀；同回合内 ownership.begin_status_sharing 让
    同仓库根复用同一次 status 输出（3s+3s+3s 串行叠加禁止）。git
    挂起时单次超时先于宿主硬杀触发 → 结构性错误 → 按任务降级路径
    stderr 可见 ENFORCEMENT DEGRADED 报文后 exit 0（fail-open 保守、
    无界重试禁止）。evaluate_completion 被直接导入调用（主会话
    自检 / 生命周期 API 侧）时不注册截止期，git 超时行为与 CLI 侧
    一致（仅 env 配置值生效）。

v3 拆除面（本钩子不再存在这些概念）：
    v2.3 遗留任务迁移指引（state.is_legacy_state 及其迁移指引文案，
    随 v3 状态层退役）、waiting_quota 停泊态、
    route.assurance 保障路由块——相关分支与消息一并删除；journal
    终态事件统一为 runtime.task.complete 的 task_finished。

evaluate_completion(repo_root, task_id) 契约：
    repo_root 为任务账本根（.glm-conductor/tasks/<task-id>/ 所在根）；
    生效仓库根经 state.resolve_repository_root 解析（repository.root
    绑定优先，账本根回退）。返回判定记录 dict：
      {"decision": "allow" | "block",
       "check":    COMPLETION_CHECKS 之一或 None（allow 时），
       "detail":   结构化字段 dict 或 None，
       "reason":   英文理由或 None（allow 时）}
    四查全过时本函数就地执行 runtime.task.complete（判过即收尾）。
    任务缺失 → ValueError；实施中放行（第 2 步）返回 allow 且 detail
    为 {"in_flight": True, "last_run_id": <最后一次 run 的 run_id 或
    None>}，放行时若 git 实际改动里有越界路径，stderr 一行英文警告
    列出这些路径（只提示，不拦截）；无 run 拦截（第 4 步）返回 block
    且 check 为 "validation"、detail 为 {"no_run": true}；change_id
    求值 / ownership 匹配的结构性错误原样上抛（ChangeIdError /
    OwnershipError），由调用方裁决降级方式。
    钩子壳消费本函数：block → stdout 决策 JSON；实施中放行 → stderr
    一行提示；异常 → stderr 降级放行该任务。

依赖：
    仅 Python 3 标准库 + runtime.state / runtime.change_id /
    runtime.task / runtime.ownership / runtime.writer_guard /
    runtime.recovery（实施中放行的共享判定）；3.7 兼容语法（注解引
    号形式）。
"""

import json
import os
import sys
import time
from pathlib import Path

# 接线插件根以复用 runtime（钩子脚本与 runtime/ 同插件）
PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT))

# 四查词汇（按严重序排列；evaluate_completion 结果的 check 字段取值；
# 实施中放行不是一查，不进去）
COMPLETION_CHECKS = ("writer_guard", "ownership", "validation", "review")

# —— 守卫总预算（hooks.json Stop timeoutMs=5000 的进程内镜像；不改 hooks.json） ——
HOOK_STOP_TIMEOUT_MS = 5000.0
# 总预算覆盖环境变量：只能收紧（上限钳制在钩子预算内），非法值回退默认
GUARD_BUDGET_ENV_VAR = "GLM_CONDUCTOR_GUARD_BUDGET_MS"
# 进程启动 / stdin 读取 / stderr 报错 / 宿主杀停延迟的安全余量（秒）
GUARD_SAFETY_MARGIN_SECONDS = 0.6

# —— 模型可见报文模板（集中定义：值冻结逐字不变） ——
# block 理由 / ValueError 消息 / stderr 提示 / 降级报文正文的唯一出处；
# 本地定义（locally defined, not imported from runtime/messages.py）；
# ENFORCEMENT DEGRADED 前缀保持英文。

# 可空标识呈现（_display_id 兜底占位）
UNBOUND_ID_DISPLAY = "(unbound)"

# 查 1 失败理由：writer_guard 被其他任务持有
GUARD_REASON_TEMPLATE = (
    "Completion blocked: this repository's writer guard is held "
    "by another task (task %s).\n"
    "- Holder task_id: %s\n"
    "- Holder workflow_run_id: %s\n"
    "Wait for the holding task to wrap up (its terminal wrap-up "
    "releases the guard automatically), or have the operator "
    "verify the leftover record and release it for its holder "
    "task, then request completion of this task again.")

# 查 1 失败理由：已记账实施 run 而守卫预约缺失
RESERVATION_MISSING_REASON_TEMPLATE = (
    "Completion blocked: task %s has workflow runs recorded, but "
    "the repository writer guard reservation is missing "
    "(missing writer reservation — a task with recorded workflow "
    "runs must still hold this repository's writer guard until "
    "completion).\n"
    "- Task task_id: %s\n"
    "- Last workflow run_id: %s\n"
    "First check whether the guard record was cleared by mistake "
    "(`status <task_id>` shows the writer guard holder), restore "
    "the write reservation for this task (re-running `launch "
    "<task_id> <run_id>` acquires it), and then request completion.")

# 查 2 失败理由：ownership 越界（头行 / 逐路径行 / 未覆盖说明 / 处置脚注）
OWNERSHIP_REASON_HEADER_TEMPLATE = (
    "Completion blocked: the following actually changed paths are "
    "outside the ownership union of the task's blocks (task %s):")
OWNERSHIP_REASON_PATH_LINE_TEMPLATE = "- %s"
OWNERSHIP_REASON_UNCOVERED_TEMPLATE = (
    "The paths above are not covered by the ownership scope of "
    "any block (compared against: %s)")
OWNERSHIP_REASON_NO_SCOPE_NOTE = "the task declares no ownership"
OWNERSHIP_REASON_FOOTER = (
    "Add these paths to the ownership scopes of the owning blocks "
    "(a scope change invalidates existing validation, which must "
    "be re-recorded), or revert the out-of-scope changes and "
    "re-validate, then request completion.")

# 查 3 失败理由：验证缺失 / 过期
VALIDATION_MISSING_REASON_TEMPLATE = (
    "Completion blocked: task %s has no passed validation record "
    "yet (validation.status=%r).\n"
    "Complete the implementation workflow, then record a passed "
    "result (`validate %s passed`), and request completion again.")
VALIDATION_STALE_REASON_TEMPLATE = (
    "Completion blocked: the validation record is stale — "
    "task-relevant files changed again after validation "
    "(task %s).\n"
    "- Recorded change_id: %s\n"
    "- Current change_id: %s\n"
    "Re-record a passed validation (`validate %s passed`) and "
    "request completion again.")

# 无 run 拦截理由（检查序第 4 步，check 名复用 "validation"）：任务还
# 没有任何实施 run——实施必须交给工作流（compile、CreateWorkflow、
# launch），"主会话不实施"由此获得机械保证
NO_RUN_REASON_TEMPLATE = (
    "Completion blocked: task %s has no workflow run at all — "
    "nothing has been implemented through a workflow yet.\n"
    "Implementation must be delegated to a workflow, not done by "
    "the main session: compile the blocks (compile / CreateWorkflow), "
    "start the run (`launch %s <run_id>`); once it reports, record "
    "validation (`validate %s passed`) and request completion again.")

# 查 4 失败理由：终审缺失 / 过期
REVIEW_MISSING_REASON_TEMPLATE = (
    "Completion blocked: task %s has final_review enabled but no "
    "ship review yet (review.verdict=%r).\n"
    "Dispatch glm-reviewer once for the final review and record "
    "the verdict (`review %s <reviewer> <verdict>`), then request "
    "completion.")
REVIEW_STALE_REASON_TEMPLATE = (
    "Completion blocked: the review record is stale — "
    "task-relevant files changed again after the review "
    "(task %s).\n"
    "Re-review and record a fresh ship verdict, then request "
    "completion.")

# 实施中放行的 stderr 提示（含任务 id、last_run_id）
IN_FLIGHT_NOTE_TEMPLATE = (
    "GLM CONDUCTOR: task %s allows the turn to end — implementation "
    "workflow still running (last_run_id: %s); run validate once it "
    "reports")

# 实施中放行时的越界路径 stderr 警告（只提示，不拦截——越界最终仍
# 会在验收之后的所有权检查被拦下）
IN_FLIGHT_OUT_OF_SCOPE_WARNING_TEMPLATE = (
    "GLM CONDUCTOR: task %s allows the turn to end with"
    " out-of-scope paths (%s); ownership is enforced again at"
    " acceptance, after the implementation workflow reports")

# evaluate_completion 的 ValueError 消息（任务缺失）
TASK_MISSING_MESSAGE_TEMPLATE = (
    "Task %s does not exist (no state.json); the completion gate "
    "cannot evaluate it")

# _run_guard 的 stderr 提示（orphaned / corrupt）
ORPHANED_TASK_WARNING_TEMPLATE = (
    "GLM CONDUCTOR: task directory %s has no state.json "
    "(orphaned); completion gate skips it")
CORRUPT_TASK_WARNING_TEMPLATE = (
    "GLM CONDUCTOR: state.json of task %s is unreadable (%s); "
    "completion gate skips it")

# 降级报文（求值期按任务隔离降级 / 钩子自身崩溃 fail-open）
DEGRADED_TASK_SKIP_MESSAGE_TEMPLATE = (
    "ENFORCEMENT DEGRADED: the completion gate cannot evaluate "
    "task %s (%s); allowing the task for this round")
DEGRADED_CRASH_MESSAGE_TEMPLATE = (
    "ENFORCEMENT DEGRADED: stop_gate failed: %r")


def _git_observation_budget_seconds() -> float:
    """git 观察窗口（秒）= 守卫总预算 − 安全余量（下限 0）。

    总预算默认 = HOOK_STOP_TIMEOUT_MS；GUARD_BUDGET_ENV_VAR 可收紧
    （正数才生效、上限钳制在钩子预算内，非法值回退默认）。窗口自
    main() 启动时刻起算（time.monotonic 共享截止期），保证总额（含
    进程启动 / 读取 / 报错余量）不击穿 hooks.json Stop timeoutMs=5000。
    """
    budget_ms = HOOK_STOP_TIMEOUT_MS
    raw = os.environ.get(GUARD_BUDGET_ENV_VAR)
    if raw is not None and raw.strip() != "":
        try:
            value = float(raw)
        except ValueError:
            value = None
        if value is not None and value > 0:
            budget_ms = min(value, HOOK_STOP_TIMEOUT_MS)
    seconds = budget_ms / 1000.0 - GUARD_SAFETY_MARGIN_SECONDS
    return seconds if seconds > 0 else 0.0


# —— 进程 I/O 外壳（沿袭，逐字不变） ——

def ledger_root():
    """返回任务账本根：优先 ZCODE_PROJECT_DIR（ZCode 钩子进程注入），
    缺失时回退当前工作目录。

    语义沿袭：.glm-conductor/tasks 发现与 state / journal I/O
    恒在此根；git 求值根按任务 repository.root 绑定解析
    （state.resolve_repository_root，绑定优先、本根回退）。
    """
    return os.environ.get("ZCODE_PROJECT_DIR") or os.getcwd()


def read_stop_event():
    """读取并解析 stdin 的 Stop 事件输入，返回 dict（任何输入问题按 {} 处理）。

    输入为 Claude 兼容 JSON（含 session_id / stop_hook_active 等字段），
    可能为空串或非 JSON——不因输入问题降级，一律容错为空对象。
    本函数只读不写：stdout 是运行时严格校验的通道，不得污染。
    """
    try:
        raw = sys.stdin.read()
    except Exception:
        return {}
    if not raw or not raw.strip():
        return {}
    try:
        payload = json.loads(raw)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def warn_stderr(message):
    """向 stderr 写一行提示。

    走 sys.stderr.buffer 显式 UTF-8 字节写：Windows 管道默认 locale 编码
    对非 ASCII 报文可能编码失败（UnicodeEncodeError），那会把一次提示整个
    吞掉。写入本身也容错——提示失败绝不能反过来让钩子崩溃（fail-open）。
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


def emit_block_json(reason):
    """stdout 精确输出一行 block JSON（UTF-8；除此之外无任何输出）。

    reason 内的换行由 json.dumps 转义为 \\n，物理上仍是单行。走
    sys.stdout.buffer 显式 UTF-8 编码：避免 Windows 管道默认 locale
    编码对非 ASCII 报文编码失败（那会把一次有意 block 变成异常降级）。
    """
    line = json.dumps({"decision": "block", "reason": reason},
                      ensure_ascii=False)
    data = (line + "\n").encode("utf-8")
    stream = getattr(sys.stdout, "buffer", None)
    if stream is not None:
        stream.write(data)
        stream.flush()
    else:  # 防御：无 buffer（如被重载的文本流）时退回文本写
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


# —— 报文小助手 ——

def _section(value):
    """读取可能缺失的子块（缺失 / 非 dict → 空 dict，容忍形状异常）。"""
    return value if isinstance(value, dict) else {}


def _display_id(value):
    """报文里的可空标识呈现：非空 str 原样；其余 → "(unbound)"。"""
    if isinstance(value, str) and value != "":
        return value
    return UNBOUND_ID_DISPLAY


def _block_ids(task_state) -> "list[str]":
    """blocks 全节点的 id 列表（保持声明序、去重；形状异常容错跳过）。"""
    seen = []
    blocks = task_state.get("blocks")
    if not isinstance(blocks, list):
        return seen
    for node in blocks:
        if not isinstance(node, dict):
            continue
        node_id = node.get("id")
        if isinstance(node_id, str) and node_id != "" \
                and node_id not in seen:
            seen.append(node_id)
    return seen


# —— 四查的英文理由构造（恰好一条、可操作） ——

def _guard_reason(task_id, holder) -> str:
    """查 1 失败理由：点名持有者 task_id 与 workflow_run_id。"""
    return GUARD_REASON_TEMPLATE % (
        task_id, _display_id(holder.get("task_id")),
        _display_id(holder.get("workflow_run_id")))


def _reservation_missing_reason(task_id, workflow_run_id) -> str:
    """查 1 失败理由（已记账实施 run 而守卫缺失）：点名任务与末次 run id。

    workflow_runs 非空的任务完成前必须仍持有本仓库写者守卫；预约缺
    失说明生命周期不变式已破（记录被误清 / 损坏），绝不放行。
    """
    return RESERVATION_MISSING_REASON_TEMPLATE % (
        task_id, task_id, _display_id(workflow_run_id))


def _ownership_reason(task_id, out_of_scope, block_ids) -> str:
    """查 2 失败理由：越界路径逐条列出，附参与比对的 blocks 节点 id。"""
    lines = [OWNERSHIP_REASON_HEADER_TEMPLATE % task_id]
    for path in out_of_scope:
        lines.append(OWNERSHIP_REASON_PATH_LINE_TEMPLATE % path)
    lines.append(
        OWNERSHIP_REASON_UNCOVERED_TEMPLATE
        % (", ".join(block_ids) if block_ids
           else OWNERSHIP_REASON_NO_SCOPE_NOTE))
    lines.append(OWNERSHIP_REASON_FOOTER)
    return "\n".join(lines)


def _validation_missing_reason(task_id, status) -> str:
    """查 3 失败理由（未通过分支）：点名当前 validation.status。"""
    return VALIDATION_MISSING_REASON_TEMPLATE % (task_id, status, task_id)


def _no_run_reason(task_id) -> str:
    """无 run 拦截理由：点名任务，给出工作流实施的操作路径（compile /
    CreateWorkflow / launch），并以 validate 收尾。"""
    return NO_RUN_REASON_TEMPLATE % (task_id, task_id, task_id)


def _validation_stale_reason(task_id, recorded, current) -> str:
    """查 3 失败理由（过期分支）：change_id 不一致，两侧都报。"""
    return VALIDATION_STALE_REASON_TEMPLATE % (
        task_id, _display_id(recorded), current, task_id)


def _review_missing_reason(task_id, verdict) -> str:
    """查 4 失败理由（无 ship 分支）：final_review 任务必须有 ship 终审。"""
    return REVIEW_MISSING_REASON_TEMPLATE % (task_id, verdict, task_id)


def _review_stale_reason(task_id) -> str:
    """查 4 失败理由（过期分支）：评审后相关文件又有变化。"""
    return REVIEW_STALE_REASON_TEMPLATE % task_id


def _block(check, detail, reason) -> dict:
    """构造 block 判定记录（detail 为结构化字段 dict）。"""
    return {"decision": "block", "check": check, "detail": detail,
            "reason": reason}


_ALLOW = {"decision": "allow", "check": None, "detail": None, "reason": None}


# —— 四查求值（可导入入口） ——

def evaluate_completion(repo_root, task_id) -> dict:
    """对单个 v3 任务按序做四查加一放行；全过就地完成任务并放行。

    参数与语义：
      - repo_root：任务账本根（.glm-conductor/tasks/<task-id>/ 所在根）；
      - 生效仓库根经 state.resolve_repository_root 解析（repository.root
        绑定优先，账本根回退），查 1 / 查 2 / change_id 求值全部在该根上
        进行；完成收尾（task.complete）恒在账本根；
      - 返回判定记录 dict（见模块 docstring「evaluate_completion 契约」）。

    错误：
      - 任务缺失（无 state.json）→ ValueError；
      - state.json JSON 损坏 → ValueError（load_state 不静默）；
      - change_id 求值 / ownership 匹配的结构性错误（ChangeIdError /
        OwnershipError，如非 git 仓库、非法 scope 模式）原样上抛，
        由调用方裁决降级方式（钩子壳按任务隔离降级放行）。

    四查全过 → runtime.task.complete（status=completed + 释放仓库
    写者守卫 + journal task_finished 事件）后返回 allow；实施中放行
    （第 2 步）返回 allow 且 detail 为 {"in_flight": True,
    "last_run_id": ...}，不完成任务、不动状态与守卫；任何一查失败
    → 返回 block（不落盘、不改状态、不动守卫）。
    """
    from runtime import change_id, ownership, recovery, state, task, writer_guard

    st = state.load_state(repo_root, task_id)
    if st is None:
        raise ValueError(TASK_MISSING_MESSAGE_TEMPLATE % task_id)

    effective_root = state.resolve_repository_root(st, repo_root)
    block_ids = _block_ids(st)
    scopes = task.ownership_scopes(st)

    # 查 1：无活跃写 workflow（持有者是自己放行——完成门就是释放点）；
    # workflow_runs 非空的任务在守卫缺失时同样拦截（missing writer
    # reservation——完成前必须仍持有守卫；无 run 记账放行）
    holder = writer_guard.inspect(effective_root)
    if holder is not None and holder.get("task_id") != task_id:
        return _block(
            "writer_guard",
            {"holder_task_id": holder.get("task_id"),
             "holder_workflow_run_id": holder.get("workflow_run_id")},
            _guard_reason(task_id, holder))
    runs = st.get("workflow_runs")
    has_runs = isinstance(runs, list) and bool(runs)
    if holder is None and has_runs:
        last_run = _section(runs[-1])
        last_run_id = last_run.get("run_id")
        return _block(
            "writer_guard",
            {"missing_writer_reservation": True,
             "workflow_run_id": last_run_id},
            _reservation_missing_reason(task_id, last_run_id))

    # 第 2 步：实施中放行（不是一查，不进 COMPLETION_CHECKS）——
    # 实施工作流在后台运行，主会话必须能结束回合去等宿主的完成通
    # 知；不完成任务、不动状态与守卫（判定与 recovery.next_action
    # 共用 last_run_after_validation，两处口径一致）。放行前先做越
    # 界观察：git 实际改动里有 blocks ownership 并集之外的路径时，
    # stderr 一行英文警告列出（只提示，不拦截——越界最终仍会在验收
    # 之后的所有权检查被拦下，那时任务已不再实施中）
    touched = ownership.git_touched_files(effective_root)
    _owned_hits, out_of_scope = ownership.classify_paths(touched, scopes)
    if recovery.last_run_after_validation(st):
        if out_of_scope:
            warn_stderr(
                IN_FLIGHT_OUT_OF_SCOPE_WARNING_TEMPLATE
                % (task_id, ", ".join(out_of_scope)))
        last_run = _section(runs[-1]) if has_runs else {}
        return {
            "decision": "allow",
            "check": None,
            "reason": None,
            "detail": {"in_flight": True,
                       "last_run_id": last_run.get("run_id")},
        }

    # 查 2：实际改动 ⊆ blocks ownership 并集（越界路径逐条点名）
    if out_of_scope:
        return _block(
            "ownership",
            {"out_of_scope": out_of_scope, "block_ids": block_ids},
            _ownership_reason(task_id, out_of_scope, block_ids))

    # 无 run 拦截（检查序第 4 步，check 名复用 "validation"）：
    # workflow_runs 为空 → 任务还没有任何实施 run，验收与终审都无从
    # 谈起——实施必须交给工作流（compile、CreateWorkflow、launch），
    # "主会话不实施"由这一步获得机械保证（COMPLETION_CHECKS 仍是四
    # 查名，不变）
    if not has_runs:
        return _block("validation", {"no_run": True},
                      _no_run_reason(task_id))

    # 查 3：验证通过且新鲜（change_id 与记录侧同一派生与实现：
    # 同调 task.relevant_changed_files——scope 并集 ∩ git 实际改动）
    current = change_id.compute_change_id(
        effective_root, task.relevant_changed_files(st, effective_root))
    validation = _section(st.get("validation"))
    if validation.get("status") != "passed":
        return _block(
            "validation",
            {"status": validation.get("status"),
             "recorded_change_id": validation.get("change_id"),
             "current_change_id": current},
            _validation_missing_reason(task_id, validation.get("status")))
    recorded = validation.get("change_id")
    if recorded != current:
        return _block(
            "validation",
            {"status": validation.get("status"),
             "recorded_change_id": recorded,
             "current_change_id": current},
            _validation_stale_reason(task_id, recorded, current))

    # 查 4：终审（final_review 为 False → 无独立终审义务，跳过）
    if st.get("final_review"):
        review = _section(st.get("review"))
        if review.get("verdict") != "ship":
            return _block(
                "review",
                {"verdict": review.get("verdict"),
                 "recorded_change_id": review.get("change_id"),
                 "current_change_id": current},
                _review_missing_reason(task_id, review.get("verdict")))
        if review.get("change_id") != current:
            return _block(
                "review",
                {"verdict": review.get("verdict"),
                 "recorded_change_id": review.get("change_id"),
                 "current_change_id": current},
                _review_stale_reason(task_id))

    # 全过 → 收尾（completed + 释放守卫 + task_finished 事件）并放行
    task.complete(repo_root, task_id)
    return dict(_ALLOW)


# —— Stop 钩子主流程（外壳薄包装） ——

def main():
    """v3 完成守卫主流程（进程入口；四查本体见 _run_guard）。

    返回值恒为 0（block 是 stdout JSON 决策，不用退出码 2）；除 block
    的单行 JSON 外不向 stdout 写任何内容，一切提示只走 stderr。
    守卫启动（main 进入）即建共享单调截止期（模块 docstring「守卫总
    预算」）并注册进 runtime——change_id / ownership 的单次 git 子
    进程超时被钳制在剩余总预算内（env 调大不击穿钩子预算），同回合
    开启 status 观测共享；finally 恒注销，进程内不残留全局状态。
    """
    deadline = time.monotonic() + _git_observation_budget_seconds()
    # runtime 模块在函数内 import：其上的 sys.path 接线已就绪，
    # import 失败会被外层 fail-open 捕获
    from runtime import change_id, ownership
    change_id.set_git_deadline(deadline)
    ownership.set_git_deadline(deadline)
    ownership.begin_status_sharing()
    try:
        return _run_guard()
    finally:
        change_id.clear_git_deadline()
        ownership.clear_git_deadline()
        ownership.end_status_sharing()


def _run_guard():
    """四查守卫本体（main 已注册截止期与 status 共享）。

    stop_hook_active=true（续行循环中的 Stop）照常校验（载荷不参与
    分支决策，保留解析以备扩展）。触发域见模块 docstring：仅对
    status == "active" 的 v3 任务四查；第一个 block 即输出并返回
    （恰好一条理由），实施中放行的任务 stderr 一行提示后放行（不出
    block JSON），全绿任务已随 evaluate_completion 就地完成。
    """
    from runtime import state

    # 1) 读 stdin（容错）
    read_stop_event()

    # 2) 账本根与任务发现（discover_tasks 四分类）
    ledger = ledger_root()
    discovery = state.discover_tasks(ledger)

    # 3) 非拦截桶仅 stderr 一行提示（corrupt / orphaned 不参与判定；
    #    先于无任务早退——损坏 / 孤儿目录也要可见）
    for name, _reason in discovery["orphaned"]:
        warn_stderr(ORPHANED_TASK_WARNING_TEMPLATE % name)
    for name, reason in discovery["corrupt"]:
        warn_stderr(CORRUPT_TASK_WARNING_TEMPLATE % (name, reason))

    active = [name for name, _status in discovery["active"]]
    if not active:
        return 0  # 无活跃 conductor 任务 → 静默放行（普通会话零干预）

    # 4) 逐任务筛选求值域（目录名排序，确定性）：waiting_user 是有
    #    意的停止点，放行（收尾不发生在本回合）；仅 status ==
    #    "active" 的任务进入四查
    gated = []
    for name in sorted(active):
        try:
            st = state.load_state(ledger, name)
        except (ValueError, OSError) as exc:
            warn_stderr(CORRUPT_TASK_WARNING_TEMPLATE % (name, exc))
            continue
        if st is None:
            continue
        if st.get("status") != "active":
            continue  # waiting_user：有意停止点，放行
        gated.append(name)

    # 5) 四查逐任务求值：首个 block 即 stdout 决策 JSON（恰好一条
    #    英文理由）；实施中放行 → stderr 一行提示（含任务 id 与
    #    last_run_id）后放行该任务，不输出 block JSON；求值结构性错
    #    误（非 git 仓库等）按任务隔离降级放行（stderr 一行
    #    ENFORCEMENT DEGRADED 报告，沿用 fail-open 契约；git 挂起时
    #    该报文由 min(env, 剩余总预算) 的单次超时先于宿主硬杀触发，
    #    降级可见）
    for name in gated:
        try:
            result = evaluate_completion(ledger, name)
        except Exception as exc:
            warn_stderr(DEGRADED_TASK_SKIP_MESSAGE_TEMPLATE % (name, exc))
            continue
        if result["decision"] == "block":
            emit_block_json(result["reason"])
            return 0
        detail = result.get("detail")
        if isinstance(detail, dict) and detail.get("in_flight"):
            warn_stderr(
                IN_FLIGHT_NOTE_TEMPLATE
                % (name, _display_id(detail.get("last_run_id"))))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # fail-open：钩子自身崩溃绝不阻断会话
        warn_stderr(DEGRADED_CRASH_MESSAGE_TEMPLATE % (exc,))
        sys.exit(0)
