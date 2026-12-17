#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3 恢复摘要层（recovery）。

职责：
    把 SessionStart 恢复面收敛为 v3 任务级最小恢复摘要：每个未完成
    任务一个条目（task_id / goal / status / assure / final_review /
    runs / last_run_id / last_run_recorded_at / validation_status /
    validation_recorded_at / review_verdict / review_round /
    fix_rounds / resume / next_action），corrupt 任务目录显式报告。
    两个对外函数（签名与 v2.4 一致，钩子调用形状不变）：
      - build_recovery_summary(repo_root)：聚合恢复摘要 dict（冻结
        形状，见函数 docstring）；
      - render_resume_context(summary)：把摘要渲染为 resume context
        文本；无内容时返回 ""（钩子据此完全静默，零噪音）。

下一步动作词汇（恰六个，NEXT_ACTIONS 冻结，测试锚定）：
    waiting_user / wait / implement / validate / final_review /
    finish。映射见 next_action()（纯函数，优先级自上而下首中即返）。

last_run_after_validation(task_state)：
    「实施是否已越过最近一次验收」的单一判定出处——hooks/stop_gate
    的实施中放行与 next_action 的 validate 分支共用这一个助手，两处
    判定才一致。比较口径：workflow_runs 末项 recorded_at 与
    validation.recorded_at 各自解析为 datetime（带 Z 的先把 Z 换成
    +00:00）后比较；解析失败按 False 处理（守卫与恢复面都不因坏时
    间戳崩溃）。

§8.2 纯本地红线（沿袭）：
    本模块不调模型、不联网、不执行 implementation、不消耗 quota、
    无 git subprocess——只用 runtime.state 的本地文件读取面
    （discover_tasks / load_state），钩子 timeoutMs 5000 内可完成。

依赖：
    仅 Python 3 标准库（datetime）+ runtime.state，零第三方依赖，
    `python3 -S` 可运行，Python 3.7 兼容。
"""

from datetime import datetime

from runtime import state

# 摘要 goal 字段的截断长度（沿袭冻结值：120 字符，控制注入文本体积）
GOAL_TRUNCATE = 120

# corrupt 警告行里最多列出的目录名数（超出以 +N more 截断，保持单行）
MAX_CORRUPT_IDS_SHOWN = 5

# —— 下一步动作词汇（恰六个，逐字冻结，测试锚定） ——

NEXT_ACTION_WAITING_USER = "waiting_user"
NEXT_ACTION_WAIT = "wait"
NEXT_ACTION_IMPLEMENT = "implement"
NEXT_ACTION_VALIDATE = "validate"
NEXT_ACTION_FINAL_REVIEW = "final_review"
NEXT_ACTION_FINISH = "finish"

NEXT_ACTIONS = (
    NEXT_ACTION_WAITING_USER,
    NEXT_ACTION_WAIT,
    NEXT_ACTION_IMPLEMENT,
    NEXT_ACTION_VALIDATE,
    NEXT_ACTION_FINAL_REVIEW,
    NEXT_ACTION_FINISH,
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

# 各下一步动作的操作提示（<task_id> 由渲染层以实际任务 id 替换；
# 提示文案逐字冻结，测试锚定）
ACTION_HINT_TEMPLATES = {
    NEXT_ACTION_WAITING_USER:
        "Tell the user why the task is waiting; on their go-ahead run "
        "`wake <task_id> --resume` or `finish <task_id> cancel`.",
    NEXT_ACTION_WAIT:
        "A workflow run is in flight or has just finished: check it with "
        "GetWorkflowRun; when it has completed, read the full diff, "
        "re-run the verification, then validate <task_id> passed.",
    NEXT_ACTION_IMPLEMENT:
        "Finish the block spec, then `compile` and `launch`.",
    NEXT_ACTION_VALIDATE:
        "Inspect the full diff, re-run verification, then "
        "`validate <task_id> passed`.",
    NEXT_ACTION_FINAL_REVIEW:
        "Dispatch `glm-reviewer` once for the final review, then "
        "`review <task_id> <reviewer> <verdict>`.",
    NEXT_ACTION_FINISH:
        "Run `finish <task_id> complete`.",
}

# validate 提示的验收状态分叉（validation.status == "failed" 时的
# 逐字模板；未记录 → 保持 NEXT_ACTION_VALIDATE 的现有原文）
ACTION_HINT_VALIDATE_FAILED_TEMPLATE = (
    "Validation failed: write fix blocks and go back to implementation,"
    " or re-run the verification and validate <task_id> passed.")

# 终审进行中（review.verdict == "pending"）的逐字模板；其它情况保持
# NEXT_ACTION_FINAL_REVIEW 的现有提示
ACTION_HINT_FINAL_REVIEW_PENDING_TEMPLATE = (
    "The final review is in flight: wait for its result, then record"
    " it with review <task_id> <reviewer> <verdict>.")

# fix-first / rethink 裁决后的操作提示（裁决后不再提示重派 glm-
# reviewer——先修复 / 回分析重写块规格；两模板不带 <task_id> 占位，
# 直接使用）
ACTION_HINT_FIX_FIRST_TEMPLATE = (
    "The final review was fix-first: write the fix blocks, hand them "
    "to a new workflow, accept again, then dispatch a new glm-reviewer.")

ACTION_HINT_RETHINK_TEMPLATE = (
    "The final review was rethink: go back to analysis, write new "
    "block specs and hand them to a workflow.")

# 字段缺失 / 形状异常时的占位值（恢复层照实呈现不猜测）
FALLBACK_NO_GOAL = "(no goal)"
FALLBACK_UNKNOWN = "unknown"


# —— 纯函数助手 ——

def _section(value):
    """读取可能缺失的子块（缺失 / 非 dict → 空 dict，容忍形状异常）。"""
    return value if isinstance(value, dict) else {}


def _parse_iso(value):
    """ISO8601 字符串 → datetime（带 Z 的先把 Z 换成 +00:00）。

    仅用于内存内时间比较；非字符串 / 空串 / 解析失败 → None（调用方
    按 False 处理，恢复面与守卫不因坏时间戳崩溃）。
    """
    if not isinstance(value, str) or value == "":
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def last_run_after_validation(task_state) -> bool:
    """「实施是否已越过最近一次验收」（stop_gate 与 next_action 共用）。

    True = workflow_runs 非空，且（validation.recorded_at 为 None，或
    最后一次 run 的 recorded_at 晚于 validation.recorded_at）。最后一
    次 run 取账本末项（record_launch 恒按时间序追加，追加序 = 时间序，
    与摘要 last_run_id / last_run_recorded_at 同一项）；两个 ISO 字符
    串解析成 datetime 比较（带 Z 先换 +00:00）；任一侧解析失败按
    False 处理（守卫与恢复面都不因坏时间戳崩溃）。
    """
    if not isinstance(task_state, dict):
        return False
    runs = task_state.get("workflow_runs")
    if not isinstance(runs, list) or not runs:
        return False
    validation = _section(task_state.get("validation"))
    if validation.get("recorded_at") is None:
        return True
    run_recorded_at = _section(runs[-1]).get("recorded_at")
    validation_ts = _parse_iso(validation.get("recorded_at"))
    run_ts = _parse_iso(run_recorded_at)
    if validation_ts is None or run_ts is None:
        return False
    return run_ts > validation_ts


def next_action(task_state) -> str:
    """按 v3 任务状态 dict 判定下一步动作（纯函数，NEXT_ACTIONS 词汇）。

    优先级自上而下首中即返（R1 §7 冻结顺序）：
      1. status == "waiting_user" → waiting_user；
      2. last_run_after_validation 为 True（最后一次 run 晚于最近一次
         验收——工作流还在跑或刚收尾）→ wait；
      3. workflow_runs 为空 → implement（尚无实施 run，先补块规格再
         compile + launch）；
      4. validation.status != "passed" → validate；
      5. final_review 为 True 且（review.verdict != "ship" 或
         review.round != fix_rounds）→ 裁决分叉：fix-first / rethink →
         implement（先写修复块 / 回分析重写块规格，不再在未修复代码
         上重派终审）；pending / 无裁决 / 其它 → final_review；
      6. 否则 → finish。
    非 dict（不可能形状）→ implement（保守兜底）。
    """
    if not isinstance(task_state, dict):
        return NEXT_ACTION_IMPLEMENT
    if task_state.get("status") == "waiting_user":
        return NEXT_ACTION_WAITING_USER
    # 实施已越过最近一次验收 → 工作流在途或刚收尾，等待而非催验收
    if last_run_after_validation(task_state):
        return NEXT_ACTION_WAIT
    runs = task_state.get("workflow_runs")
    if not isinstance(runs, list) or not runs:
        return NEXT_ACTION_IMPLEMENT
    validation = _section(task_state.get("validation"))
    if validation.get("status") != "passed":
        return NEXT_ACTION_VALIDATE
    review = _section(task_state.get("review"))
    fix_rounds = task_state.get("fix_rounds")
    # final_review 为 False → 无独立终审义务，直接跳到 finish
    if task_state.get("final_review") is True \
            and (review.get("verdict") != "ship"
                 or review.get("round") != fix_rounds):
        # fix-first / rethink 裁决 → 回实施面（先修复 / 重写块规格），
        # 不再指向终审面（在未修复代码上重派终审只会空转并多计一轮
        # fix_rounds）——Q2
        if review.get("verdict") in ("fix-first", "rethink"):
            return NEXT_ACTION_IMPLEMENT
        return NEXT_ACTION_FINAL_REVIEW
    return NEXT_ACTION_FINISH


# —— 摘要条目构造（纯本地只读，容错读不抛） ——

def _summarize_task(dir_task_id, loaded):
    """把单个 v3 未完成任务的状态 dict 聚合为摘要条目（冻结键形状）。

    键恰为十五键：task_id / goal / status / assure / final_review /
    runs / last_run_id / last_run_recorded_at / validation_status /
    validation_recorded_at / review_verdict / review_round /
    fix_rounds / resume / next_action。

    task_id：load_state 已归一（raw["task_id"]），缺失 / 异常回退目录
    名；goal 截断 GOAL_TRUNCATE；runs 取 workflow_runs 长度；
    last_run_id / last_run_recorded_at 取账本末项（缺失 / 空账本 →
    None）；resume 块原样透传；next_action 经纯函数判定。
    """
    task_id = loaded.get("task_id")
    if not isinstance(task_id, str) or task_id == "":
        task_id = dir_task_id
    goal = loaded.get("goal")
    if not isinstance(goal, str):
        goal = ""
    runs = loaded.get("workflow_runs")
    run_count = len(runs) if isinstance(runs, list) else 0
    last_run = _section(runs[-1]) if run_count else {}
    validation = _section(loaded.get("validation"))
    review = _section(loaded.get("review"))
    return {
        "task_id": task_id,
        "goal": goal[:GOAL_TRUNCATE],
        "status": loaded.get("status"),
        "assure": loaded.get("assure"),
        "final_review": loaded.get("final_review"),
        "runs": run_count,
        "last_run_id": last_run.get("run_id"),
        "last_run_recorded_at": last_run.get("recorded_at"),
        "validation_status": validation.get("status"),
        "validation_recorded_at": validation.get("recorded_at"),
        "review_verdict": review.get("verdict"),
        "review_round": review.get("round"),
        "fix_rounds": loaded.get("fix_rounds"),
        "resume": loaded.get("resume"),
        "next_action": next_action(loaded),
    }


def build_recovery_summary(repo_root):
    """扫描账本根并聚合 SessionStart 恢复摘要（纯本地只读，零写副作用）。

    返回冻结形状（两键恒存在）：
      {"tasks":  [ 未完成任务条目（_summarize_task 冻结十五键）...
                   按 task_id 排序 ],
       "corrupt": [state.json 损坏 / 不可读的任务目录名，排序]}

    任务取 discover_tasks 的 active 桶（status ∈ {active,
    waiting_user}）；单任务在扫描与读取之间损坏 / 被移除（load_state
    抛 ValueError / OSError）→ 跳过该任务，不中断整体发现（宁可少报
    也不炸恢复路径）；corrupt 桶由 discover_tasks 显式报告，不在本
    函数二次补救。

    无任何任务与损坏文件（tasks_root 不存在 / 全为终态）→
    {"tasks": [], "corrupt": []}（render 据此返回 ""，钩子完全静默）。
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
        "corrupt": sorted(name for name, _reason in discovery["corrupt"]),
    }


# —— resume context 渲染 ——

def _action_hint(action, task_id):
    """取下一步动作的操作提示（<task_id> 以实际任务 id 替换）。

    词汇外动作 → None（渲染层据此省略提示行；NEXT_ACTIONS 冻结词汇
    内的动作恒有提示）。
    """
    template = ACTION_HINT_TEMPLATES.get(action)
    if not isinstance(template, str):
        return None
    return template.replace("<task_id>", task_id)


def _render_task(entry):
    """渲染单个任务的小节（冻结形态，每任务恰六行：空行 + 五行）。

    段序冻结：空行 / Task / Goal / Status / Next action / Hint。Next
    action 恒为 NEXT_ACTIONS 词汇逐字（测试锚定）；Hint 为对应操作
    提示（<task_id> 已替换为实际任务 id），implement 按裁决分叉
    （fix-first / rethink → 修复 / 回分析专模板，不带占位直接使用）、
    validate 按验收状态分叉（failed → 回实施面提示）、final_review
    按裁决分叉（pending → 终审进行中提示），其余保持现有提示（Q2）。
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
    hint = _action_hint(action, task_id)
    # validate 按验收状态分叉：failed → 回实施面提示（未记录保持现
    # 有原文）；implement 按裁决分叉：fix-first / rethink → 修复 /
    # 回分析专模板（无 <task_id> 占位，直接使用）；final_review 按
    # 裁决分叉：pending → 终审进行中提示（其它裁决保持现有提示）——Q2
    if action == NEXT_ACTION_IMPLEMENT \
            and entry.get("review_verdict") == "fix-first":
        hint = ACTION_HINT_FIX_FIRST_TEMPLATE
    elif action == NEXT_ACTION_IMPLEMENT \
            and entry.get("review_verdict") == "rethink":
        hint = ACTION_HINT_RETHINK_TEMPLATE
    elif action == NEXT_ACTION_VALIDATE \
            and entry.get("validation_status") == "failed":
        hint = ACTION_HINT_VALIDATE_FAILED_TEMPLATE.replace(
            "<task_id>", task_id)
    elif action == NEXT_ACTION_FINAL_REVIEW \
            and entry.get("review_verdict") == "pending":
        hint = ACTION_HINT_FINAL_REVIEW_PENDING_TEMPLATE.replace(
            "<task_id>", task_id)
    if hint is not None:
        lines.append(HINT_LINE_TEMPLATE % hint)
    return lines


def render_resume_context(summary):
    """把恢复摘要渲染为注入文本；无任何内容时返回 ""（钩子完全静默）。

    形态（v3 冻结）：
      - 首行逐字 RESUME_HEADER；
      - 每个未完成任务一小节（_render_task 六行形态）；
      - corrupt 非空 → 末尾单行 WARNING（目录名超 5 个以 +N more
        截断）。仅 corrupt 有内容时同样输出（损坏 state.json 不得在
        恢复面静默消失——discover_tasks 显式报告契约的消费端）。
    summary 非 dict / 无任务且无 corrupt → ""。
    """
    if not isinstance(summary, dict):
        return ""
    raw_tasks = summary.get("tasks")
    tasks = [item for item in raw_tasks if isinstance(item, dict)] \
        if isinstance(raw_tasks, list) else []
    raw_corrupt = summary.get("corrupt")
    corrupt = [name for name in raw_corrupt if isinstance(name, str)
               and name] if isinstance(raw_corrupt, list) else []
    if not tasks and not corrupt:
        return ""

    lines = [RESUME_HEADER]
    for entry in tasks:
        lines.extend(_render_task(entry))

    if corrupt:
        shown_ids = corrupt[:MAX_CORRUPT_IDS_SHOWN]
        suffix = ""
        if len(corrupt) > len(shown_ids):
            suffix = CORRUPT_MORE_SUFFIX_TEMPLATE \
                % (len(corrupt) - len(shown_ids))
        lines.append(
            CORRUPT_WARNING_LINE_TEMPLATE
            % (len(corrupt), ", ".join(shown_ids), suffix))

    return "\n".join(lines)
