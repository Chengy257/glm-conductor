#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3 任务运行时状态层（state.json）。

职责：
    管理 v3 任务的确定性状态文件 `.glm-conductor/tasks/<task-id>/state.json`：
      - 定位：tasks_root / task_dir / state_path 三个纯路径函数；
      - 构造：new_task_state() 构造 v3 完整状态 dict（只构造不校验，
        调用方负责 validate_state）；
      - 校验：validate_state() 返回英文错误列表（空列表 = 合法，不抛
        异常）；blocks 数组逐节点经 runtime.work_unit.validate_node 校验
        （错误前缀 blocks[i].），整图经 runtime.dependency.graph_errors
        校验（nodes[i] 路径改写为 blocks[i] 路径）；
      - 保存 / 读取：save_state() 先校验，再在 <state.json>.lock 独占
        锁内严格重读盘上现状、过状态转换门后经 runtime.durable_io
        原子写（每次调用唯一临时名 + os.replace + PermissionError 有
        界重试），并按顶层状态转换表（TASK_TRANSITIONS）拒绝非法
        迁移——终态不得静默重开；load_state() 只归一 task_id，
        JSON 损坏抛 ValueError 不静默；
      - 状态事务：update_task_state() 是 per-task 状态事务原语——
        durable_io 独占锁内严格重读当前字节（缺失仅在显式允许处放
        行；JSON 损坏 / 任务标识错位 / schema 残缺一律 ValueError，
        损坏盘面绝不被覆盖），对新鲜 state 施加操作专属变更后再过转
        换门、全量校验、原子替换。锁内零 git / 子进程 I/O（慢观察一律
        锁外取快照、锁内应用）；save_state 与 update_task_state 共用
        同一把锁且各为单锁单事务（绝不嵌套取锁）；journal 事件仅在状
        态提交成功并释放锁后追加——状态与账本是两个文件，跨文件非
        ACID（崩溃窗口如实存在，绝不宣称多文件原子性）；
      - 发现：discover_tasks() 对 tasks_root 全部子目录四分类
        (active / terminal / corrupt / orphaned)；find_active_tasks()
        保留为兼容 helper；
      - 仓库根绑定（RB-2）：bind_repository_root() 写入 /
        new_task_state(repository_root=...) 构造期绑定 /
        bound_repository_root() 容错读 / resolve_repository_root()
        解析生效根（绑定优先，缺省回退账本根）。

v3 顶层 schema（validate_state 的权威规则）：
    必填顶层键恰为十四键：task_id / goal / repository / blocks /
    status / assure / final_review / fix_rounds / workflow_runs /
    validation / review / resume / worker_model /
    auto_approve_workflow；未知顶层键忽略（向前兼容）。交叉约束：
    assure="strict" 时 final_review 必须 True。

durable status 恰为五态：
    active / waiting_user / completed / cancelled / failed；
    终态 = completed / cancelled / failed，终态不得静默重开
    （v3 无显式重开通道——终态任务归档处置，本层不提供重开 API）。

路径布局：
    <repo_root>/.glm-conductor/tasks/<task-id>/state.json
    与 runtime.journal 管理的 events.jsonl 同处一个任务目录，各管各的
    文件。

依赖：
    仅 Python 3 标准库（json / os / pathlib / re）
    + runtime.work_unit（静态节点 validate_node；本模块单向导入它，
      它不导入本模块，无循环导入）
    + runtime.dependency（图校验 graph_errors；同上）
    + runtime.durable_io（共享原子写原语 atomic_write_json + 独占锁
      exclusive_lock 与锁名常量 LOCK_SUFFIX；它不导入 runtime 包内任
      何模块，无循环导入）
    + runtime.messages（盘面拒绝消息常量与 STRUCTURAL_STATE_ERROR_
      PREFIXES 结构性分类锚），
    零第三方依赖，`python3 -S` 可运行。
"""

import json
import os
import pathlib
import re

from runtime import messages
from runtime.dependency import graph_errors
from runtime.durable_io import (LOCK_SUFFIX, atomic_write_json,
                                exclusive_lock)
from runtime.work_unit import validate_node

# —— 路径常量与定位 ——

# 仓库根下运行时目录名
TASKS_DIRNAME = ".glm-conductor"
# 任务状态文件名（位于 tasks/<task-id>/ 之下）
STATE_FILENAME = "state.json"

# —— 词汇表常量（枚举校验用）——

# 任务全生命周期状态（v3 恰为五态；终态不得静默重开）
TASK_STATUSES = ("active", "waiting_user", "completed", "cancelled", "failed")
# 终态：discover_tasks 归入 terminal 桶（find_active_tasks 不返回）
TERMINAL_STATUSES = ("completed", "cancelled", "failed")
# 保障级别两档（strict 交叉约束：final_review 必须 True）
ASSURE_LEVELS = ("standard", "strict")
# 任务级 validation.status 词汇
VALIDATION_STATUSES = ("passed", "failed")
# 任务级 review.verdict 词汇
REVIEW_VERDICTS = ("ship", "fix-first", "rethink")
# workflow_runs 条目 kind 词汇（implement 实施 / fix 修复）
RUN_KINDS = ("implement", "fix")
# resume.mode 词汇（manual 缺省 / auto 显式授权自动唤醒恢复）
RESUME_MODES = ("manual", "auto")
# resume.automation_state 词汇（none 未武装 / armed 已武装 / fired 已触发）
AUTOMATION_STATES = ("none", "armed", "fired")

# 顶层状态转换表：键 = 旧 status，值 = 允许的直接后继（终态无表项 =
# 不接受任何转换——终态不得静默重开）。save_state 与 update_task_
# state 据此拒绝非法迁移；旧 == 新（无转换）放行。
TASK_TRANSITIONS = {
    "active": ("waiting_user", "completed", "cancelled", "failed"),
    "waiting_user": ("active", "completed", "cancelled", "failed"),
}

# 任务标识键：v3 只认 task_id（旧键名归一面随 v2 schema 退役）
TASK_ID_KEYS = ("task_id",)

# task_id 合法格式：字母数字开头，仅含字母数字与连字符
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*$")

# 必填顶层键（缺一即非法；未知顶层键忽略，向前兼容）
_REQUIRED_TOP_KEYS = (
    "task_id", "goal", "repository", "blocks", "status", "assure",
    "final_review", "fix_rounds", "workflow_runs", "validation",
    "review", "resume", "worker_model", "auto_approve_workflow")

# workflow_runs 条目的恰四键
_WORKFLOW_RUN_KEYS = ("run_id", "kind", "resumed_from", "recorded_at")

# validation（恰五键）/ review（恰五键）/ resume（恰七键）
_VALIDATION_KEYS = ("status", "change_id", "summary", "commands",
                    "recorded_at")
_REVIEW_KEYS = ("reviewer", "verdict", "change_id", "findings", "round")
_RESUME_KEYS = ("mode", "max", "count", "automation_id", "wake_at",
                "armed_at", "automation_state")


# —— 路径定位 ——

def tasks_root(repo_root) -> pathlib.Path:
    """返回运行时任务根目录 <repo_root>/.glm-conductor/tasks。"""
    return pathlib.Path(repo_root) / TASKS_DIRNAME / "tasks"


def task_dir(repo_root, task_id) -> pathlib.Path:
    """返回单个任务目录 <repo_root>/.glm-conductor/tasks/<task-id>。"""
    return tasks_root(repo_root) / str(task_id)


def state_path(repo_root, task_id) -> pathlib.Path:
    """返回任务状态文件路径 <repo_root>/.glm-conductor/tasks/<task-id>/state.json。"""
    return task_dir(repo_root, task_id) / STATE_FILENAME


# —— 任务标识归一 ——

def normalize_task_id(raw: dict) -> str:
    """从状态 dict 归一任务标识，返回 task_id 字符串。

    只认 task_id 键：缺失、非 str、空串 → ValueError（沿用现有消息
    常量；TASK_ID_KEYS 恰单键，旧键名归一面随 v2 schema 退役）。
    """
    if not isinstance(raw, dict):
        raise ValueError(messages.STATE_NORMALIZE_NOT_DICT)
    if "task_id" not in raw:
        raise ValueError(
            messages.STATE_NORMALIZE_MISSING_KEY % ", ".join(TASK_ID_KEYS))
    value = raw["task_id"]
    if not isinstance(value, str) or value == "":
        raise ValueError(
            messages.STATE_NORMALIZE_EMPTY_VALUE % TASK_ID_KEYS[0])
    return value


# —— 校验 ——

def _enum_error(path, value, allowed):
    """构造枚举取值错误的英文消息（含字段路径与合法取值清单）。"""
    return messages.STATE_ENUM_ERROR % (path, value, ", ".join(allowed))


def _str_list_errors(path, value):
    """校验「字符串数组」：值必须是 list 且每项为非空 str。"""
    if not isinstance(value, list):
        return [messages.STATE_STR_LIST_NOT_ARRAY % path]
    errors = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or item == "":
            errors.append(messages.STATE_STR_LIST_ITEM_EMPTY % (path, index))
    return errors


def _require_bool(path, value, message):
    """校验 bool（True/False 均合法；非 bool → [message]）。"""
    if not isinstance(value, bool):
        return [message]
    return []


def _require_nonneg_int(path, value, message, allow_none=False):
    """校验 >= 0 的整数（bool 不算——bool 是 int 子类，True/False
    不得充当计数）。

    allow_none=True 时额外放行 None（如 review.round 的未记录态）。
    """
    if value is None and allow_none:
        return []
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return [message]
    return []


def _validate_repository(repository):
    """校验必填顶层 repository 块（任务绑定的仓库根）。

    root 为唯一必填子键（非空 str）；未知子键忽略（向前兼容）。
    """
    if not isinstance(repository, dict):
        return [messages.STATE_REPOSITORY_NOT_OBJECT]
    root = repository.get("root")
    if not isinstance(root, str) or root == "":
        return [messages.STATE_REPOSITORY_ROOT_EMPTY]
    return []


def _validate_blocks(blocks) -> "list[str]":
    """校验 blocks 数组（静态节点逐项 + 整图，错误带 blocks[i] 路径）。

    两层校验（聚合全部，不短路）：
      - 逐节点：runtime.work_unit.validate_node，错误统一加
        "blocks[i]." 节点路径前缀；
      - 整图：runtime.dependency.graph_errors（重复 id / 缺失依赖 /
        自依赖 / 环），消息内 nodes[i] 路径改写为 blocks[i]；不含节点
        下标的整图消息（如环成员清单）加 "blocks." 前缀。
    blocks 允许为空数组。
    """
    if not isinstance(blocks, list):
        return [messages.STATE_BLOCKS_NOT_ARRAY]
    errors = []
    for index, node in enumerate(blocks):
        errors.extend(
            "blocks[%d].%s" % (index, node_error)
            for node_error in validate_node(node))
    for graph_error in graph_errors(blocks):
        rewritten = graph_error.replace("nodes[", "blocks[")
        if not rewritten.startswith("blocks["):
            rewritten = "blocks." + rewritten
        errors.append(rewritten)
    return errors


def _validate_workflow_runs(runs) -> "list[str]":
    """校验 workflow_runs 数组（v3 实施 run 记账：每条恰四键）。

    每个元素必须是 dict 且恰含四键：run_id（非空 str）/
    kind（∈ RUN_KINDS）/ resumed_from（None 或非空 str）/
    recorded_at（非空 str）。
    """
    if not isinstance(runs, list):
        return [messages.STATE_WORKFLOW_RUNS_NOT_ARRAY]
    errors = []
    for index, run in enumerate(runs):
        if not isinstance(run, dict):
            errors.append(
                messages.STATE_WORKFLOW_RUNS_ENTRY_INVALID % index)
            continue
        if sorted(run.keys()) != sorted(_WORKFLOW_RUN_KEYS):
            errors.append(
                messages.STATE_WORKFLOW_RUNS_ENTRY_KEYS
                % (index, ", ".join(_WORKFLOW_RUN_KEYS)))
        for key in ("run_id", "recorded_at"):
            value = run.get(key)
            if not isinstance(value, str) or value == "":
                errors.append(
                    messages.STATE_WORKFLOW_RUNS_FIELD_EMPTY
                    % (index, key))
        if run.get("kind") not in RUN_KINDS:
            errors.append(_enum_error(
                "workflow_runs[%d].kind" % index, run.get("kind"),
                RUN_KINDS))
        resumed_from = run.get("resumed_from")
        if resumed_from is not None and (
                not isinstance(resumed_from, str) or resumed_from == ""):
            errors.append(
                messages.STATE_WORKFLOW_RUNS_FIELD_NULLABLE
                % (index, "resumed_from"))
    return errors


def _validate_validation(validation) -> "list[str]":
    """校验任务级 validation 记录（v3：恰五键闭合形状）。

    恰含五键：status（None 或 ∈ passed/failed）/ change_id（None 或
    非空 str）/ summary（None 或非空 str）/ commands（None 或非空
    字符串数组，允许空数组）/ recorded_at（None 或非空 str）。
    """
    if not isinstance(validation, dict):
        return [messages.STATE_VALIDATION_NOT_OBJECT]
    errors = []
    if sorted(validation.keys()) != sorted(_VALIDATION_KEYS):
        errors.append(
            messages.STATE_VALIDATION_KEYS_MISMATCH
            % ", ".join(_VALIDATION_KEYS))
    status = validation.get("status")
    if status is not None and status not in VALIDATION_STATUSES:
        errors.append(_enum_error(
            "validation.status", status, VALIDATION_STATUSES))
    for key in ("change_id", "summary", "recorded_at"):
        if key in validation:
            value = validation[key]
            if value is not None and (
                    not isinstance(value, str) or value == ""):
                errors.append(
                    messages.STATE_VALIDATION_FIELD_INVALID % key)
    if "commands" in validation and validation["commands"] is not None:
        errors.extend(
            _str_list_errors("validation.commands", validation["commands"]))
    return errors


def _validate_review(review) -> "list[str]":
    """校验任务级 review 记录（v3：恰五键闭合形状）。

    恰含五键：reviewer（None 或非空 str）/ verdict（None 或 ∈
    ship/fix-first/rethink）/ change_id（None 或非空 str）/
    findings（None 或非空 str）/ round（None 或 int >= 0，bool 不算）。
    """
    if not isinstance(review, dict):
        return [messages.STATE_REVIEW_NOT_OBJECT]
    errors = []
    if sorted(review.keys()) != sorted(_REVIEW_KEYS):
        errors.append(
            messages.STATE_REVIEW_KEYS_MISMATCH
            % ", ".join(_REVIEW_KEYS))
    verdict = review.get("verdict")
    if verdict is not None and verdict not in REVIEW_VERDICTS:
        errors.append(_enum_error("review.verdict", verdict,
                                  REVIEW_VERDICTS))
    for key in ("reviewer", "change_id", "findings"):
        if key in review:
            value = review[key]
            if value is not None and (
                    not isinstance(value, str) or value == ""):
                errors.append(messages.STATE_REVIEW_FIELD_INVALID % key)
    errors.extend(_require_nonneg_int(
        "review.round", review.get("round"),
        messages.STATE_REVIEW_ROUND_INVALID,
        allow_none=True))
    return errors


def _validate_resume(block) -> "list[str]":
    """校验 resume 块（v3 恰七键闭合形状：模式 + 预算 + 自动唤醒）。

    恰含七键：mode ∈ RESUME_MODES / max 与 count（int，bool 不算，
    >= 0，且 count <= max）/ automation_id / wake_at / armed_at
    （None 或非空 str）/ automation_state ∈ AUTOMATION_STATES。
    """
    if not isinstance(block, dict):
        return [messages.STATE_RESUME_NOT_OBJECT]
    errors = []
    if sorted(block.keys()) != sorted(_RESUME_KEYS):
        errors.append(
            messages.STATE_RESUME_KEYS_MISMATCH
            % ", ".join(_RESUME_KEYS))
    mode = block.get("mode")
    if mode not in RESUME_MODES:
        errors.append(_enum_error("resume.mode", mode, RESUME_MODES))
    def _valid_count(value):
        return (not isinstance(value, bool) and isinstance(value, int)
                and value >= 0)
    for key in ("max", "count"):
        if not _valid_count(block.get(key)):
            errors.append(messages.STATE_RESUME_COUNT_INVALID % key)
    count = block.get("count")
    mx = block.get("max")
    if _valid_count(count) and _valid_count(mx) and count > mx:
        errors.append(
            messages.STATE_RESUME_BUDGET_INVARIANT % (count, mx))
    for key in ("automation_id", "wake_at", "armed_at"):
        value = block.get(key)
        if value is not None and (
                not isinstance(value, str) or value == ""):
            errors.append(
                messages.STATE_RESUME_AUTOMATION_FIELD_INVALID % key)
    automation_state = block.get("automation_state")
    if automation_state not in AUTOMATION_STATES:
        errors.append(_enum_error(
            "resume.automation_state", automation_state,
            AUTOMATION_STATES))
    return errors


def _validate_worker_model(model_id) -> "list[str]":
    """校验顶层 worker_model 键（v3 必填：provider 全限定模型 id）。

    非空 str、无空白、含 '/'；本层只收形状，绝不查宿主模型面——
    对账（configured 集合核对）归消费点。
    """
    if not isinstance(model_id, str) or model_id == "" \
            or any(ch.isspace() for ch in model_id) or "/" not in model_id:
        return [messages.STATE_WORKER_MODEL_INVALID]
    return []


def _validate_auto_approve(value) -> "list[str]":
    """校验顶层 auto_approve_workflow 键：必须为 bool。"""
    if not isinstance(value, bool):
        return [messages.STATE_AUTO_APPROVE_INVALID]
    return []


def validate_state(state) -> "list[str]":
    """校验 v3 状态 dict，返回错误消息列表（英文，含字段路径）。

    空列表 = 合法；不抛异常；state 非 dict → ["state must be a JSON
    object"]。必填顶层键（_REQUIRED_TOP_KEYS）恰为十四键；未知顶层
    键忽略（向前兼容）。交叉约束：assure="strict" 时 final_review
    必须 True。
    """
    if not isinstance(state, dict):
        return [messages.STATE_NOT_OBJECT]
    errors = []

    # 必填顶层键
    for key in _REQUIRED_TOP_KEYS:
        if key not in state:
            errors.append(messages.STATE_MISSING_REQUIRED_KEY % key)

    # task_id 非空 str 且匹配格式
    if "task_id" in state:
        task_id = state["task_id"]
        if not isinstance(task_id, str) or task_id == "":
            errors.append(messages.STATE_TASK_ID_EMPTY)
        elif not _TASK_ID_RE.match(task_id):
            errors.append(messages.STATE_TASK_ID_FORMAT % task_id)

    # goal 非空 str
    if "goal" in state:
        goal = state["goal"]
        if not isinstance(goal, str) or goal == "":
            errors.append(messages.STATE_GOAL_EMPTY)

    # repository（必填仓库根绑定块）
    if "repository" in state:
        errors.extend(_validate_repository(state["repository"]))

    # blocks（静态节点逐项 + 整图，错误带 blocks[i] 节点路径）
    if "blocks" in state:
        errors.extend(_validate_blocks(state["blocks"]))

    # status ∈ 五态
    if "status" in state:
        status = state["status"]
        if status not in TASK_STATUSES:
            errors.append(_enum_error("status", status, TASK_STATUSES))

    # assure ∈ 两级
    if "assure" in state:
        assure = state["assure"]
        if assure not in ASSURE_LEVELS:
            errors.append(_enum_error("assure", assure, ASSURE_LEVELS))

    # final_review 必须 bool
    if "final_review" in state:
        errors.extend(_require_bool(
            "final_review", state["final_review"],
            messages.STATE_FINAL_REVIEW_INVALID))

    # fix_rounds：int（bool 不算）且 >= 0
    if "fix_rounds" in state:
        errors.extend(_require_nonneg_int(
            "fix_rounds", state["fix_rounds"],
            messages.STATE_FIX_ROUNDS_INVALID))

    # workflow_runs（v3 实施 run 记账）
    if "workflow_runs" in state:
        errors.extend(_validate_workflow_runs(state["workflow_runs"]))

    # validation / review / resume（闭合块形状）
    if "validation" in state:
        errors.extend(_validate_validation(state["validation"]))
    if "review" in state:
        errors.extend(_validate_review(state["review"]))
    if "resume" in state:
        errors.extend(_validate_resume(state["resume"]))

    # worker_model（必填，provider 全限定形状）
    if "worker_model" in state:
        errors.extend(_validate_worker_model(state["worker_model"]))

    # auto_approve_workflow（必须 bool）
    if "auto_approve_workflow" in state:
        errors.extend(
            _validate_auto_approve(state["auto_approve_workflow"]))

    # 交叉约束：strict 保障级别强制终审
    if state.get("assure") == "strict" and state.get("final_review") is not True:
        errors.append(messages.STATE_ASSURE_STRICT_FINAL_REVIEW_REQUIRED)

    return errors


# —— 构造 ——

def new_task_state(task_id, goal, *, repository_root, blocks=(),
                   assure="standard", final_review=True, worker_model,
                   auto_approve_workflow=True, resume=None) -> dict:
    """构造带默认值的 v3 完整状态 dict（只构造不校验）。

    参数：
      - task_id / goal：任务标识与目标（原样写入，合法性归
        validate_state）；
      - repository_root（关键字专用，必填）：经 bind_repository_root
        归一为绝对路径写入顶层 "repository" 块；
      - blocks：静态块节点 dict 列表（runtime.work_unit.new_node
        产物），浅拷贝为 list；非 list/tuple 抛 TypeError；
      - assure：保障级别（∈ ASSURE_LEVELS，缺省 "standard"）；
      - final_review：终审开关（缺省 True；strict 级别要求 True——
        交叉约束由 validate_state 收口）；
      - worker_model（关键字专用，必填）：provider 全限定模型 id；
      - auto_approve_workflow：任务级工作流提交免确认授权（缺省
        True）；构造恒写键（v3 中它是必填顶层键）；
      - resume：None → 手动模式零预算初始块；dict → 取其 mode
        （缺省 "manual"）与 max（缺省 0），count 初始 0、三个
        automation 字段 None、automation_state 初始 "none"。

    构造结果恒含 validation / review（五键全 null 未记录态）、
    workflow_runs（[]）与 fix_rounds（0）。
    """
    if not isinstance(blocks, (list, tuple)):
        raise TypeError(
            messages.STATE_NEW_TASK_BLOCKS_TYPE % type(blocks).__name__)
    if resume is not None and not isinstance(resume, dict):
        raise TypeError(
            messages.STATE_NEW_TASK_RESUME_TYPE % type(resume).__name__)
    resume_block = {"mode": "manual", "max": 0}
    if resume is not None:
        resume_block = {
            "mode": resume.get("mode", "manual"),
            "max": resume.get("max", 0),
        }
    st = {
        "task_id": task_id,
        "goal": goal,
        "repository": {},
        "blocks": list(blocks),
        "status": "active",
        "assure": assure,
        "final_review": final_review,
        "fix_rounds": 0,
        "workflow_runs": [],
        # 任务级最小验证记录：五键全 null = 未记录
        "validation": {
            "status": None,
            "change_id": None,
            "summary": None,
            "commands": None,
            "recorded_at": None,
        },
        "review": {
            "reviewer": None,
            "verdict": None,
            "change_id": None,
            "findings": None,
            "round": None,
        },
        # resume 块（v3 初始形状：manual 零预算 + 未武装）
        "resume": {
            "mode": resume_block["mode"],
            "max": resume_block["max"],
            "count": 0,
            "automation_id": None,
            "wake_at": None,
            "armed_at": None,
            "automation_state": "none",
        },
        "worker_model": worker_model,
        "auto_approve_workflow": auto_approve_workflow,
    }
    bind_repository_root(st, repository_root)
    return st


# —— 任务仓库根绑定（RB-2，签名不变） ——

def bind_repository_root(st, repo_root) -> dict:
    """为任务绑定仓库根（RB-2），就地写入并返回同一 dict。

    - 归一口径：root 恒存为 str(Path(repo_root).resolve())（相对路径
      → 绝对路径；Windows 反斜杠原样保留，JSON 转义由落盘层负责）。
      先 os.path.abspath 后 resolve：Python 3.7 的 Windows resolve()
      对不存在的相对路径不做绝对化（3.8 起 bpo-37834 才修复），abspath
      前置保证「相对 → 绝对」在 3.7/3.8+ 行为一致；对已存在的绝对路径
      两者完全等价（resolve 仍做符号链接归一）。
    - repository 块缺失 / 形状异常时按需重建；
    - 非法输入（空串、非 str/Path 路径类型）→ ValueError（先校验后
      修改，失败零副作用）；
    - 调用方负责 save_state（本函数不触碰磁盘）。
    """
    if isinstance(repo_root, pathlib.Path):
        resolved = pathlib.Path(os.path.abspath(str(repo_root))).resolve()
    elif isinstance(repo_root, str) and repo_root != "":
        resolved = pathlib.Path(os.path.abspath(repo_root)).resolve()
    else:
        raise ValueError(
            messages.STATE_BIND_REPO_ROOT_INVALID % (repo_root,))
    repository = st.get("repository")
    if not isinstance(repository, dict):
        repository = {}
        st["repository"] = repository
    repository["root"] = str(resolved)
    return st


def bound_repository_root(task_state):
    """读取任务绑定的仓库根（RB-2），返回字符串或 None。

    合法绑定（repository.root 为非空 str）→ 返回该字符串；任务未绑定 /
    repository 缺失或非 dict / root 缺失或形状非法 → None。本函数是
    容错读（手写 state.json 的形状异常不炸消费方），形状纠错归
    validate_state。
    """
    if not isinstance(task_state, dict):
        return None
    repository = task_state.get("repository")
    if not isinstance(repository, dict):
        return None
    root = repository.get("root")
    if isinstance(root, str) and root != "":
        return root
    return None


def resolve_repository_root(task_state, fallback_root) -> str:
    """解析任务的生效仓库根（RB-2）：绑定优先，未绑定回退 fallback_root。

    fallback_root 通常是账本根（任务账本所在目录）——未绑定任务在其上
    求值 git，行为与单仓时代完全一致；绑定任务返回其归一后的绑定根
    （原字符串，不做二次解析）。
    """
    bound = bound_repository_root(task_state)
    return fallback_root if bound is None else bound


# —— 保存 / 读取 ——

def _transition_errors(previous, new_status):
    """按 TASK_TRANSITIONS 校验一次 status 迁移，非法时抛 ValueError。

    规则（save_state 与 update_task_state 共用）：
      - previous 为 None（首存，无盘上状态）→ 无转换可言，放行；
      - 旧 == 新（无转换）→ 放行；
      - 终态（completed / cancelled / failed）无表项 → 任何变化拒绝
        ——终态不得静默重开；
      - 其余：新 status 必须在 TASK_TRANSITIONS.get(旧 status, ()) 内。
    previous 为盘上已加载的状态 dict（不存在为 None）；其 JSON 损坏由
    load_state 抛 ValueError，自然向上传播，不覆盖损坏文件。
    """
    if previous is None:
        return  # 首存：无盘上旧状态，无转换可言
    old_status = previous.get("status")
    if old_status == new_status:
        return  # 无转换，放行
    allowed = TASK_TRANSITIONS.get(old_status, ())
    if new_status not in allowed:
        targets = ", ".join(allowed) if allowed \
            else messages.STATE_TRANSITION_NO_TARGETS
        raise ValueError(
            messages.STATE_TRANSITION_DISALLOWED
            % (old_status, new_status, old_status, targets))


# —— per-task 状态事务 ——

def _state_lock_path(repo_root, task_id) -> pathlib.Path:
    """返回任务 state.json 的 durable_io 独占锁路径（<state.json>.lock，
    与目标同目录——与 durable_io.atomic_update_json 的锁命名同一约定）。
    全部状态变更入口（save_state / update_task_state）共用这一把锁，
    单锁单事务、绝不嵌套取锁。"""
    path = state_path(repo_root, task_id)
    return pathlib.Path(str(path) + LOCK_SUFFIX)


def _transaction_state(repo_root, task_id, *, allow_missing) -> "dict | None":
    """事务内严格重读当前盘上 state（仅供独占锁持有方调用）。

    锁内严格读口径（「损坏不被覆盖」不变式的读取侧收口）：
      - state.json 缺失 → None 仅当 allow_missing=True（显式允许首存 /
        创建的入口才可放行缺失），否则 ValueError；
      - JSON 损坏 / 任务标识归一失败 → ValueError（load_state 不静默，
        绝不以默认值顶替）；
      - 任务身份校验：盘上内容归一标识必须等于目标 task_id（目录与
        内容错位的账本拒绝作为事务基底）；
      - schema 校验：validate_state 非空即 ValueError——schema 残缺的
        盘面绝不作为事务基底，也绝不被整体态默认值静默覆盖。
    """
    current = load_state(repo_root, task_id)
    if current is None:
        if allow_missing:
            return None
        raise ValueError(messages.STATE_TX_TASK_MISSING % task_id)
    disk_id = normalize_task_id(current)
    if disk_id != task_id:
        raise ValueError(
            messages.STATE_TX_ID_MISMATCH % (disk_id, task_id))
    errors = validate_state(current)
    if errors:
        raise ValueError(
            messages.STATE_TX_SCHEMA_INVALID % "; ".join(errors))
    return current


def _transaction_commit(path, task_id, new_state) -> pathlib.Path:
    """事务内提交：全量校验 + 内容身份复核 + 原子替换（仅供锁持有方）。

    - validate_state 非空 → ValueError（零副作用，盘面不被触碰）；
    - new_state["task_id"] 必须等于事务目标 task_id；
    - atomic_write_json 原子替换（唯一临时名 + os.replace）。
    锁内只做纯内存校验与写盘，绝不执行 git / 子进程等慢 I/O——慢观
    察一律锁外取快照，锁内基于新鲜 state 应用。
    """
    errors = validate_state(new_state)
    if errors:
        raise ValueError(messages.STATE_SAVE_INVALID % "; ".join(errors))
    if new_state.get("task_id") != task_id:
        raise ValueError(
            messages.STATE_TX_NEW_TASK_ID_MISMATCH
            % (new_state.get("task_id"), task_id))
    atomic_write_json(path, new_state, sort_keys=False)
    return path


def update_task_state(repo_root, task_id, mutate, *,
                      allow_missing=False) -> dict:
    """per-task 读-改-校验-写状态事务原语。

    单锁单事务（本函数是唯一锁持有者，绝不嵌套取锁）：
      1. 取目标 state.json 的 durable_io 独占锁（<state.json>.lock）；
      2. 锁内严格重读当前字节（_transaction_state：缺失仅在
         allow_missing=True 时放行；JSON 损坏 / 任务标识错位 / schema
         残缺一律 ValueError——损坏盘面绝不被覆盖）；
      3. mutate(current) 对新鲜 state 施加操作专属变更——current 为
         盘上 state dict（allow_missing=True 且缺失时为 None）。mutate
         必须是纯内存函数并返回完整新 state dict：锁内零 git / 子进程
         I/O，也绝不调用 save_state / update_task_state（独占锁不可
         重入，嵌套取锁会有界等待至 LockBusyError）；慢观察（git 快照
         等）一律锁外先取；
      4. 转换门：_transition_errors(盘上现状, 新 status)——旧 == 新
         （同态含同终态重放）幂等放行；终态任何变化拒绝，绝不静默
         重开；
      5. _transaction_commit：全量校验 + 内容身份复核 + 原子替换；
      6. 释放锁，返回新 state。

    journal 事件由调用方在本函数成功返回（提交成功）后追加——状态与
    账本跨文件非 ACID（崩溃窗口如实存在）。锁忙超时（默认 10 秒）以
    durable_io.LockBusyError 原样上抛（确定型失败，绝不无限等待）。
    """
    path = state_path(repo_root, task_id)
    with exclusive_lock(_state_lock_path(repo_root, task_id)):
        current = _transaction_state(repo_root, task_id,
                                     allow_missing=allow_missing)
        new_state = mutate(current)
        if not isinstance(new_state, dict):
            raise ValueError(
                messages.STATE_TX_MUTATE_RETURN_INVALID
                % type(new_state).__name__)
        _transition_errors(current, new_state.get("status"))
        _transaction_commit(path, task_id, new_state)
    return new_state


def save_state(repo_root, state, *, task_id=None) -> pathlib.Path:
    """校验并原子保存状态文件，返回最终路径。

    - validate_state 有错误 → ValueError（错误清单拼接）；
    - 写入路径的 task_id 取参数 task_id，否则取 state["task_id"]；
    - 目录/内容一致性：显式 task_id 参数非 None 时必须等于
      state["task_id"]，不一致 → ValueError（目录与内容的任务标识
      必须一致；如需迁移请以内容 ID 为准重建目录）；
    - per-task 事务：先取 <state.json>.lock 独占锁，锁内严格重读盘上
      现状（缺失视为首存放行；JSON 损坏 / 任务标识错位 / schema 残缺
      一律 ValueError——损坏盘面绝不被覆盖），再过状态转换门
      （TASK_TRANSITIONS；终态一律不得静默重开；旧 == 新同态重放放
      行），最后原子替换落盘并释放锁；
    - 本函数是「整体态替换」语义：写入调用方提供的完整 state（过期
      整态 dict 会覆盖盘上无关新字段——字段级并发安全必须走
      update_task_state 的读-改-写事务）；
    - 目录不存在自动创建（durable_io 负责）；
    - 原子写：复用 runtime.durable_io.atomic_write_json——每次调用
      唯一临时名 + os.replace，UTF-8、ensure_ascii=False、缩进 2、
      固定 \n 换行，PermissionError 有界重试；读方永不见撕裂文件；
    - 锁忙超时（默认 10 秒）以 durable_io.LockBusyError 原样上抛。
    """
    errors = validate_state(state)
    if errors:
        raise ValueError(messages.STATE_SAVE_INVALID % "; ".join(errors))
    tid = task_id if task_id is not None else state["task_id"]
    # 目录 task_id 与内容 task_id 必须一致——显式 task_id 与
    # state["task_id"] 不一致即拒绝，防止任务目录与 state.json 内容错位
    if task_id is not None and task_id != state.get("task_id"):
        raise ValueError(
            messages.STATE_SAVE_DIR_ID_MISMATCH
            % (task_id, state.get("task_id")))
    path = state_path(repo_root, tid)
    # 事务：转换门与落盘在同一把独占锁内完成（锁内严格重读——盘上
    # 损坏 / 错位 / schema 残缺在此抛 ValueError，不会被覆盖）
    with exclusive_lock(_state_lock_path(repo_root, tid)):
        current = _transaction_state(repo_root, tid, allow_missing=True)
        _transition_errors(current, state.get("status"))
        _transaction_commit(path, tid, state)
    return path


def load_state(repo_root, task_id) -> "dict | None":
    """读取任务状态文件；文件不存在 → None；JSON 损坏 → ValueError（不静默）。

    只做任务标识归一（normalize_task_id，只认 task_id 键）并把结果
    写回 raw["task_id"]；旧键名归一与 pop 面（TASK_ID /
    CONTINUITY_ID / continuity_id）随 v2 schema 退役。本函数不做
    schema 校验（读原样返回）——消费方载入后经 validate_state 校验。
    """
    path = state_path(repo_root, task_id)
    if not path.is_file():
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except ValueError as exc:
        raise ValueError(
            messages.STATE_LOAD_CORRUPT % (path, exc)) from exc
    tid = normalize_task_id(raw)
    raw["task_id"] = tid
    return raw


# —— 发现 ——

# corrupt 分类的 reason 长度上限（异常消息简写，避免超长 JSON 错误
# 撑爆 stderr / journal 记录）
_CORRUPT_REASON_LIMIT = 80


def _short_reason(text) -> str:
    """把异常消息简写为不超过 _CORRUPT_REASON_LIMIT 字符的英文原因。"""
    text = str(text)
    if len(text) > _CORRUPT_REASON_LIMIT:
        return text[:_CORRUPT_REASON_LIMIT]
    return text


def discover_tasks(repo_root) -> dict:
    """扫描 tasks_root 下全部子目录，返回任务四分类 dict。

    返回结构（四个键恒存在，桶内条目均为 (目录名, reason) 二元组，
    按目录名排序）：
      - "active"：state.json 可读且 status ∈ {active, waiting_user}
        （reason 为 status 字符串）；
      - "terminal"：status ∈ TERMINAL_STATUSES（reason 为 status 字符串）；
      - "corrupt"：state.json 存在但 JSON 损坏 / 任务标识归一失败
        （ValueError）、读取时 OSError，或 status 不在五态词汇内
        （reason 用英文 "unknown status: <status>"）；
      - "orphaned"：目录存在但无 state.json（reason 为「无 state.json」）。

    发现完整性语义：损坏的 state.json 不再被解释成「没有任务」——
    corrupt 与 orphaned 都被显式报告，由调用方决定拦截或降级。
    tasks_root 不存在 → 四桶全空；tasks_root 下的非目录项跳过；单
    目录解析失败不中断扫描（健壮性优先）。
    """
    discovery = {"active": [], "terminal": [], "corrupt": [], "orphaned": []}
    root = tasks_root(repo_root)
    if not root.is_dir():
        return discovery
    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        if not entry.is_dir():
            continue
        try:
            loaded = load_state(repo_root, entry.name)
        except ValueError as exc:
            discovery["corrupt"].append(
                (entry.name, _short_reason(
                    messages.STATE_DISCOVER_CORRUPT % exc)))
            continue
        except OSError as exc:
            discovery["corrupt"].append(
                (entry.name, _short_reason(
                    messages.STATE_DISCOVER_UNREADABLE % exc)))
            continue
        if loaded is None:
            discovery["orphaned"].append(
                (entry.name, messages.STATE_DISCOVER_NO_STATE))
            continue
        status = loaded.get("status")
        if status not in TASK_STATUSES:
            discovery["corrupt"].append(
                (entry.name, _short_reason(
                    messages.STATE_DISCOVER_UNKNOWN_STATUS % (status,))))
        elif status in TERMINAL_STATUSES:
            discovery["terminal"].append((entry.name, status))
        else:
            discovery["active"].append((entry.name, status))
    return discovery


def find_active_tasks(repo_root) -> "list[str]":
    """兼容 helper：返回全部非终态活动任务的 task_id（按目录名排序）。

    实现直接取 discover_tasks 的 active 桶目录名：单个任务目录解析
    失败（JSON 损坏 / 缺任务标识 / 无 state.json / 读取时 OSError /
    未知 status）不进入 active，也不中断扫描。
    """
    return [name for name, _status in discover_tasks(repo_root)["active"]]
