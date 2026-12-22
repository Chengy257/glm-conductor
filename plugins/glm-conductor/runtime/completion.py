#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3.2 完成判定模块（完成门的判定本体）。

职责：
    把「一个 v3.2 任务能否结束」的全部判定放在运行时：对单个任务按序做
    六查、延续性 hold 与两放行，返回结构化判定记录，供 Stop 守卫外壳
    （hooks/stop_gate.py）与生命周期 API 侧（CLI 的 finish complete、
    主会话自检）共用同一套检查。本模块只做判定，不做任何进程或
    stdin/stdout 操作：不读 stdin、不写 stdout、不写 stderr——一切提
    示与决策输出归调用外壳。

判定序（按序，首败即返；首个失败决定返回值）：
      0. 任务缺失（无 state.json）→ ValueError（load_state 不静默）；
         status ∈ TERMINAL_STATUSES → allow（已结束，什么都不做）。
      1. writer_guard：生效仓库根上 writer_guard.inspect——持有者是别的
         task_id → block {holder_task_id}。
      观测（整个判定只做这一次）：observed = delivery.observe(root,
      base_head=repository.start_head)；report = ownership.scope_report
      (observed["facts"], task.ownership_scopes(st),
      repository.dirty_at_start)。DeliveryError / OwnershipError 原样上
      抛（结构性错误，钩子按任务降级）。
      2. cancel：cancel 块非空且 confirmed_at 为 None → 在途批次非空 →
         block {batches, run_ids}；有已预约未提交或 submit == unknown 的
         批次 → block {batches}；否则 → block {}。
      3. writer_guard（missing writer reservation 分支，排序在 cancel
         之后——取消中的任务不被告知重新拿预约）：没有持有者且任务仍
         持有活预约批次（task.live_reservation_batches 非空）→ block
         {missing_writer_reservation, batches}（任务仍持有预约才能完成，
         先核实并恢复预约）。
      4. submit（无状态事实）：有 run 的 state == "unknown" → block
         {batches, run_ids, unknown_run: true}（没有证据不得推定为成功 /
         终结）。
      5. 在途放行（不是一查，不进 COMPLETION_CHECKS）：先问延续性
         （_continuity）：自动续跑任务有活干而计时器没武装
         好（unarmed / expired / 载体进程不在）→ block continuity
         （hold；detail 恰 {timer, carrier_id, reason} 三键）；评估不
         出（配置坏 / 文件读不出）→ 绝不拦。task.in_flight_batches 非
         空 → pass 不完成任务；detail 带批次号 / run_id（按批次序）与
         out_of_scope（可能为空的越界路径清单），自动续跑任务再带
         continuity 键（{state, reason, liveness}；手动档 off / 终态
         not_applicable 不带），提示归调用外壳。
      5. submit：已预约未提交的批次 → block {batches}；submit == "unknown"
         的批次 → block {batches, unknown: true}（先核实再处置，不重派）。
      6. ownership：scope_report 的 out_of_scope 桶非空 → block
         {out_of_scope, block_ids}。
      7. 无 run 拦截：没有任何带 run 的批次 → block（check 恒为
         "validation"，detail 为 {"no_run": true}）——实施必须交给工作流
         （compile → reserve → 提交 → launch），「主会话不实施」由这一
         步获得机械保证。
      8. validation：无记录或 status != "passed" → block {status}；有带
         run 的批次号不在 validation.batches 里 → block {uncovered_
         batches}；delivery.compare(observed, validation.delivery) 为假
         → block {stale: true}。
      9. review（policy.final_review 为真时）：无记录 → block（点名缺
         失）；pending 且 dispatch.state == "interrupted" → block
         {pending_interrupted: true}——重录 `review <task> <reviewer>
         pending --dispatch <agent id>` 把中断的终审放回在途（终审在
         途时回合可结束）；pending → 交付一致 → 先问延续性
         （同第 5 步的 hold，block continuity 可拦）→ pass 放行等结果
         （detail {review_pending, reviewer}，自动续跑任务再带
         continuity 键），不一致 → block {verdict, stale: true}；
         fix-first / rethink → block（各自专模板）；ship 且交付一致 →
         通过，不一致 → block {verdict, stale: true}；final_review 为
         False 时跳过本步。
      全部通过 → task.complete（completed + 释放写者守卫 + journal
      task_finished 事件）→ allow。这是本模块唯一的写操作。

返回记录（evaluate 的返回 dict）：
      {"decision": DECISION_ALLOW / DECISION_PASS / DECISION_BLOCK,
       "check":    COMPLETION_CHECKS 之一或 None（block 以外为 None），
       "detail":   结构化字段 dict 或 None，
       "reason":   英文理由或 None（block 以外为 None）}
    allow：任务已结束或已被本函数就地完成；pass：放行但不完成（实施
    中，或终审进行中）；block：恰好一条最严重、可操作的英文理由。

错误口径：
    任务缺失（无 state.json）→ ValueError；state.json JSON 损坏 →
    ValueError（load_state 不静默）；交付观测的结构性错误
    （DeliveryError，如非 git 仓库）与 ownership 匹配的结构性错误
    （OwnershipError，如非法 scope 模式）原样上抛，由调用方裁决降级方
    式（Stop 外壳按任务隔离降级放行）。

依赖：
    runtime.state / runtime.delivery / runtime.task /
    runtime.ownership / runtime.writer_guard / runtime.continuity（延
    续性判定面，函数内 import）；仅 Python 3 标准库，3.7 兼容语法（注
    解引号形式）。
"""

from runtime import delivery, ownership, state, task, writer_guard

# —— 判定词汇 ——

# 判定三值：allow = 全部通过（任务已结束或已被本函数完成）；pass = 放行
# 但不完成（实施中，或终审进行中）；block = 拦截续跑
DECISION_ALLOW = "allow"
DECISION_PASS = "pass"
DECISION_BLOCK = "block"

# 判定词汇（按严重序排列；结果 check 字段的取值；在途放行与终审进行
# 中放行不是一查，不进去；continuity 是两个放行之前的延续性 hold，
# check 名一样进本词汇表并排在末位）
COMPLETION_CHECKS = ("writer_guard", "cancel", "submit", "ownership",
                     "validation", "review", "continuity")

# —— 英文理由模板（集中定义：block 理由 / ValueError 消息的唯一出
# —— 处；本模块不写任何流，全部模板只进返回记录） ——

# 查 1 失败理由：writer_guard 被其他任务持有（守卫记录恰三键，持有者
# 身份恰为 task_id）
GUARD_REASON_TEMPLATE = (
    "Completion blocked: this repository's writer guard is held "
    "by another task.\n"
    "- Holder task_id: %s\n"
    "Wait for the holding task to wrap up (its terminal wrap-up "
    "releases the guard automatically), or have the operator "
    "verify the leftover record and release it for its holder "
    "task, then request completion of this task again. "
    "If the holding task has already ended, the next reserve for "
    "this repository clears its leftover record automatically.")

# 查 3 失败理由：任务仍持有活预约批次而守卫预约缺失（missing writer
# reservation——任务仍持有预约才能完成；先核实并恢复预约）
RESERVATION_MISSING_REASON_TEMPLATE = (
    "Completion blocked: task %s still holds live batch reservations "
    "on this repository but the repository writer guard reservation "
    "is missing (missing writer reservation — a task must still hold "
    "this repository's writer guard while it holds live batch "
    "reservations; verify and restore the reservation first).\n"
    "- Batches holding live reservations: %s\n"
    "Check whether the guard record was cleared by mistake "
    "(`status %s` shows the writer guard holder), restore the write "
    "reservation for this task (re-running `reserve %s --batch <k>` "
    "acquires it), and then request completion again.")

# 查 2 失败理由：取消请求已登记未确认且仍有在途批次（完整操作路径：
# 宿主停 run → result 登记 → finish cancel）
CANCEL_IN_FLIGHT_REASON_TEMPLATE = (
    "Completion blocked: task %s has a pending (unconfirmed) cancel "
    "request while runs are still in flight.\n"
    "- Batches in flight: %s\n"
    "- Runs in flight: %s\n"
    "Stop the runs on the host side (TaskStop), then register the "
    "terminal fact per batch: `result %s --batch <k> --run <id> "
    "--state stopped --stop-reason model --source host_observed`; "
    "once no "
    "batch is in flight, run `finish %s cancel`.")

# 查 2 失败理由：取消请求已登记未确认，且有已预约未提交或提交结果未
# 知的批次（两类批次各给一句处置指引；未知提交先核实、绝不重派）
CANCEL_PENDING_SUBMIT_REASON_TEMPLATE = (
    "Completion blocked: task %s has a pending (unconfirmed) cancel "
    "request with batches still reserved-not-submitted or with an "
    "unknown submission outcome.\n"
    "- Batches: %s\n"
    "- Reserved but never submitted: release each one explicitly "
    "(`reserve %s --batch <k> --release`).\n"
    "- Unknown submission outcome: verify on the host first - bind "
    "the run you find (`launch %s <run_id> --batch <k>`), or release "
    "only after confirming no run was started; never re-dispatch.\n"
    "Then run `finish %s cancel`.")

# 查 2 失败理由：取消请求已登记未确认且无在途 / 预约 / 未知提交批次
# （直接给收尾指令）
CANCEL_REASON_TEMPLATE = (
    "Completion blocked: task %s has a pending (unconfirmed) cancel "
    "request.\n"
    "Run `finish %s cancel` to confirm the cancellation and release "
    "the writer guard.")

# 查 4 失败理由：有 run 没有任何状态事实（state == "unknown"）——没有
# 证据不得推定为成功 / 终结；先核实再登记，不重派
UNKNOWN_RUN_REASON_TEMPLATE = (
    "Completion blocked: task %s has bound runs with no state facts "
    "(run.state=\"unknown\") — every bound run needs a verified state "
    "before completion.\n"
    "- Batches: %s\n"
    "- Runs: %s\n"
    "Verify each run with GetWorkflowRun / ListWorkflowRuns, then "
    "register the fact per batch: `result %s --batch <k> --run <id> "
    "--state <s> --source host_observed`; do not redispatch the "
    "workflow.")

# 查 5 失败理由：已预约未提交——提交脚本并 launch 绑定，或显式释放
SUBMIT_NOT_SUBMITTED_REASON_TEMPLATE = (
    "Completion blocked: task %s has reserved batches that were not "
    "submitted yet.\n"
    "%s"
    "Submit each batch's script and bind its run (`launch %s <run_id> "
    "--batch <k>`), or release the reservation instead (`reserve %s "
    "--batch <k> --release`), then request completion again.")

# 查 5 失败理由：提交结果未知——先用宿主查询核实，有 run 就绑定，确认
# 没有才释放，绝不重派
SUBMIT_UNKNOWN_REASON_TEMPLATE = (
    "Completion blocked: task %s has batches whose submission outcome "
    "is unknown.\n"
    "- Batches: %s\n"
    "Verify with ListWorkflowRuns / GetWorkflowRun first: if a run "
    "exists, bind it (`launch %s <run_id> --batch <k>`); release the "
    "reservation only after confirming no run exists (`reserve %s "
    "--batch <k> --release`); do not redispatch the workflow.")

# 查 6 失败理由：ownership 越界（头行 / 逐路径行 / 未覆盖说明 / 处置脚注）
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

# 无 run 拦截理由（check 名复用 "validation"）：任务还没有任何实施
# run——实施必须交给工作流（compile → reserve → 提交 → launch）
NO_RUN_REASON_TEMPLATE = (
    "Completion blocked: task %s has no workflow run at all — "
    "nothing has been implemented through a workflow yet.\n"
    "Implementation must be delegated to a workflow, not done by "
    "the main session: compile the blocks (`compile`), reserve the "
    "batch (`reserve %s --batch <k>`), submit the script, then bind "
    "the run (`launch %s <run_id> --batch <k>`); once the run "
    "reports, record validation (`validate %s passed`) and request "
    "completion again.")

# 查 8 失败理由：验收缺失 / 未通过（点名当前 validation.status）
VALIDATION_MISSING_REASON_TEMPLATE = (
    "Completion blocked: task %s has no passed validation record "
    "yet (validation.status=%r).\n"
    "Complete the implementation workflow, then record a passed "
    "result (`validate %s passed`), and request completion again.")

# 查 8 失败理由：验收未通过且块结果里确有未成功块（逐块点名
# status / gate，理由模板补上对应的操作说明——修复工作流 → 重验收）
VALIDATION_BLOCKS_NOT_PASSED_REASON_TEMPLATE = (
    "Completion blocked: task %s has no passed validation record "
    "and these blocks did not succeed:\n"
    "%s\n"
    "Hand the failing blocks to a fix workflow (`compile <blocks>"
    " --task %s --kind fix`), let it run and report, then "
    "re-validate (`validate %s passed`) and request completion "
    "again.")

# 查 8 失败理由：验收未覆盖新批次（点名批次）
VALIDATION_UNCOVERED_REASON_TEMPLATE = (
    "Completion blocked: the validation record does not cover every "
    "batch that has a bound run (task %s).\n"
    "- Batches with a run but not in validation.batches: %s\n"
    "Re-record a passed validation (`validate %s passed`) covering "
    "these batches, and request completion again.")

# 查 8 失败理由：验收后交付又变了（Git 交付身份清单相等口径）
VALIDATION_STALE_REASON_TEMPLATE = (
    "Completion blocked: the validation record is stale — the "
    "delivery changed after validation (task %s).\n"
    "Re-record a passed validation (`validate %s passed`) and "
    "request completion again.")

# 查 9 失败理由：终审未 ship——无记录与未知裁决用缺失模板；
# fix-first / rethink 各用专模板（先修复 / 回分析，不在未修复代码上
# 重派 glm-reviewer）；pending 被中断与过期走下面两个专模板
REVIEW_MISSING_REASON_TEMPLATE = (
    "Completion blocked: task %s has final_review enabled but no "
    "ship review yet (review.verdict=%r).\n"
    "Dispatch glm-reviewer once for the final review and record "
    "the verdict (`review %s <reviewer> <verdict>`), then request "
    "completion.")

# 查 9 失败理由：pending 被中断——先续接审查者或读其转录，找到裁决
# 就登记一次，确无裁决才重派；重录 `pending --dispatch <agent id>`
# 把中断的终审放回在途（终审在途时回合可结束）
REVIEW_PENDING_INTERRUPTED_REASON_TEMPLATE = (
    "Completion blocked: the final review of task %s is pending but "
    "its dispatch was interrupted.\n"
    "Continue the reviewer with SendMessage or read its transcript "
    "to recover the verdict; record it once if found (`review %s "
    "<reviewer> <verdict>`); redispatch only after confirming no "
    "verdict exists. Once the reviewer runs again, record `review %s "
    "<reviewer> pending --dispatch <agent id>` - the turn may then end "
    "while it works.")

# 查 9 失败理由：fix-first 专模板——先写修复块走新工作流、重新验收，
# 再派新审查者（不在未修复代码上重派 glm-reviewer）
FIX_FIRST_REASON_TEMPLATE = (
    "Completion blocked: the final review returned fix-first for "
    "task %s.\n"
    "Write the fix blocks and hand them to a new workflow, accept "
    "again, then dispatch a new glm-reviewer and record its verdict "
    "(`review %s <reviewer> <verdict>`).")

# 查 9 失败理由：rethink 专模板——回分析面重写块规格，再验收评审
RETHINK_REASON_TEMPLATE = (
    "Completion blocked: the final review returned rethink for "
    "task %s.\n"
    "Go back to analysis, write new block specs, hand them to a "
    "workflow, then accept and review again.")

# 查 9 失败理由：评审后交付又变了（重新验收、重新终审；pending 与
# ship 共用同一模板）
REVIEW_STALE_REASON_TEMPLATE = (
    "Completion blocked: the review record is stale — the delivery "
    "changed after the review (task %s).\n"
    "Re-record a passed validation (`validate %s passed`) and the "
    "final review (`review %s <reviewer> <verdict>`), then request "
    "completion again.")

# 放行前延续性 hold 的理由（check 名 "continuity"）：自动续跑任务有活
# 干而计时器没武装好——配额一停任务就搁浅；理由给 wake → rearm 的完整
# 重武装路径（rearm.action == "none" 时如实说明无计时器可武装）
CONTINUITY_REASON_TEMPLATE = (
    "Completion blocked: task %s has work outstanding and no resume "
    "timer is armed - a quota stop would leave the task stranded.\n"
    "- Timer: %s\n"
    "Run `wake %s` (read-only); when its `rearm.action` is `background`, "
    "start `rearm.command` with Bash in background mode and register it "
    "(`wake %s --armed <rearm.carrier_id> --wake-at <rearm.wake_at>`), "
    "then end the turn again. When `rearm.action` is `none`, its "
    "`reason` says why no timer can be armed: nothing to arm.")

# 载体进程不在时的附加说明：宿主进程表不显示命令行 → 核实无从做起，
# 出路是配置键 verify_carrier（doctor 的 timer_probe 检查会指出来）
CARRIER_TABLE_NOTE = (
    " If `conductor doctor` reports that this host's process table does"
    " not show command lines, set `verify_carrier` to `false`: the timer"
    " is then not checked.")

# evaluate 的 ValueError 消息（任务缺失）
TASK_MISSING_MESSAGE_TEMPLATE = (
    "Task %s does not exist (no state.json); the completion gate "
    "cannot evaluate it")


# —— 报文小助手 ——

def _section(value):
    """读取可能缺失的子块（缺失 / 非 dict → 空 dict，容忍形状异常）。"""
    return value if isinstance(value, dict) else {}


def _batches_of(st) -> "list[dict]":
    """容错读批次数组（缺失 / 非 list → 空列表；条目非 dict 跳过）。"""
    batches = st.get("batches")
    if not isinstance(batches, list):
        return []
    return [batch for batch in batches if isinstance(batch, dict)]


def _run_of(batch):
    """容错读批次 run 事实（缺键 / 形状异常 → None）。"""
    run = batch.get("run")
    return run if isinstance(run, dict) else None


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


def _numbers(batch_list) -> "list[int]":
    """批次 dict 列表 → 批号列表（保持盘上顺序）。"""
    return [batch.get("batch") for batch in batch_list]


def _run_ids(batch_list) -> "list[str]":
    """批次 dict 列表 → run_id 列表（保持盘上批次序；无 run 跳过）。"""
    ids = []
    for batch in batch_list:
        run = _run_of(batch)
        if run is not None:
            ids.append(run.get("run_id"))
    return ids


# —— 六查的英文理由构造（恰好一条、可操作） ——

def _guard_reason(task_id, holder) -> str:
    """查 1 失败理由：点名持有者 task_id。"""
    return GUARD_REASON_TEMPLATE % (holder.get("task_id"),)


def _reservation_missing_reason(task_id, batch_numbers) -> str:
    """查 3 失败理由（守卫预约缺失）：点名批次号；先核实并恢复预约。"""
    return RESERVATION_MISSING_REASON_TEMPLATE % (
        task_id, ", ".join(str(n) for n in batch_numbers),
        task_id, task_id)


def _cancel_in_flight_reason(task_id, batch_numbers, run_ids) -> str:
    """查 2 失败理由（在途分支）：宿主停 run → result 登记 → finish
    cancel 的完整操作路径。"""
    return CANCEL_IN_FLIGHT_REASON_TEMPLATE % (
        task_id, ", ".join(str(n) for n in batch_numbers),
        ", ".join(str(run_id) for run_id in run_ids),
        task_id, task_id)


def _cancel_pending_submit_reason(task_id, batch_numbers) -> str:
    """查 2 失败理由（预约 / 未知提交分支）：两类批次各给一句处置指
    引（release 先行，未知提交先核实），最后给 finish cancel。"""
    return CANCEL_PENDING_SUBMIT_REASON_TEMPLATE % (
        task_id, ", ".join(str(n) for n in batch_numbers),
        task_id, task_id, task_id)


def _cancel_reason(task_id) -> str:
    """查 2 失败理由（平凡分支）：直接给 finish cancel 指令。"""
    return CANCEL_REASON_TEMPLATE % (task_id, task_id)


def _unknown_run_reason(task_id, batch_numbers, run_ids) -> str:
    """查 4 失败理由：先核实再登记事实，不重派。"""
    return UNKNOWN_RUN_REASON_TEMPLATE % (
        task_id, ", ".join(str(n) for n in batch_numbers),
        ", ".join(str(run_id) for run_id in run_ids),
        task_id)


def _submit_not_submitted_reason(task_id, reserved_pairs) -> str:
    """查 5 失败理由（已预约未提交）：逐批列 script，给 launch / release
    两条出路。"""
    lines = []
    for number, script in reserved_pairs:
        lines.append("- batch %s: %s\n" % (number, script))
    return SUBMIT_NOT_SUBMITTED_REASON_TEMPLATE % (
        task_id, "".join(lines), task_id, task_id)


def _submit_unknown_reason(task_id, batch_numbers) -> str:
    """查 5 失败理由（提交结果未知）：先核实再绑定 / 释放，不重派。"""
    return SUBMIT_UNKNOWN_REASON_TEMPLATE % (
        task_id, ", ".join(str(n) for n in batch_numbers),
        task_id, task_id)


def _ownership_reason(task_id, out_of_scope, block_ids) -> str:
    """查 6 失败理由：越界路径逐条列出，附参与比对的 blocks 节点 id。"""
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
    """查 8 失败理由（未通过分支）：点名当前 validation.status。"""
    return VALIDATION_MISSING_REASON_TEMPLATE % (task_id, status, task_id)


def _blocks_not_passed(results) -> "list[dict]":
    """已上报且未达验收口径的块清单（status=None = 从未上报，不算未
    成功——没有事实就不点名，交给缺失模板）。"""
    failing = []
    for item in results:
        if item.get("status") is None:
            continue
        if item.get("status") != "complete" \
                or item.get("gate") not in ("passed", "not_applicable"):
            failing.append({"id": item.get("id"),
                            "status": item.get("status"),
                            "gate": item.get("gate")})
    return failing


def _validation_blocks_reason(task_id, failing) -> str:
    """查 8 失败理由（块未成功分支）：逐块点名 status / gate，理由给
    修复工作流 → 重验收的操作路径。"""
    lines = [
        "- %s: status=%s gate=%s" % (item["id"], item["status"],
                                     item["gate"])
        for item in failing]
    return VALIDATION_BLOCKS_NOT_PASSED_REASON_TEMPLATE % (
        task_id, "\n".join(lines), task_id, task_id)


def _no_run_reason(task_id) -> str:
    """无 run 拦截理由：点名任务，给出新流程（compile → reserve → 提交
    → launch），并以 validate 收尾。"""
    return NO_RUN_REASON_TEMPLATE % (task_id, task_id, task_id, task_id)


def _validation_uncovered_reason(task_id, uncovered) -> str:
    """查 8 失败理由（未覆盖分支）：点名未覆盖的批次。"""
    return VALIDATION_UNCOVERED_REASON_TEMPLATE % (
        task_id, ", ".join(str(n) for n in uncovered), task_id)


def _validation_stale_reason(task_id) -> str:
    """查 8 失败理由（过期分支）：验收后交付又变了。"""
    return VALIDATION_STALE_REASON_TEMPLATE % (task_id, task_id)


def _review_missing_reason(task_id, verdict) -> str:
    """查 9 失败理由（无 ship 分支）：按裁决分叉——fix-first / rethink
    各用专模板；无记录与其它未知裁决保持缺失模板（点名当前 verdict）。"""
    if verdict == "fix-first":
        return FIX_FIRST_REASON_TEMPLATE % (task_id, task_id)
    if verdict == "rethink":
        return RETHINK_REASON_TEMPLATE % task_id
    return REVIEW_MISSING_REASON_TEMPLATE % (task_id, verdict, task_id)


def _review_pending_interrupted_reason(task_id) -> str:
    """查 9 失败理由（pending 被中断）：先续接 / 读转录，找到裁决就登
    记一次，确无裁决才重派；重录 `pending --dispatch <agent id>` 把
    中断的终审放回在途（终审在途时回合可结束）。"""
    return REVIEW_PENDING_INTERRUPTED_REASON_TEMPLATE % (
        task_id, task_id, task_id)


def _review_stale_reason(task_id) -> str:
    """查 9 失败理由（过期分支）：评审后交付又变了（重新验收、重新终审）。"""
    return REVIEW_STALE_REASON_TEMPLATE % (task_id, task_id, task_id)


# —— 延续性 hold（两个放行之前的延续性判定；check 名 "continuity"） ——

def _continuity(repo_root, st, task_id) -> "tuple":
    """放行前的延续性判定 → (hold | None, verdict) 二元组。

    runtime.continuity 在函数体内 import（判定模块的运行时依赖不进模
    块顶部）；continuity.evaluate_task 的任何异常（配置坏 / 文件读不
    出）一律折算为 not_required(STATE_WAIVED, "config_error")——闸门
    绝不因评估不出而拦截。verdict["required"] 为真 → 返回 (block,
    verdict)：hold 的 check 恒 "continuity"，detail 恰 {timer,
    carrier_id, reason} 三键（timer 文案按 verdict 的 reason 分叉：
    expired → "expired at <wake_at>"；carrier_not_running → "carrier
    <id> is not running"；其余 → "not armed"）；其余 → (None, verdict)。
    """
    from runtime import continuity
    try:
        verdict = continuity.evaluate_task(repo_root, st)
    except Exception:
        verdict = continuity.not_required(continuity.STATE_WAIVED,
                                          "config_error")
    if verdict.get("required"):
        reason = verdict.get("reason")
        if reason == continuity.REASON_EXPIRED:
            timer = "expired at %s" % verdict.get("wake_at")
        elif reason == continuity.REASON_CARRIER_NOT_RUNNING:
            timer = ("carrier %s is not running"
                     % verdict.get("carrier_id"))
        else:
            timer = "not armed"
        reason_text = CONTINUITY_REASON_TEMPLATE % (task_id, timer, task_id,
                                                    task_id)
        if reason == continuity.REASON_CARRIER_NOT_RUNNING:
            # 载体进程不在的 hold 追加宿主进程表 / verify_carrier 的出
            # 路说明；其余 reason 的理由保持逐字不变
            reason_text = reason_text + CARRIER_TABLE_NOTE
        return _block(
            "continuity",
            {"timer": timer, "carrier_id": verdict.get("carrier_id"),
             "reason": reason},
            reason_text), verdict
    return None, verdict


def _continuity_detail(verdict) -> "dict | None":
    """verdict → pass detail 的 continuity 键（None = 不带该键）。

    off / not_applicable → None（手动档与终态 / 等用户的任务没有计时
    器问题，pass detail 保持原形状）；其余状态 → 恰 {state, reason,
    liveness} 三键（armed / unarmed / waived）。
    """
    from runtime import continuity
    if verdict.get("state") in (continuity.STATE_OFF,
                                continuity.STATE_NOT_APPLICABLE):
        return None
    return {"state": verdict.get("state"),
            "reason": verdict.get("reason"),
            "liveness": verdict.get("liveness")}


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
    """对单个 v3.2 任务按序做六查加两放行；全过就地完成任务并放行。

    参数与语义：
      - repo_root：任务账本根（.glm-conductor/tasks/<task-id>/ 所在根）；
      - 生效仓库根经 state.resolve_repository_root 解析（repository.root
        绑定优先，账本根回退），查 1 / 交付观测全部在该根上进行；完成收
        尾（task.complete）恒在账本根；
      - 返回判定记录 dict（见模块 docstring「返回记录」）。

    错误：
      - 任务缺失（无 state.json）→ ValueError；
      - state.json JSON 损坏 → ValueError（load_state 不静默）；
      - 交付观测 / ownership 匹配的结构性错误（DeliveryError /
        OwnershipError）原样上抛，由调用方裁决降级方式（Stop 外壳按任
        务隔离降级放行）。

    六查全过 → runtime.task.complete 后返回 allow——这是本函数唯一的写
    操作；在途放行返回 pass 且 detail 恒为 {"in_flight": True,
    "batches": [...], "run_ids": [...], "out_of_scope": [...]}（自动续
    跑任务再带 continuity 键）；终审进行中（查 9 的 pending 分支）返
    回 pass 且 detail 为 {"review_pending": True, "reviewer": ...}（自
    动续跑任务同样再带 continuity 键）；任何一查失败 → 返回 block（不
    落盘、不改状态、不动守卫）。
    """
    st = state.load_state(repo_root, task_id)
    if st is None:
        raise ValueError(TASK_MISSING_MESSAGE_TEMPLATE % task_id)
    # 0. 终态 → allow（已结束，什么都不做；收尾幂等零副作用）
    if st.get("status") in state.TERMINAL_STATUSES:
        return dict(_ALLOW)
    effective_root = state.resolve_repository_root(st, repo_root)
    block_ids = _block_ids(st)
    scopes = task.ownership_scopes(st)
    repository = _section(st.get("repository"))
    dirty = repository.get("dirty_at_start")
    if not isinstance(dirty, list):
        dirty = []
    start_head = repository.get("start_head")
    batches = _batches_of(st)

    # 1. writer_guard：持有者是别的任务 → 拦截（missing writer
    #    reservation 分支排序在 cancel 之后，见第 3 步——取消中的任务
    #    不被告知重新拿预约）
    holder = writer_guard.inspect(effective_root)
    if holder is not None and holder.get("task_id") != task_id:
        return _block(
            "writer_guard",
            {"holder_task_id": holder.get("task_id")},
            _guard_reason(task_id, holder))

    # 观测（整个判定只做这一次）：交付观测 + 所有权三桶
    observed = delivery.observe(effective_root, base_head=start_head)
    report = ownership.scope_report(observed["facts"], scopes, dirty)

    # 2. cancel：请求已登记未确认 → 按批次事实分三支
    cancel_block = _section(st.get("cancel"))
    if cancel_block.get("requested_at") is not None \
            and cancel_block.get("confirmed_at") is None:
        in_flight = task.in_flight_batches(st)
        if in_flight:
            return _block(
                "cancel", {"batches": _numbers(in_flight),
                           "run_ids": _run_ids(in_flight)},
                _cancel_in_flight_reason(task_id, _numbers(in_flight),
                                         _run_ids(in_flight)))
        pending_submit = [
            batch.get("batch") for batch in batches
            if batch.get("reservation") == "reserved"
            and batch.get("submit") == "not_submitted"]
        unknown_submit = [
            batch.get("batch") for batch in batches
            if batch.get("submit") == "unknown"]
        pending = list(pending_submit)
        for number in unknown_submit:
            if number not in pending:
                pending.append(number)
        if pending:
            return _block(
                "cancel", {"batches": pending},
                _cancel_pending_submit_reason(task_id, pending))
        return _block("cancel", {}, _cancel_reason(task_id))

    # 3. writer_guard（missing writer reservation 分支，排序在 cancel
    #    之后）：没有持有者且任务仍持有活预约批次 → 拦截（完成前必须
    #    仍持有守卫；无预约记账放行）
    live = task.live_reservation_batches(st)
    if holder is None and live:
        return _block(
            "writer_guard",
            {"missing_writer_reservation": True, "batches": _numbers(live)},
            _reservation_missing_reason(task_id, _numbers(live)))

    # 4. 无状态事实的 run（state == "unknown"）→ submit 查拦截
    unknown_batches = [
        batch for batch in batches
        if _run_of(batch) is not None
        and _run_of(batch).get("state") == "unknown"]
    if unknown_batches:
        return _block(
            "submit", {"batches": _numbers(unknown_batches),
                       "run_ids": _run_ids(unknown_batches),
                       "unknown_run": True},
            _unknown_run_reason(task_id, _numbers(unknown_batches),
                                _run_ids(unknown_batches)))

    # 5a. 在途放行（不是一查）：running 的 run 在后台，放行等完成通知；
    #     放行前先问延续性（_continuity）：自动续跑任务有活干而计时器
    #     没武装好（unarmed / expired / 载体进程不在）→ continuity hold
    #     拦截；评估不出（配置坏 / 文件读不出）→ 绝不拦。unknown 已在
    #     第 4 步接走，这里只剩 running
    in_flight = task.in_flight_batches(st)
    if in_flight:
        hold, verdict = _continuity(repo_root, st, task_id)
        if hold is not None:
            return hold
        detail = {
            "in_flight": True,
            "batches": _numbers(in_flight),
            "run_ids": _run_ids(in_flight),
            "out_of_scope": list(report["out_of_scope"]),
        }
        continuity_detail = _continuity_detail(verdict)
        if continuity_detail is not None:
            detail["continuity"] = continuity_detail
        return _pass(detail)

    # 5b. submit：已预约未提交 / 提交结果未知
    not_submitted = [
        batch for batch in batches
        if batch.get("reservation") == "reserved"
        and batch.get("submit") == "not_submitted"]
    if not_submitted:
        pairs = [(batch.get("batch"), batch.get("script"))
                 for batch in not_submitted]
        return _block(
            "submit", {"batches": _numbers(not_submitted)},
            _submit_not_submitted_reason(task_id, pairs))
    unknown_submit = [
        batch for batch in batches
        if batch.get("submit") == "unknown"]
    if unknown_submit:
        return _block(
            "submit", {"batches": _numbers(unknown_submit),
                       "unknown": True},
            _submit_unknown_reason(task_id, _numbers(unknown_submit)))

    # 6. ownership：实际改动 ⊆ blocks ownership 并集（越界路径逐条点名）
    if report["out_of_scope"]:
        return _block(
            "ownership",
            {"out_of_scope": list(report["out_of_scope"]),
             "block_ids": block_ids},
            _ownership_reason(task_id, report["out_of_scope"], block_ids))

    # 7. 无 run 拦截（check 名复用 "validation"）：任务还没有任何实施
    #    run——验收与终审都无从谈起，实施必须交给工作流（compile →
    #    reserve → 提交 → launch），「主会话不实施」由这一步机械保证
    run_batches = [batch for batch in batches if _run_of(batch) is not None]
    if not run_batches:
        return _block("validation", {"no_run": True},
                      _no_run_reason(task_id))

    # 8. validation：通过、覆盖全批、交付未变
    validation = _section(st.get("validation"))
    if validation.get("status") != "passed":
        # 块未成功分支（判定序不变：仍属同一查 8 的未通过拦截）：块
        # 结果里确有未成功块时逐块点名并给修复操作说明
        failing = _blocks_not_passed(task.block_results(st))
        if failing:
            return _block(
                "validation",
                {"status": validation.get("status"),
                 "blocks_not_passed": failing},
                _validation_blocks_reason(task_id, failing))
        return _block(
            "validation", {"status": validation.get("status")},
            _validation_missing_reason(task_id, validation.get("status")))
    recorded = validation.get("batches")
    validated = set()
    if isinstance(recorded, list):
        for item in recorded:
            if isinstance(item, int) and not isinstance(item, bool):
                validated.add(item)
    uncovered = [batch.get("batch") for batch in run_batches
                 if batch.get("batch") not in validated]
    if uncovered:
        return _block(
            "validation", {"uncovered_batches": uncovered},
            _validation_uncovered_reason(task_id, uncovered))
    recorded_delivery = validation.get("delivery")
    if not isinstance(recorded_delivery, dict) \
            or not delivery.compare(observed, recorded_delivery):
        return _block(
            "validation", {"stale": True},
            _validation_stale_reason(task_id))

    # 9. review：final_review 为 False → 无独立终审义务，跳过本步
    if _section(st.get("policy")).get("final_review"):
        review = st.get("review")
        if not isinstance(review, dict):
            return _block(
                "review", {"verdict": None},
                _review_missing_reason(task_id, None))
        verdict = review.get("verdict")
        if verdict == "pending":
            dispatch = _section(review.get("dispatch"))
            if dispatch.get("state") == "interrupted":
                return _block(
                    "review",
                    {"verdict": verdict, "pending_interrupted": True},
                    _review_pending_interrupted_reason(task_id))
            recorded_review = review.get("delivery")
            if isinstance(recorded_review, dict) \
                    and delivery.compare(observed, recorded_review):
                # 放行前先问延续性（同第 5 步的 hold）：自动续跑任务
                # 有活干而计时器没武装好 → continuity hold 拦截
                hold, verdict = _continuity(repo_root, st, task_id)
                if hold is not None:
                    return hold
                detail = {
                    "review_pending": True,
                    "reviewer": review.get("reviewer"),
                }
                continuity_detail = _continuity_detail(verdict)
                if continuity_detail is not None:
                    detail["continuity"] = continuity_detail
                return _pass(detail)
            return _block(
                "review", {"verdict": verdict, "stale": True},
                _review_stale_reason(task_id))
        if verdict == "fix-first":
            return _block(
                "review", {"verdict": verdict},
                _review_missing_reason(task_id, verdict))
        if verdict == "rethink":
            return _block(
                "review", {"verdict": verdict},
                _review_missing_reason(task_id, verdict))
        if verdict == "ship":
            recorded_review = review.get("delivery")
            if not isinstance(recorded_review, dict) \
                    or not delivery.compare(observed, recorded_review):
                return _block(
                    "review", {"verdict": verdict, "stale": True},
                    _review_stale_reason(task_id))
            # ship 且交付一致：通过本查，继续收尾
        else:
            return _block(
                "review", {"verdict": verdict},
                _review_missing_reason(task_id, verdict))

    # 全过 → 收尾（completed + 释放守卫 + task_finished 事件）并放行
    task.complete(repo_root, task_id)
    return dict(_ALLOW)
