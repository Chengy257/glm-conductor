#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3.2 恢复摘要层（recovery）。

职责：
    SessionStart / status / doctor / wake 共用的恢复发现与「下一步动
    作」派生面：
      - next_action(task_state)：纯函数，只看状态 dict 里的批次 /
        验收 / 终审「事实」派生下一步动作（NEXT_ACTIONS 恰十一值，
        词汇冻结）；时间戳只用于展示与诊断，不参与判定；
      - build_recovery_summary(repo_root)：扫描账本根聚合恢复摘要
        （每任务一条事实条目 + corrupt / needs_migration / orphaned
        三个发现桶的排序目录名列表）；
      - render_resume_context(summary)：把摘要渲染为 resume context
        文本；每个 NEXT_ACTIONS 词汇内的下一步动作都有可操作提示
        （英文，<task_id> 等占位以实际事实替换）；取消已请求时
        running / unknown / verify_submit / await_submit 四个 run 事
        实值的提示是取消版（值不变，与守卫 cancel 拦截同口径）；
        无任何内容时返回 ""（钩子据此完全静默，零噪音）。

纯本地红线：
    本模块不调模型、不联网、不执行 implementation、不消耗 quota、
    无 git 子进程——只用 runtime.state 的本地文件读取面
    （discover_tasks / load_state）、runtime.task 的派生助手
    （in_flight_batches / live_reservation_batches，纯内存）与
    runtime.delivery.compare（纯清单比较），钩子 timeoutMs 5000 内
    可完成。

依赖：
    仅 Python 3 标准库 + runtime.state / runtime.task /
    runtime.delivery（compare 纯函数），零第三方依赖，Python 3.7
    兼容。
"""

from runtime import delivery, state, task

# 摘要 goal 字段的截断长度（冻结值：120 字符，控制注入文本体积）
GOAL_TRUNCATE = 120

# 警告行里最多列出的目录名数（corrupt / needs_migration / orphaned
# 三行同一截断规则；超出以 +N more 截断，保持单行）
MAX_CORRUPT_IDS_SHOWN = 5

# —— 下一步动作词汇（恰十一值，逐字冻结，测试锚定；NEXT_ACTIONS
#    是单一出处） ——

NEXT_ACTION_AWAIT_SUBMIT = "await_submit"
NEXT_ACTION_VERIFY_SUBMIT = "verify_submit"
NEXT_ACTION_RUNNING = "running"
NEXT_ACTION_UNKNOWN = "unknown"
NEXT_ACTION_AWAIT_ACCEPT = "await_accept"
NEXT_ACTION_AWAIT_REVIEW = "await_review"
NEXT_ACTION_REVIEW_PENDING = "review_pending"
NEXT_ACTION_REVIEW_VERIFY = "review_verify"
NEXT_ACTION_WAITING_USER = "waiting_user"
NEXT_ACTION_READY_TO_FINISH = "ready_to_finish"
NEXT_ACTION_TERMINAL = "terminal"

NEXT_ACTIONS = (
    NEXT_ACTION_AWAIT_SUBMIT,
    NEXT_ACTION_VERIFY_SUBMIT,
    NEXT_ACTION_RUNNING,
    NEXT_ACTION_UNKNOWN,
    NEXT_ACTION_AWAIT_ACCEPT,
    NEXT_ACTION_AWAIT_REVIEW,
    NEXT_ACTION_REVIEW_PENDING,
    NEXT_ACTION_REVIEW_VERIFY,
    NEXT_ACTION_WAITING_USER,
    NEXT_ACTION_READY_TO_FINISH,
    NEXT_ACTION_TERMINAL,
)

# —— render 层常量 ——

# 模板头部（逐字冻结，测试锚定）
RESUME_HEADER = "GLM CONDUCTOR RESUME CONTEXT"

# 任务段落行模板（每任务一小节：id / 目标 / 状态 / 下一步动作 / 操作提示）
TASK_LINE_TEMPLATE = "Task: %s"
GOAL_LINE_TEMPLATE = "Goal: %s"
STATUS_LINE_TEMPLATE = "Status: %s"
NEXT_ACTION_LINE_TEMPLATE = "Next action: %s"
HINT_LINE_TEMPLATE = "Hint: %s"

# corrupt 警告行（单行；目录名超 5 个以 +N more 截断）
CORRUPT_MORE_SUFFIX_TEMPLATE = ", +%d more"
CORRUPT_WARNING_LINE_TEMPLATE = (
    "WARNING: %d corrupt task state file(s) detected (%s%s); "
    "inspect .glm-conductor/tasks/ before relying on recovery.")

# 旧账本只读提示行（pre-3.2 账本：只读展示，绝不自动升级）
NEEDS_MIGRATION_NOTE_LINE_TEMPLATE = (
    "NOTE: %d ledger(s) from an earlier version are read-only until "
    "migrated (%s%s); see the task directories under "
    ".glm-conductor/tasks/")

# 无 state.json 目录警告行（孤儿目录显式报告，不在恢复面静默消失）
ORPHANED_WARNING_LINE_TEMPLATE = (
    "WARNING: %d task directory/directories without state.json (%s%s)")

# —— 各下一步动作的操作提示（<task_id> / <k> / <state> / <status>
#    占位由渲染层按事实替换；提示文案逐字冻结，测试锚定） ——

# waiting_user 沿用现有文案
ACTION_HINT_TEMPLATES = {
    NEXT_ACTION_RUNNING:
        "Batch <k>'s run is in flight: the turn can end while waiting "
        "for the host notification; when it has ended, read the full "
        "diff, re-run the verification, then `validate <task_id> "
        "passed`.",
    NEXT_ACTION_UNKNOWN:
        "Batch <k> has a run without any state facts: verify it with "
        "GetWorkflowRun and record it with `result <task_id> --batch "
        "<k> --run <run_id> --state <s> --source <src>`; do not "
        "assume.",
    NEXT_ACTION_VERIFY_SUBMIT:
        "Batch <k>'s submission result is unknown: verify it with "
        "ListWorkflowRuns / GetWorkflowRun first; bind with `launch "
        "<task_id> <run_id> --batch <k>` when a run exists; release "
        "with `reserve <task_id> --batch <k> --release` only when "
        "confirmed absent; do not re-submit.",
    NEXT_ACTION_AWAIT_ACCEPT:
        "Batch <k> reported `<state>`: read the full diff, re-run the "
        "verification commands, then `validate <task_id> passed` (or "
        "`validate <task_id> failed`).",
    NEXT_ACTION_AWAIT_REVIEW:
        "Dispatch `glm-reviewer` once for the final review: `review "
        "<task_id> <reviewer> pending --dispatch <agent id>`; record "
        "the verdict with `review <task_id> <reviewer> <verdict>`.",
    NEXT_ACTION_REVIEW_PENDING:
        "The final review is in flight: wait for its result, then "
        "record it with `review <task_id> <reviewer> <verdict>`.",
    NEXT_ACTION_REVIEW_VERIFY:
        "The final review dispatch was interrupted: resume the "
        "dispatched agent with SendMessage or read its transcript "
        "first, and record the verdict once found; re-dispatch only "
        "when there is truly no verdict.",
    NEXT_ACTION_WAITING_USER:
        "Tell the user why the task is waiting; on their go-ahead run "
        "`wake <task_id> --resume` or `finish <task_id> cancel`.",
    NEXT_ACTION_READY_TO_FINISH:
        "Run `finish <task_id> complete`.",
    NEXT_ACTION_TERMINAL:
        "The task already ended (<status>): nothing to do.",
}

# await_submit 的分支模板（带 <k> 占位），再加裁决分叉两个不带
# 占位的专模板（见下）；无 <k> 的裁决分叉直接渲染
ACTION_HINT_AWAIT_SUBMIT_NO_BATCHES = (
    "No batch has been compiled yet: write the block specs, `compile` "
    "them into a script, then `reserve <task_id> --batch <k>`, submit "
    "it with CreateWorkflow, and bind the run with `launch <task_id> "
    "<run_id> --batch <k>`.")

ACTION_HINT_AWAIT_SUBMIT_RESERVED = (
    "Batch <k> is reserved but not submitted: submit its script with "
    "CreateWorkflow, then bind the run with `launch <task_id> "
    "<run_id> --batch <k>`; if you will not submit, release with "
    "`reserve <task_id> --batch <k> --release`.")

ACTION_HINT_AWAIT_SUBMIT_FIX_FIRST = (
    "The previous verdict was fix-first: write fix blocks, `compile` "
    "them as a fix batch, submit and accept again, then dispatch a "
    "new glm-reviewer.")

ACTION_HINT_AWAIT_SUBMIT_RETHINK = (
    "The previous verdict was rethink: go back to analysis and "
    "rewrite the block specs.")

# 兜底分支按事实分两种（<k> 占位）：
#   - 有批次既没有活预约（reservation != "reserved"）也没有 run →
#     UNRESERVED：先取预约再提交（--release 会把 submit 复位，释放之
#     后不先重新 reserve 就提交会弹卡并被 launch 拒绝）；
#   - 全部批次都已带 run（病态形状）→ ALL_BOUND：登记 run 事实或编
#     译新批次（批次号沿 _referenced_batch 取清单末项）
ACTION_HINT_AWAIT_SUBMIT_UNRESERVED = (
    "Batch <k> is neither reserved nor bound to a run: take the "
    "reservation first with `reserve <task_id> --batch <k>`, then "
    "submit its script with CreateWorkflow and bind the run with "
    "`launch <task_id> <run_id> --batch <k>`.")

ACTION_HINT_AWAIT_SUBMIT_ALL_BOUND = (
    "Every compiled batch already carries a run: record the run facts "
    "with `result <task_id> --batch <k> --run <run_id> --state <s> "
    "--source <src>`, or `compile` a new batch.")

# await_accept 的验收失败分叉（validation.status == "failed"）
ACTION_HINT_AWAIT_ACCEPT_FAILED = (
    "Validation failed: write fix blocks and go back to implementation,"
    " or re-run the verification and validate <task_id> passed.")

# ready_to_finish 的取消请求分叉（cancel_requested）
ACTION_HINT_READY_TO_FINISH_CANCEL = (
    "Cancellation was requested and no run is in flight: run "
    "`finish <task_id> cancel`.")

# 取消已请求时四个 run 事实值的取消版提示（守卫与恢复文本一致：
# next_action 值不变，提示换守卫 cancel 拦截同口径——在途停 run 登
# 记 result 后 finish cancel；预约未提交显式释放；无批次直接收尾）
ACTION_HINT_CANCEL_IN_FLIGHT = (
    "Cancellation was requested and batch <k>'s run is still in flight: "
    "stop it on the host side (TaskStop), then register the terminal fact "
    "with `result <task_id> --batch <k> --run <run_id> --state stopped "
    "--stop-reason model --source host_observed`; once no batch is in "
    "flight, run `finish <task_id> cancel`.")

ACTION_HINT_CANCEL_UNKNOWN = (
    "Cancellation was requested and batch <k> has a run without state "
    "facts: verify it with GetWorkflowRun / ListWorkflowRuns, then "
    "register the fact with `result <task_id> --batch <k> --run <run_id> "
    "--state <s> --source host_observed`; once no batch is in flight, run "
    "`finish <task_id> cancel`.")

ACTION_HINT_CANCEL_SUBMIT_UNKNOWN = (
    "Cancellation was requested and batch <k>'s submission outcome is "
    "unknown: verify it on the host first - bind the run you find "
    "(`launch <task_id> <run_id> --batch <k>`), or release the "
    "reservation (`reserve <task_id> --batch <k> --release`) only after "
    "confirming no run was started; never re-submit; then run `finish "
    "<task_id> cancel`.")

ACTION_HINT_CANCEL_AWAIT_SUBMIT = (
    "Cancellation was requested and batch <k> is reserved but was never "
    "submitted: release the reservation (`reserve <task_id> --batch <k> "
    "--release`), then run `finish <task_id> cancel`.")

# 字段缺失 / 形状异常时的占位值（恢复层照实呈现不猜测）
FALLBACK_NO_GOAL = "(no goal)"
FALLBACK_UNKNOWN = "unknown"


# —— 纯函数助手 ——

def _section(value):
    """读取可能缺失的子块（缺失 / 非 dict → 空 dict，容忍形状异常）。"""
    return value if isinstance(value, dict) else {}


def _iter_batches(task_state):
    """容错取批次清单（缺失 / 非 list → []；非 dict 条目剔除）。"""
    batches = task_state.get("batches")
    if not isinstance(batches, list):
        return []
    return [item for item in batches if isinstance(item, dict)]


def _batch_sort_key(projected):
    """摘要 batches 的排序键：批号升序（非整数批号排在最后，稳定）。"""
    number = projected.get("batch")
    if isinstance(number, int) and not isinstance(number, bool):
        return (0, number)
    return (1, 0)


def _runs_with_state(batch_list, run_state):
    """取 run.state == run_state 的批次投影清单（保序）。"""
    return [batch for batch in batch_list
            if batch.get("state") == run_state]


def _deliveries_match(review, validation):
    """终审与验收的交付身份是否一致（delivery.compare 纯比较）。

    任一侧缺失 / 非 dict / 键不全 → False（保守：ship 不匹配 → 回终
    审面重派；fix-first 不匹配 → 回终审面）。compare 自身不触 git。
    """
    review_delivery = review.get("delivery")
    validation_delivery = validation.get("delivery")
    if not isinstance(review_delivery, dict) \
            or not isinstance(validation_delivery, dict):
        return False
    try:
        return delivery.compare(review_delivery, validation_delivery)
    except (KeyError, TypeError):
        return False


def next_action(task_state) -> str:
    """由批次 / 验收 / 终审的事实派生下一步动作（纯函数，NEXT_ACTIONS
    词汇；不读 git、不比时间戳）。

    优先级自上而下首中即返（次序沿 completion.evaluate：取消请求、
    unknown run 与缺失验收各先于终审面）：
      1. status ∈ TERMINAL_STATUSES → terminal；
      2. status == "waiting_user" → waiting_user；
      3. 有 run 的 state == "unknown" → unknown；
      4. in_flight_batches 非空 → running（unknown 已被第 3 步接走，
         这里只剩 running）；
      5. 有批次 submit == "unknown" → verify_submit；
      6. 活预约里有批次的 run 为 None（已预约未提交）→ await_submit；
      7. 没有任何带 run 的批次 → await_submit；
      8. cancel 非空且 confirmed_at 为 None（取消已请求未确认；走到
         这里已无在途 run、无未知提交、无活预约、有过 run——唯一该
         做的是收尾）→ ready_to_finish；
      9. validation 缺失或 status != "passed" → await_accept；
      10. 有带 run 的批次号不在 validation.batches 里（验收之后又有
          新 run）→ await_accept；
      11. review.verdict == "pending" → dispatch.state == "interrupted"
          → review_verify，否则 review_pending（终审面排在 run 事实、
          取消规则与验收检查之后——次序沿 completion.evaluate）；
      12. policy.final_review 为真：
          - review 缺失 → await_review；
          - ship：交付与验收一致 → ready_to_finish，不一致 →
            await_review（终审之后交付又变了）；
          - fix-first：交付不一致（修复已落地并重新验收）→
            await_review，一致 → await_submit（修复未落地）；
          - rethink → await_submit（回分析重写块规格）；
          - 其它 → await_review；
      13. ready_to_finish。
    取消请求不改变 run 事实各步（3-7）的值（词汇冻结）；取消已请求
    时它们的提示取取消版——守卫的取消拦截先于这些事实，恢复面与守
    卫一致（见 _hint_for_action 的取消分支）。
    非 dict（不可能形状）→ await_submit（保守兜底）。
    """
    if not isinstance(task_state, dict):
        return NEXT_ACTION_AWAIT_SUBMIT
    status = task_state.get("status")
    if status in state.TERMINAL_STATUSES:
        return NEXT_ACTION_TERMINAL
    if status == "waiting_user":
        return NEXT_ACTION_WAITING_USER
    batch_list = _iter_batches(task_state)
    # run 无任何状态事实（先于在途判定——unknown 也在途清单里）
    for batch in batch_list:
        run = batch.get("run")
        if isinstance(run, dict) and run.get("state") == "unknown":
            return NEXT_ACTION_UNKNOWN
    # run 在途（非终结 run 状态；unknown 已被上一步接走）
    if task.in_flight_batches(task_state):
        return NEXT_ACTION_RUNNING
    # 提交结果未知（先于预约面——先核实再决定绑定还是释放）
    if any(batch.get("submit") == "unknown" for batch in batch_list):
        return NEXT_ACTION_VERIFY_SUBMIT
    # 已预约未提交（预约活但 run 未绑定）
    if any(batch.get("run") is None
           for batch in task.live_reservation_batches(task_state)):
        return NEXT_ACTION_AWAIT_SUBMIT
    # 从未提交过实施工作流
    if not any(isinstance(batch.get("run"), dict) for batch in batch_list):
        return NEXT_ACTION_AWAIT_SUBMIT
    # 取消已请求且未确认（走到这里已无在途 run、无未知提交、无活预约，
    # 且有过 run——恢复面唯一该指的是收尾：`finish <task> cancel`）
    cancel_raw = task_state.get("cancel")
    if cancel_raw is not None \
            and _section(cancel_raw).get("confirmed_at") is None:
        return NEXT_ACTION_READY_TO_FINISH
    validation = _section(task_state.get("validation"))
    if validation.get("status") != "passed":
        return NEXT_ACTION_AWAIT_ACCEPT
    validated_numbers = validation.get("batches")
    validated_set = set(validated_numbers) \
        if isinstance(validated_numbers, list) else set()
    # 验收之后又有新 run（新批次的 run 不在验收覆盖清单里）
    if any(isinstance(batch.get("run"), dict)
           and batch.get("batch") not in validated_set
           for batch in batch_list):
        return NEXT_ACTION_AWAIT_ACCEPT
    # 终审进行中 / 被中断（次序沿 completion.evaluate：取消请求、
    # unknown run 与缺失验收各先于终审面——run 事实平静、无取消请求
    # 且验收已过时，终审面才轮到）
    review = _section(task_state.get("review"))
    if review.get("verdict") == "pending":
        dispatch = _section(review.get("dispatch"))
        if dispatch.get("state") == "interrupted":
            return NEXT_ACTION_REVIEW_VERIFY
        return NEXT_ACTION_REVIEW_PENDING
    # 终审面（policy.final_review 为真才有独立终审义务）
    policy = _section(task_state.get("policy"))
    if policy.get("final_review") is True:
        review_raw = task_state.get("review")
        if review_raw is None:
            return NEXT_ACTION_AWAIT_REVIEW
        verdict = review.get("verdict")
        if verdict == "ship":
            if _deliveries_match(review, validation):
                return NEXT_ACTION_READY_TO_FINISH
            return NEXT_ACTION_AWAIT_REVIEW
        if verdict == "fix-first":
            if _deliveries_match(review, validation):
                return NEXT_ACTION_AWAIT_SUBMIT
            return NEXT_ACTION_AWAIT_REVIEW
        if verdict == "rethink":
            return NEXT_ACTION_AWAIT_SUBMIT
        return NEXT_ACTION_AWAIT_REVIEW
    return NEXT_ACTION_READY_TO_FINISH


# —— 摘要条目构造（纯本地只读，容错读不抛） ——

def _summarize_batch(raw):
    """把单个批次事实投影为摘要批次条目（恰六键：batch / kind /
    reservation / submit / run_id / state；run 缺失或非 dict 时
    run_id / state 为 None）。"""
    run = raw.get("run")
    run = run if isinstance(run, dict) else None
    return {
        "batch": raw.get("batch"),
        "kind": raw.get("kind"),
        "reservation": raw.get("reservation"),
        "submit": raw.get("submit"),
        "run_id": run.get("run_id") if run is not None else None,
        "state": run.get("state") if run is not None else None,
    }


def _summarize_task(dir_task_id, loaded):
    """把单个未完成任务的状态 dict 聚合为摘要条目（冻结键形状）。

    键恰为十三键：task_id / goal / status / next_action / batches /
    validation_status / review_verdict / review_dispatch_state /
    fix_rounds / max_fix_rounds / policy（恰两键投影） / resume /
    cancel_requested。

    task_id：load_state 已归一（raw["task_id"]），缺失 / 异常回退目录
    名；goal 截断 GOAL_TRUNCATE；batches 逐批投影并按批号升序；policy
    投影恰两键；resume 块原样透传；cancel_requested = cancel 非 None
    且 confirmed_at 为 None；next_action 经纯函数判定。
    """
    task_id = loaded.get("task_id")
    if not isinstance(task_id, str) or task_id == "":
        task_id = dir_task_id
    goal = loaded.get("goal")
    if not isinstance(goal, str):
        goal = ""
    batch_list = _iter_batches(loaded)
    batches = [_summarize_batch(raw) for raw in batch_list]
    batches.sort(key=_batch_sort_key)
    validation = _section(loaded.get("validation"))
    review = _section(loaded.get("review"))
    dispatch = _section(review.get("dispatch"))
    policy = _section(loaded.get("policy"))
    cancel_raw = loaded.get("cancel")
    cancel_requested = cancel_raw is not None \
        and _section(cancel_raw).get("confirmed_at") is None
    return {
        "task_id": task_id,
        "goal": goal[:GOAL_TRUNCATE],
        "status": loaded.get("status"),
        "next_action": next_action(loaded),
        "batches": batches,
        "validation_status": validation.get("status"),
        "review_verdict": review.get("verdict"),
        "review_dispatch_state": dispatch.get("state"),
        "fix_rounds": loaded.get("fix_rounds"),
        "max_fix_rounds": policy.get("max_fix_rounds"),
        "policy": {"assure": policy.get("assure"),
                   "final_review": policy.get("final_review")},
        "resume": loaded.get("resume"),
        "cancel_requested": cancel_requested,
    }


def build_recovery_summary(repo_root):
    """扫描账本根并聚合 SessionStart 恢复摘要（纯本地只读，零写副作用）。

    返回冻结形状（四键恒存在）：
      {"tasks":           [ 未完成任务条目（_summarize_task 冻结十三
                           键），按 task_id 排序 ],
       "corrupt":         [state.json 损坏 / 不可读 / 未知 status 的
                           任务目录名，排序],
       "needs_migration": [pre-3.2 旧账本目录名，排序],
       "orphaned":        [无 state.json 的任务目录名，排序]}

    任务取 discover_tasks 的 active 桶（status ∈ {active,
    waiting_user}）；单任务在扫描与读取之间损坏 / 被移除（load_state
    抛 ValueError / OSError）→ 跳过该任务，不中断整体发现（宁可少报
    也不炸恢复路径）；三个异常桶由 discover_tasks 显式报告，本函数
    原样取出（不在恢复面静默消失）。旧账本（needs_migration）不进
    tasks——只读展示，绝不自动升级。

    无任何任务与异常目录（tasks_root 不存在 / 全为终态）→ 四桶全空
    （render 据此返回 ""，钩子完全静默）。
    """
    discovery = state.discover_tasks(repo_root)
    tasks = []
    for dir_task_id, _status in discovery["active"]:
        try:
            loaded = state.load_state(repo_root, dir_task_id)
        except (ValueError, OSError):
            # 状态文件在扫描与读取之间损坏 / 被移除 → 跳过该任务
            continue
        if not isinstance(loaded, dict):
            continue
        tasks.append(_summarize_task(dir_task_id, loaded))
    tasks.sort(key=lambda entry: entry["task_id"])
    return {
        "tasks": tasks,
        "corrupt": sorted(
            name for name, _reason in discovery["corrupt"]),
        "needs_migration": sorted(
            name for name, _reason in discovery["needs_migration"]),
        "orphaned": sorted(
            name for name, _reason in discovery["orphaned"]),
    }


# —— resume context 渲染 ——

def _string_list(value):
    """把摘要桶读为目录名清单（缺失 / 非 list → []；剔除非字符串）。"""
    if not isinstance(value, list):
        return []
    return [name for name in value if isinstance(name, str) and name]


def _entry_batches(entry):
    """把摘要条目的 batches 读为投影批次清单（缺失 / 非 list → []）。"""
    batches = entry.get("batches")
    if not isinstance(batches, list):
        return []
    return [batch for batch in batches if isinstance(batch, dict)]


def _bucket_line(template, names):
    """渲染单条桶警告行：目录名超 5 个以 +N more 截断（三行同一规则）。"""
    shown = names[:MAX_CORRUPT_IDS_SHOWN]
    suffix = ""
    if len(names) > len(shown):
        suffix = CORRUPT_MORE_SUFFIX_TEMPLATE \
            % (len(names) - len(shown))
    return template % (len(names), ", ".join(shown), suffix)


def _referenced_batch(entry, batch_list):
    """提示引用的批次（取清单末项——最新登记的批次；空清单 → None）。"""
    if batch_list:
        return batch_list[-1]
    return None


def _await_submit_hint(entry):
    """await_submit 的提示分叉（返回 (模板, 批次号, None)）。

    分叉顺序（沿规格表）：无批次 → 已预约未提交 → fix-first →
    rethink → 兜底按事实分两种：有批次既没有活预约也没有 run →
    UNRESERVED（取清单里第一个这样的批次）；全部批次都已带 run（病
    态形状）→ ALL_BOUND（批次号沿 _referenced_batch 取清单末项）。
    """
    batches = _entry_batches(entry)
    if not batches:
        return ACTION_HINT_AWAIT_SUBMIT_NO_BATCHES, 1, None
    for batch in batches:
        if batch.get("reservation") == "reserved" \
                and batch.get("run_id") is None:
            return (ACTION_HINT_AWAIT_SUBMIT_RESERVED,
                    batch.get("batch"), None)
    verdict = entry.get("review_verdict")
    if verdict == "fix-first":
        return ACTION_HINT_AWAIT_SUBMIT_FIX_FIRST, None, None
    if verdict == "rethink":
        return ACTION_HINT_AWAIT_SUBMIT_RETHINK, None, None
    for batch in batches:
        if batch.get("reservation") != "reserved" \
                and batch.get("run_id") is None:
            return (ACTION_HINT_AWAIT_SUBMIT_UNRESERVED,
                    batch.get("batch"), None)
    return (ACTION_HINT_AWAIT_SUBMIT_ALL_BOUND,
            _referenced_batch(entry, batches).get("batch"), None)


def _cancel_hint(action, entry):
    """取消已请求时四个 run 事实动作的取消版提示（返回 (模板, 批次号,
    run 状态) 或 None——无对应批次事实 → None，落回原分支）。

    分支沿规格表（批次选择与 _hint_for_action 同名分支一致）：running
    取首个在途批次（run_id 已设且 state 非终结）；unknown 取首个
    state == "unknown" 的批次；verify_submit 取首个 submit == "unknown"
    的批次；await_submit 取首个已预约未提交（reservation == "reserved"
    且 run_id 为 None）的批次——没有这样的批次（无预约且无 run，取消
    面的收尾形态）→ 复用 ACTION_HINT_READY_TO_FINISH_CANCEL 收尾模
    板。其余动作 → None（词汇外动作与 ready_to_finish 等落回原分支）。
    """
    batch_list = _entry_batches(entry)
    if action == NEXT_ACTION_RUNNING:
        in_flight = [batch for batch in batch_list
                     if batch.get("run_id") is not None
                     and batch.get("state") not in state.TERMINAL_RUN_STATES]
        if not in_flight:
            return None
        return (ACTION_HINT_CANCEL_IN_FLIGHT, in_flight[0].get("batch"),
                in_flight[0].get("state"))
    if action == NEXT_ACTION_UNKNOWN:
        unknown = _runs_with_state(batch_list, "unknown")
        if not unknown:
            return None
        return (ACTION_HINT_CANCEL_UNKNOWN, unknown[0].get("batch"),
                unknown[0].get("state"))
    if action == NEXT_ACTION_VERIFY_SUBMIT:
        unknown_submit = [batch for batch in batch_list
                          if batch.get("submit") == "unknown"]
        if not unknown_submit:
            return None
        return (ACTION_HINT_CANCEL_SUBMIT_UNKNOWN,
                unknown_submit[0].get("batch"), None)
    if action == NEXT_ACTION_AWAIT_SUBMIT:
        for batch in batch_list:
            if batch.get("reservation") == "reserved" \
                    and batch.get("run_id") is None:
                return (ACTION_HINT_CANCEL_AWAIT_SUBMIT,
                        batch.get("batch"), None)
        return (ACTION_HINT_READY_TO_FINISH_CANCEL, None, None)
    return None


def _hint_for_action(action, entry, task_id):
    """按下一步动作取 (模板, 批次号, run 状态)（词汇外动作 → None）。

    取消已请求（cancel_requested 真值）时取消分支最先判定：四个 run
    事实动作换取消版模板；无对应批次事实 / 其余动作 → None 落回原分
    支（ready_to_finish 的取消收尾分支保持不变）。之后 await_submit /
    await_accept / ready_to_finish 按事实分叉（规格表逐行）；其余动
    作走 ACTION_HINT_TEMPLATES 单模板。
    """
    if entry.get("cancel_requested"):
        cancel_aware = _cancel_hint(action, entry)
        if cancel_aware is not None:
            return cancel_aware
    batch_list = _entry_batches(entry)
    if action == NEXT_ACTION_AWAIT_SUBMIT:
        return _await_submit_hint(entry)
    if action == NEXT_ACTION_VERIFY_SUBMIT:
        unknown_submit = [batch for batch in batch_list
                          if batch.get("submit") == "unknown"]
        batch = unknown_submit[0] if unknown_submit \
            else _referenced_batch(entry, batch_list)
        number = batch.get("batch") if batch is not None else None
        return ACTION_HINT_TEMPLATES[action], number, None
    if action == NEXT_ACTION_RUNNING:
        in_flight = [batch for batch in batch_list
                     if batch.get("run_id") is not None
                     and batch.get("state") not in state.TERMINAL_RUN_STATES]
        batch = in_flight[0] if in_flight \
            else _referenced_batch(entry, batch_list)
        number = batch.get("batch") if batch is not None else None
        run_state = batch.get("state") if batch is not None else None
        return ACTION_HINT_TEMPLATES[action], number, run_state
    if action == NEXT_ACTION_UNKNOWN:
        unknown = _runs_with_state(batch_list, "unknown")
        batch = unknown[0] if unknown \
            else _referenced_batch(entry, batch_list)
        number = batch.get("batch") if batch is not None else None
        run_state = batch.get("state") if batch is not None else None
        return ACTION_HINT_TEMPLATES[action], number, run_state
    if action == NEXT_ACTION_AWAIT_ACCEPT:
        if entry.get("validation_status") == "failed":
            # 验收失败分叉：回实施面（写修复块）或重跑验证后再验收
            return ACTION_HINT_AWAIT_ACCEPT_FAILED, None, None
        with_run = [batch for batch in batch_list
                    if batch.get("run_id") is not None]
        batch = with_run[-1] if with_run \
            else _referenced_batch(entry, batch_list)
        number = batch.get("batch") if batch is not None else None
        run_state = batch.get("state") if batch is not None else None
        return ACTION_HINT_TEMPLATES[action], number, run_state
    if action == NEXT_ACTION_READY_TO_FINISH \
            and entry.get("cancel_requested"):
        return ACTION_HINT_READY_TO_FINISH_CANCEL, None, None
    template = ACTION_HINT_TEMPLATES.get(action)
    if template is None:
        return None
    return template, None, None


def _fill_placeholders(template, task_id, number, run_state, status):
    """提示占位替换：<task_id> 恒替换；<k> / <state> / <status> 有事实
    替换、无事实保留占位原样（病态形状下不猜测）。"""
    text = template.replace("<task_id>", task_id)
    if number is not None:
        text = text.replace("<k>", str(number))
    if run_state is not None:
        text = text.replace("<state>", str(run_state))
    if status is not None:
        text = text.replace("<status>", str(status))
    return text


def _render_task(entry):
    """渲染单个任务的小节（冻结形态：空行 + Task / Goal / Status /
    Next action / Hint 五行；词汇外动作无提示行）。

    段序冻结：空行 / Task / Goal / Status / Next action / Hint。Next
    action 恒为 NEXT_ACTIONS 词汇逐字（测试锚定）；Hint 为对应操作
    提示（占位已按事实替换）。
    """
    task_id = entry.get("task_id")
    task_id = task_id if isinstance(task_id, str) and task_id \
        else FALLBACK_UNKNOWN
    goal = entry.get("goal")
    goal = goal if isinstance(goal, str) and goal else FALLBACK_NO_GOAL
    status = entry.get("status")
    status = status if isinstance(status, str) and status \
        else FALLBACK_UNKNOWN
    action = entry.get("next_action")
    action = action if isinstance(action, str) and action \
        else FALLBACK_UNKNOWN
    lines = [
        "",
        TASK_LINE_TEMPLATE % task_id,
        GOAL_LINE_TEMPLATE % goal,
        STATUS_LINE_TEMPLATE % status,
        NEXT_ACTION_LINE_TEMPLATE % action,
    ]
    resolved = _hint_for_action(action, entry, task_id)
    if resolved is not None:
        template, number, run_state = resolved
        status_value = status if action == NEXT_ACTION_TERMINAL else None
        hint = _fill_placeholders(template, task_id, number, run_state,
                                  status_value)
        lines.append(HINT_LINE_TEMPLATE % hint)
    return lines


def render_resume_context(summary):
    """把恢复摘要渲染为注入文本；无任何内容时返回 ""（钩子完全静默）。

    形态（v3.2 冻结）：
      - 首行逐字 RESUME_HEADER；
      - 每个未完成任务一小节（_render_task 六行形态）；
      - corrupt / needs_migration / orphaned 非空时各自一行（目录名
        超 5 个以 +N more 截断）。三者单独有内容时同样输出（损坏 /
        旧账本 / 孤儿目录不得在恢复面静默消失——discover_tasks 显式
        报告契约的消费端）。
    summary 非 dict / 四桶全空 → ""。
    """
    if not isinstance(summary, dict):
        return ""
    raw_tasks = summary.get("tasks")
    tasks = [item for item in raw_tasks if isinstance(item, dict)] \
        if isinstance(raw_tasks, list) else []
    corrupt = _string_list(summary.get("corrupt"))
    needs_migration = _string_list(summary.get("needs_migration"))
    orphaned = _string_list(summary.get("orphaned"))
    if not tasks and not corrupt and not needs_migration and not orphaned:
        return ""

    lines = [RESUME_HEADER]
    for entry in tasks:
        lines.extend(_render_task(entry))
    if corrupt:
        lines.append(_bucket_line(
            CORRUPT_WARNING_LINE_TEMPLATE, corrupt))
    if needs_migration:
        lines.append(_bucket_line(
            NEEDS_MIGRATION_NOTE_LINE_TEMPLATE, needs_migration))
    if orphaned:
        lines.append(_bucket_line(
            ORPHANED_WARNING_LINE_TEMPLATE, orphaned))
    return "\n".join(lines)
