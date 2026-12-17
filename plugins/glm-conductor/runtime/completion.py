#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3 完成判定模块（完成门的判定本体）。

职责：
    把「一个 v3 任务能否结束」的全部判定从 hooks/stop_gate.py 下沉到
    运行时：对单个任务按序做四查加两放行，返回结构化判定记录，供
    Stop 守卫外壳（hooks/stop_gate.py）与生命周期 API 侧（CLI 的
    finish complete、主会话自检）共用同一套检查。本模块只做判定，
    不做任何进程或 stdin/stdout 操作：不读 stdin、不写 stdout、不写
    stderr——一切提示与决策输出归调用外壳。

判定序（按序，首败即返；首个失败决定返回值）：
      1. writer_guard：生效仓库根上 writer_guard.inspect——持有者是
         本任务放行（预约要到终态收尾才释放，完成门自身就是释放点）；
         被其他任务持有 → block 并逐字报出持有者 task_id 与
         workflow_run_id；没有持有者且 workflow_runs 非空 → block
         （missing writer reservation——已记账实施 run 的任务完成前
         必须仍持有守卫）；
      2. 实施中放行（不是一查，不进 COMPLETION_CHECKS）：
         recovery.last_run_after_validation 为 True（最后一次实施
         run 晚于最近一次验收）→ pass，不完成任务、不动状态与守卫。
         含义：实施工作流在后台运行，主会话必须能结束回合去等宿主
         的完成通知；工作流报告结果后由主会话验收（validate），守卫
         从下一查起重新生效。放行记录的 detail 里带 out_of_scope（可
         能为空的越界路径清单），由调用外壳决定如何提示（Stop 外壳
         stderr 一行警告；判定模块自身不写任何流）。
      3. ownership：实际改动路径（ownership.git_touched_files）全部
         落在任务 blocks 全节点 ownership scope 并集内
         （task.ownership_scopes + ownership.classify_paths）；越界
         路径逐条列出，并附参与比对的 blocks 节点 id；
      4. 无 run 拦截：workflow_runs 为空 → block（check 恒为
         "validation"，COMPLETION_CHECKS 仍是四查名，detail 为
         {"no_run": true}）——任务还没有任何实施 run，实施必须交给
         工作流（compile、CreateWorkflow、launch），「主会话不实施」
         由这一步获得机械保证；
      5. validation：validation.status == "passed" 且
         validation.change_id 等于当前 change_id.compute_change_id
         （相关改动文件集 = task.relevant_changed_files：ownership
         scope 并集 ∩ git 工作区实际改动，与记录侧同一派生与实现）；
      6. review：任务的 final_review 为 True 时——
           - review.verdict == "pending" 且 review.change_id 与现算
             一致 → pass（终审进行中：主会话已派出审查者、正等待其
             裁决，必须能结束回合去等结果）；change_id 不一致 →
             block（评审已过期——评审后相关文件又有变化）；
           - review.verdict == "ship" 且 change_id 新鲜 → 通过；
           - 其它（无记录 / fix-first / rethink）→ block（理由按裁决
             分叉：无记录 / 未知裁决用缺失模板，fix-first / rethink
             各用专模板——不再提示在未修复代码上重派审查者）；
         final_review 为 False 时跳过本步。
      全部通过 → task.complete（completed + 释放写者守卫 + journal
      task_finished 事件）→ allow。这是本模块唯一的写操作。

返回记录（evaluate 的返回 dict）：
      {"decision": DECISION_ALLOW / DECISION_PASS / DECISION_BLOCK,
       "check":    COMPLETION_CHECKS 之一或 None（block 以外为 None），
       "detail":   结构化字段 dict 或 None，
       "reason":   英文理由或 None（block 以外为 None）}
    allow：任务已被本函数就地完成；pass：放行但不完成（实施中，或
    终审进行中）；block：恰好一条最严重、可操作的英文理由。

错误口径：
    任务缺失（无 state.json）→ ValueError；state.json JSON 损坏 →
    ValueError（load_state 不静默）；change_id 求值 / ownership 匹配
    的结构性错误（ChangeIdError / OwnershipError，如非 git 仓库）原
    样上抛，由调用方裁决降级方式（Stop 外壳按任务隔离降级放行）。

依赖：
    runtime.state / runtime.change_id / runtime.task /
    runtime.ownership / runtime.writer_guard / runtime.recovery（实
    施中放行的共享判定）；仅 Python 3 标准库，3.7 兼容语法（注解引
    号形式）。
"""

from runtime import change_id, ownership, recovery, state, task, writer_guard

# —— 判定词汇 ——

# 判定三值：allow = 全部通过（任务已被本函数完成）；pass = 放行但不
# 完成（实施中，或终审进行中）；block = 拦截续跑
DECISION_ALLOW = "allow"
DECISION_PASS = "pass"
DECISION_BLOCK = "block"

# 四查词汇（按严重序排列；结果 check 字段的取值；实施中放行与终审
# 进行中放行不是一查，不进去）
COMPLETION_CHECKS = ("writer_guard", "ownership", "validation", "review")

# —— 英文理由模板（集中定义：block 理由 / ValueError 消息的唯一出
# —— 处；本模块不写任何流，全部模板只进入返回记录） ——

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

# 查 3 失败理由：ownership 越界（头行 / 逐路径行 / 未覆盖说明 / 处置脚注）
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

# 查 5 失败理由：验证缺失 / 过期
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

# 无 run 拦截理由（check 名复用 "validation"）：任务还没有任何实施
# run——实施必须交给工作流（compile、CreateWorkflow、launch）
NO_RUN_REASON_TEMPLATE = (
    "Completion blocked: task %s has no workflow run at all — "
    "nothing has been implemented through a workflow yet.\n"
    "Implementation must be delegated to a workflow, not done by "
    "the main session: compile the blocks (compile / CreateWorkflow), "
    "start the run (`launch %s <run_id>`); once it reports, record "
    "validation (`validate %s passed`) and request completion again.")

# 查 6 失败理由：终审未 ship——无裁决与其它未知裁决用缺失模板；
# fix-first / rethink 各用专模板（先修复 / 回分析，不再在未修复代
# 码上重派 glm-reviewer）；pending 与现算 change_id 不一致走下面的
# 过期分支（评审后相关文件又有变化，评审已过期）
REVIEW_MISSING_REASON_TEMPLATE = (
    "Completion blocked: task %s has final_review enabled but no "
    "ship review yet (review.verdict=%r).\n"
    "Dispatch glm-reviewer once for the final review and record "
    "the verdict (`review %s <reviewer> <verdict>`), then request "
    "completion.")

# 查 6 失败理由：fix-first 专模板——先写修复块走新工作流、重新验收，
# 再派新审查者（不再在未修复代码上重派 glm-reviewer）
FIX_FIRST_REASON_TEMPLATE = (
    "Completion blocked: the final review returned fix-first for "
    "task %s.\n"
    "Write the fix blocks and hand them to a new workflow, accept "
    "again, then dispatch a new glm-reviewer and record its verdict "
    "(`review %s <reviewer> <verdict>`).")

# 查 6 失败理由：rethink 专模板——回分析面重写块规格，再验收评审
RETHINK_REASON_TEMPLATE = (
    "Completion blocked: the final review returned rethink for "
    "task %s.\n"
    "Go back to analysis, write new block specs, hand them to a "
    "workflow, then accept and review again.")

REVIEW_STALE_REASON_TEMPLATE = (
    "Completion blocked: the review record is stale — "
    "task-relevant files changed again after the review "
    "(task %s).\n"
    "Re-review and record a fresh ship verdict, then request "
    "completion.")

# evaluate 的 ValueError 消息（任务缺失）
TASK_MISSING_MESSAGE_TEMPLATE = (
    "Task %s does not exist (no state.json); the completion gate "
    "cannot evaluate it")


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
    """查 3 失败理由：越界路径逐条列出，附参与比对的 blocks 节点 id。"""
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
    """查 5 失败理由（未通过分支）：点名当前 validation.status。"""
    return VALIDATION_MISSING_REASON_TEMPLATE % (task_id, status, task_id)


def _no_run_reason(task_id) -> str:
    """无 run 拦截理由：点名任务，给出工作流实施的操作路径（compile /
    CreateWorkflow / launch），并以 validate 收尾。"""
    return NO_RUN_REASON_TEMPLATE % (task_id, task_id, task_id)


def _validation_stale_reason(task_id, recorded, current) -> str:
    """查 5 失败理由（过期分支）：change_id 不一致，两侧都报。"""
    return VALIDATION_STALE_REASON_TEMPLATE % (
        task_id, _display_id(recorded), current, task_id)


def _review_missing_reason(task_id, verdict) -> str:
    """查 6 失败理由（无 ship 分支）：按裁决分叉——fix-first / rethink
    各用专模板（先修复 / 回分析，不再在未修复代码上重派审查者）；
    无裁决与其它未知裁决保持缺失模板（点名当前 verdict）。"""
    if verdict == "fix-first":
        return FIX_FIRST_REASON_TEMPLATE % (task_id, task_id)
    if verdict == "rethink":
        return RETHINK_REASON_TEMPLATE % task_id
    return REVIEW_MISSING_REASON_TEMPLATE % (task_id, verdict, task_id)


def _review_stale_reason(task_id) -> str:
    """查 6 失败理由（过期分支）：评审后相关文件又有变化（评审已过期）。"""
    return REVIEW_STALE_REASON_TEMPLATE % task_id


def _block(check, detail, reason) -> dict:
    """构造 block 判定记录（detail 为结构化字段 dict）。"""
    return {"decision": DECISION_BLOCK, "check": check, "detail": detail,
            "reason": reason}


def _pass(detail) -> dict:
    """构造 pass 判定记录（放行但不完成；detail 为结构化字段 dict）。"""
    return {"decision": DECISION_PASS, "check": None, "reason": None,
            "detail": detail}


# 全过判定记录（check / detail / reason 恒 None）
_ALLOW = {"decision": DECISION_ALLOW, "check": None, "detail": None,
          "reason": None}


# —— 判定本体（可导入入口） ——

def evaluate(repo_root, task_id) -> dict:
    """对单个 v3 任务按序做四查加两放行；全过就地完成任务并放行。

    参数与语义：
      - repo_root：任务账本根（.glm-conductor/tasks/<task-id>/ 所在根）；
      - 生效仓库根经 state.resolve_repository_root 解析（repository.root
        绑定优先，账本根回退），查 1 / 查 3 / change_id 求值全部在该根
        上进行；完成收尾（task.complete）恒在账本根；
      - 返回判定记录 dict（见模块 docstring「返回记录」）。

    错误：
      - 任务缺失（无 state.json）→ ValueError；
      - state.json JSON 损坏 → ValueError（load_state 不静默）；
      - change_id 求值 / ownership 匹配的结构性错误（ChangeIdError /
        OwnershipError，如非 git 仓库、非法 scope 模式）原样上抛，
        由调用方裁决降级方式（Stop 外壳按任务隔离降级放行）。

    四查全过 → runtime.task.complete（status=completed + 释放仓库
    写者守卫 + journal task_finished 事件）后返回 allow——这是本函
    数唯一的写操作；实施中放行（判定序第 2 步）返回 pass 且 detail
    为 {"in_flight": True, "last_run_id": ..., "out_of_scope": [...]}
    （可能为空的越界路径清单，提示归调用外壳）；终审进行中（查 6 的
    pending 分支）返回 pass 且 detail 为 {"review_pending": True,
    "reviewer": <review.reviewer>}；任何一查失败 → 返回 block（不落
    盘、不改状态、不动守卫）。
    """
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

    # 判定序第 2 步：实施中放行（不是一查，不进 COMPLETION_CHECKS）——
    # 实施工作流在后台运行，主会话必须能结束回合去等宿主的完成通
    # 知；不完成任务、不动状态与守卫（判定与 recovery.next_action
    # 共用 last_run_after_validation，两处口径一致）。放行记录的
    # detail 里带 out_of_scope（git 实际改动里 blocks ownership 并
    # 集之外的路径，可能为空）：本模块不写 stderr，提示归调用外壳
    touched = ownership.git_touched_files(effective_root)
    _owned_hits, out_of_scope = ownership.classify_paths(touched, scopes)
    if recovery.last_run_after_validation(st):
        last_run = _section(runs[-1]) if has_runs else {}
        return _pass({
            "in_flight": True,
            "last_run_id": last_run.get("run_id"),
            "out_of_scope": list(out_of_scope),
        })

    # 查 3：实际改动 ⊆ blocks ownership 并集（越界路径逐条点名）
    if out_of_scope:
        return _block(
            "ownership",
            {"out_of_scope": out_of_scope, "block_ids": block_ids},
            _ownership_reason(task_id, out_of_scope, block_ids))

    # 无 run 拦截（判定序第 4 步，check 名复用 "validation"）：
    # workflow_runs 为空 → 任务还没有任何实施 run，验收与终审都无从
    # 谈起——实施必须交给工作流（compile、CreateWorkflow、launch），
    # "主会话不实施"由这一步获得机械保证（COMPLETION_CHECKS 仍是四
    # 查名，不变）
    if not has_runs:
        return _block("validation", {"no_run": True},
                      _no_run_reason(task_id))

    # 查 5：验证通过且新鲜（change_id 与记录侧同一派生与实现：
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

    # 查 6：终审（final_review 为 False → 无独立终审义务，跳过）。
    # pending（终审进行中）且 change_id 与现算一致 → pass 放行等结
    # 果；pending 但 change_id 不一致 → 评审已过期，block；
    if st.get("final_review"):
        review = _section(st.get("review"))
        verdict = review.get("verdict")
        if verdict == "pending":
            if review.get("change_id") == current:
                return _pass({
                    "review_pending": True,
                    "reviewer": _display_id(review.get("reviewer")),
                })
            return _block(
                "review",
                {"verdict": verdict,
                 "recorded_change_id": review.get("change_id"),
                 "current_change_id": current},
                _review_stale_reason(task_id))
        if verdict != "ship":
            return _block(
                "review",
                {"verdict": verdict,
                 "recorded_change_id": review.get("change_id"),
                 "current_change_id": current},
                _review_missing_reason(task_id, verdict))
        if review.get("change_id") != current:
            return _block(
                "review",
                {"verdict": verdict,
                 "recorded_change_id": review.get("change_id"),
                 "current_change_id": current},
                _review_stale_reason(task_id))

    # 全过 → 收尾（completed + 释放守卫 + task_finished 事件）并放行
    task.complete(repo_root, task_id)
    return dict(_ALLOW)
