#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3.2 任务运行时状态层（state.json）。

职责：
    管理 v3.2 任务的确定性状态文件 `.glm-conductor/tasks/<task-id>/state.json`：
      - 定位：tasks_root / task_dir / state_path 三个纯路径函数；
      - 词汇：任务状态 / 批次 / 预约 / 提交 / run / 块结果 / gate /
        证据来源等封闭词汇表常量；
      - 构造：new_task_state() 构造十五键 v3.2 状态 dict（只构造不校验，
        调用方负责 validate_state）；
      - 校验：validate_state() 返回英文错误列表（空列表 = 合法，不抛
        异常）；各顶层键经子校验器校验，错误消息带字段路径前缀（如
        repository.root）；
      - 保存 / 读取：save_state() 先校验再在 <state.json>.lock 独占锁内
        严格重读盘上现状、过状态转换门后经 runtime.durable_io 原子写；
        终态不得静默重开；load_state() 只归一 task_id，JSON 损坏抛
        ValueError 不静默；盘上可解析为 dict 但 schema 键缺失或 != 3
        的账本是 pre-3.2 旧账本：load_state 照常返回（只读可用），
        绝不自动升级；
      - 旧账本写入口拒绝：update_task_state / save_state 对 pre-3.2 旧
        账本一律抛 ValueError（绝不改写、绝不自动升级）；
      - 状态事务：update_task_state() 是 per-task 状态事务原语——
        durable_io 独占锁内严格重读当前字节（缺失仅在显式允许处放行；
        JSON 损坏 / 任务标识错位 / v3.2 schema 残缺一律 ValueError，
        残缺盘面绝不被覆盖），对新鲜 state 施加操作专属变更后再过转
        换门、全量校验、原子替换。锁内零 git / 子进程 I/O（慢观察一律
        锁外取快照、锁内应用）；after_commit 提交后钩子在锁内运行，
        是这一规则的唯一许可例外（只可经 writer_guard.acquire_at /
        release_at / held_by 触碰写者守卫记录，规范根已在锁外解析好）
        ；save_state 与 update_task_state 共用
        同一把锁且各为单锁单事务（绝不嵌套取锁）；journal 事件仅在状
        态提交成功并释放锁后追加——状态与账本是两个文件，跨文件非
        ACID（崩溃窗口如实存在，绝不宣称多文件原子性）；
      - 发现：discover_tasks() 对 tasks_root 全部子目录五分类
        (active / terminal / corrupt / orphaned / needs_migration)；
        find_active_tasks() 保留为兼容 helper；
      - 仓库根绑定：bind_repository_root() 写入 /
        new_task_state(repository=...) 构造期绑定 /
        bound_repository_root() 容错读 / resolve_repository_root()
        解析生效根（绑定优先，缺省回退账本根）。

v3.2 顶层 schema（validate_state 的权威规则）：
    必填顶层键恰为十五键：schema / task_id / goal / repository /
    policy / roles / blocks / status / fix_rounds / batches /
    delivery / validation / review / cancel / resume；未知顶层键忽略
    （沿用 v3.1 向前兼容口径）。schema 恒为整数 3。policy 是启动时
    冻结的有效策略与预算（十四键 + sources）；roles 是冻结的模型角色
    （五键）；batches 记批次（预约 / 提交 / run 事实）；delivery 记
    最近交付身份（Git 事实清单）；validation / review / cancel 是
    结构化事实块（None = 未记录）；resume 形状不变。交叉约束：
    policy.assure="strict" 时 policy.final_review 必须 True；批次两
    条全任务不变量（活预约至多一个；run_id 全任务唯一）与逐批不变
    量（released 批次 submit 不得为 unknown）在 _validate_batches
    收口。

durable status 恰为五态：
    active / waiting_user / completed / cancelled / failed；
    终态 = completed / cancelled / failed，终态不得静默重开
    （本层不提供重开 API）。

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
      exclusive_lock 与锁名常量 LOCK_SUFFIX）
    + runtime.messages（盘面拒绝消息常量），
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

# 状态账本 schema 版本：v3.2 恒为 3。盘上账本 schema 键缺失或不等于
# 本值 → pre-3.2 旧账本（只读可用，写入口一律拒绝，绝不自动升级）。
SCHEMA_VERSION = 3

# 任务全生命周期状态（恰五态；终态不得静默重开）
TASK_STATUSES = ("active", "waiting_user", "completed", "cancelled", "failed")
# 终态：discover_tasks 归入 terminal 桶（find_active_tasks 不返回）
TERMINAL_STATUSES = ("completed", "cancelled", "failed")
# 保障级别两档（strict 交叉约束：policy.final_review 必须 True）
ASSURE_LEVELS = ("standard", "strict")
# validation.status 词汇
VALIDATION_STATUSES = ("passed", "failed")
# review.verdict 词汇（pending = 终审进行中——主会话已派出审查者、
# 正等待其裁决；Stop 完成守卫凭它放行回合）
REVIEW_VERDICTS = ("pending", "ship", "fix-first", "rethink")
# resume.mode 词汇（manual 缺省 / auto 显式授权自动唤醒恢复）
RESUME_MODES = ("manual", "auto")
# resume.wake_state 词汇（none 未武装 / armed 已武装 / fired 已触发）
WAKE_STATES = ("none", "armed", "fired")

# 批次类型（implement 实施 / fix 修复）
BATCH_KINDS = ("implement", "fix")
# 批次预约 / 提交 / run / 证据词汇
RESERVATION_STATES = ("none", "reserved", "released")
# 批次提交状态（not_submitted 未提交 / accepted 已接受 / rejected
# 被拒 / unknown 提交结果未知）
SUBMIT_STATES = ("not_submitted", "accepted", "rejected", "unknown")
# run.state（宿主词汇：运行中 / 完成 / 出错 / 被停 / 无任何状态事实）
RUN_STATES = ("running", "completed", "errored", "stopped", "unknown")
# 终结 run 状态（run 已确认终结，等待验收）
TERMINAL_RUN_STATES = ("completed", "errored", "stopped")
# run.stop_reason 词汇（state == "stopped" 时必填，其余状态恒为 None）
STOP_REASONS = ("user", "model", "provider", "interrupted", "superseded")
# run.source（证据等级：宿主转录观察 / 工作流结构化回报 / 主会话自
# 我登记 / 无任何证据——没有证据一律 unknown，不得推定为成功）
EVIDENCE_SOURCES = ("host_observed", "workflow_reported", "agent_attested",
                    "unknown")
# 批内块结果 status 词汇（下游块未运行 = skipped_dependency）
BLOCK_RESULT_STATUSES = ("complete", "partial", "blocked", "failed",
                         "skipped_dependency")
# 块 gate 词汇（gate 的 world.run 抛出 = error）
GATE_STATES = ("passed", "failed", "error", "not_applicable")
# validation.evidence 词汇（真的跑过 / 只做了静态核对 / 未跑）
VALIDATION_EVIDENCE = ("run", "static_only", "not_run")
# review.dispatch.state 词汇（none 未派 / dispatched 已派 / interrupted
# 派出后被中断）
REVIEW_DISPATCH_STATES = ("none", "dispatched", "interrupted")

# policy 冻结键（十四键，全部必填；与 config 合并后的有效策略）
POLICY_KEYS = ("assure", "final_review", "max_fix_rounds", "max_resumes",
               "max_parallel_workers", "max_gate_attempts", "max_workflow_runs",
               "allow_real_execution", "allow_downloads", "allow_hpc_submit",
               "git_commit", "git_push", "git_merge", "spec_required")
# roles.sources 的取值词汇（恰七值；effective 观察不到时是值本身写
# "unknown"，来源从不用它）
ROLE_MODEL_SOURCES = ("task", "user", "project", "default", "host",
                      "frontmatter", "workspace_agent")
# policy.sources 的取值词汇（冻结策略来源三级 + 任务显式）
_POLICY_SOURCES = ("default", "user", "project", "task")

# 顶层状态转换表：键 = 旧 status，值 = 允许的直接后继（终态无表项 =
# 不接受任何转换——终态不得静默重开）。save_state 与 update_task_
# state 据此拒绝非法迁移；旧 == 新（无转换）放行。
TASK_TRANSITIONS = {
    "active": ("waiting_user", "completed", "cancelled", "failed"),
    "waiting_user": ("active", "completed", "cancelled", "failed"),
}

# 任务标识键：v3 只认 task_id
TASK_ID_KEYS = ("task_id",)

# task_id 合法格式：字母数字开头，仅含字母数字与连字符（锚点 \Z：
# `$` 也匹配尾换行之前——`"t1\n"` 不得再过入口闸）
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*\Z")

# git 对象号合法格式：完整 40 位（sha1）或 64 位（sha256）十六进制
# （大小写均可）。start_head 直接进入 delivery 的 git 修订参数位，
# 必须是对象号或 None——绝不允许选项样式的字符串（如 "--output=..."）
# 在选项位置注入子命令参数
_GIT_OID_RE = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")

# 批次 script_sha256 合法格式：64 位小写十六进制（hashlib hexdigest
# 形态，H5：审批摘要逐字节对账）
_SCRIPT_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

# 必填顶层键（缺一即非法；未知顶层键忽略——沿用 v3.1 向前兼容口径）
# —— v3.2 恰十五键
_REQUIRED_TOP_KEYS = (
    "schema", "task_id", "goal", "repository", "policy", "roles", "blocks",
    "status", "fix_rounds", "batches", "delivery", "validation", "review",
    "cancel", "resume")

# repository（恰五键）/ worktree（恰两键）/ roles（恰五键）/
# effective 与 sources（恰三键）
_REPOSITORY_KEYS = ("root", "branch", "start_head", "dirty_at_start",
                    "worktree")
_WORKTREE_KEYS = ("path", "branch")
_ROLES_KEYS = ("worker_model", "scout_model", "reviewer_model", "effective",
               "sources")
_ROLE_SLOTS = ("worker", "scout", "reviewer")
# batches[]（九个必填键 + 可选的 script_sha256——pre-3.2.1 账本无此
# 键照旧合法，H5：审批摘要逐字节对账）
_BATCH_KEYS = ("batch", "kind", "blocks", "script", "compiled_at",
               "depends_on_batches", "reservation", "submit", "run")
_BATCH_OPTIONAL_KEYS = ("script_sha256",)
# batches[].run（恰七键）
_RUN_KEYS = ("run_id", "bound_at", "state", "stop_reason", "source",
             "observed_at", "blocks")
# batches[].run.blocks[<块 id>]（恰两键）
_RUN_BLOCK_KEYS = ("status", "gate")
# delivery（恰四键）
_DELIVERY_KEYS = ("head", "branch", "facts", "observed_at")
# validation（恰七键）
_VALIDATION_KEYS = ("status", "delivery", "checks", "evidence", "batches",
                    "summary", "recorded_at")
# review（恰七键）
_REVIEW_KEYS = ("reviewer", "verdict", "delivery", "findings", "round",
                "dispatch", "recorded_at")
# review.dispatch（恰两键）
_DISPATCH_KEYS = ("agent_id", "state")
# validation.checks[]（恰三键）
_CHECK_KEYS = ("command", "exit_code", "note")
# cancel（恰两键）
_CANCEL_KEYS = ("requested_at", "confirmed_at")
# resume（恰七键）
_RESUME_KEYS = ("mode", "max", "count", "carrier_id", "wake_at",
                "armed_at", "wake_state")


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
    常量；TASK_ID_KEYS 恰单键）。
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


def is_valid_task_id(task_id) -> bool:
    """task_id 合法格式判定（M8 的 CLI 入口闸用）：恰为 _TASK_ID_RE
    匹配的 str——字母数字开头，仅含字母数字与连字符；非 str → False。

    start 仍经 validate_state 用同一模式二次把关；本函数只判格式，
    不做任何盘面访问。"""
    return isinstance(task_id, str) \
        and _TASK_ID_RE.match(task_id) is not None


def _ledger_is_pre_32(raw) -> bool:
    """盘上可解析 dict 是否为 pre-3.2 旧账本：schema 键缺失或不等于 3。

    schema 为 bool（True / False 是 int 子类）也不算整数 3 → 旧账本。
    """
    if not isinstance(raw, dict):
        return False
    schema = raw.get("schema")
    if isinstance(schema, bool) or not isinstance(schema, int):
        return True
    return schema != SCHEMA_VERSION


# —— 校验 ——

def _enum_error(path, value, allowed):
    """构造枚举取值错误的英文消息（含字段路径与合法取值清单）。"""
    return messages.STATE_ENUM_ERROR % (path, value, ", ".join(allowed))


def _require_nonneg_int(path, value, message):
    """校验 >= 0 的整数（bool 不算——bool 是 int 子类，True/False
    不得充当计数）。
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return [message]
    return []


def _validate_repository(repository):
    """校验顶层 repository 块（v3.2 恰五键：start 时记录的真实基线）。

    root 非空 str；branch 为 str 或 None；start_head 为完整 git 对象号
    （40 或 64 位十六进制）或 None——它直接进入 delivery 的 git 修订
    参数位，绝不接受选项样式的字符串；dirty_at_start 为 list，每项是
    含非空 str path 与非空 str layer 的 dict（committed 层不允许出现
    在这里）；worktree 为 None 或恰含 path（非空 str）与 branch（str
    或 None）的 dict。
    """
    if not isinstance(repository, dict):
        return [messages.STATE_REPOSITORY_NOT_OBJECT]
    errors = []
    if sorted(repository.keys()) != sorted(_REPOSITORY_KEYS):
        errors.append(messages.STATE_REPOSITORY_KEYS_MISMATCH
                      % ", ".join(_REPOSITORY_KEYS))
    root = repository.get("root")
    if not isinstance(root, str) or root == "":
        errors.append(messages.STATE_REPOSITORY_ROOT_EMPTY)
    branch = repository.get("branch")
    if branch is not None and not isinstance(branch, str):
        errors.append(messages.STATE_REPOSITORY_BRANCH_INVALID)
    start_head = repository.get("start_head")
    if start_head is not None:
        if not isinstance(start_head, str):
            errors.append(messages.STATE_REPOSITORY_START_HEAD_INVALID)
        elif not _GIT_OID_RE.match(start_head):
            errors.append(
                messages.STATE_REPOSITORY_START_HEAD_NOT_OID
                % (start_head,))
    dirty = repository.get("dirty_at_start")
    if not isinstance(dirty, list):
        errors.append(messages.STATE_REPOSITORY_DIRTY_NOT_ARRAY)
    else:
        for index, item in enumerate(dirty):
            if not isinstance(item, dict):
                errors.append(
                    messages.STATE_REPOSITORY_DIRTY_ITEM_INVALID % index)
                continue
            item_path = item.get("path")
            layer = item.get("layer")
            if not isinstance(item_path, str) or item_path == "":
                errors.append(
                    messages.STATE_REPOSITORY_DIRTY_ITEM_INVALID % index)
            elif not isinstance(layer, str) or layer == "":
                errors.append(
                    messages.STATE_REPOSITORY_DIRTY_ITEM_INVALID % index)
            elif layer == "committed":
                errors.append(
                    messages.STATE_REPOSITORY_DIRTY_LAYER_FORBIDDEN % index)
    worktree = repository.get("worktree")
    if worktree is not None:
        if not isinstance(worktree, dict):
            errors.append(messages.STATE_REPOSITORY_WORKTREE_NOT_OBJECT)
        else:
            if sorted(worktree.keys()) != sorted(_WORKTREE_KEYS):
                errors.append(
                    messages.STATE_REPOSITORY_WORKTREE_KEYS_MISMATCH
                    % ", ".join(_WORKTREE_KEYS))
            wt_path = worktree.get("path")
            if not isinstance(wt_path, str) or wt_path == "":
                errors.append(messages.STATE_REPOSITORY_WORKTREE_PATH_EMPTY)
            wt_branch = worktree.get("branch")
            if wt_branch is not None and not isinstance(wt_branch, str):
                errors.append(
                    messages.STATE_REPOSITORY_WORKTREE_BRANCH_INVALID)
    return errors


def _validate_policy(policy):
    """校验顶层 policy 块（十四键 + sources，全部必填）。

    assure ∈ ASSURE_LEVELS；final_review 与七个 allow_* / git_* /
    spec_required 键为 bool；max_fix_rounds / max_resumes /
    max_gate_attempts 为非负 int（bool 不算）；max_parallel_workers /
    max_workflow_runs 为 None 或正 int；sources 键恰为 POLICY_KEYS、
    值 ∈ ("default", "user", "project", "task")；交叉约束：assure ==
    "strict" 要求 final_review 为 True。
    """
    if not isinstance(policy, dict):
        return [messages.STATE_POLICY_NOT_OBJECT]
    errors = []
    required = tuple(POLICY_KEYS) + ("sources",)
    if sorted(policy.keys()) != sorted(required):
        errors.append(messages.STATE_POLICY_KEYS_MISMATCH
                      % ", ".join(required))
    if policy.get("assure") not in ASSURE_LEVELS:
        errors.append(_enum_error("policy.assure", policy.get("assure"),
                                  ASSURE_LEVELS))
    for key in ("final_review", "allow_real_execution", "allow_downloads",
                "allow_hpc_submit", "git_commit", "git_push", "git_merge",
                "spec_required"):
        if not isinstance(policy.get(key), bool):
            errors.append(messages.STATE_POLICY_BOOL_INVALID % key)
    for key in ("max_fix_rounds", "max_resumes", "max_gate_attempts"):
        value = policy.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            errors.append(messages.STATE_POLICY_NONNEG_INT_INVALID % key)
    for key in ("max_parallel_workers", "max_workflow_runs"):
        value = policy.get(key)
        if value is not None and (isinstance(value, bool)
                                  or not isinstance(value, int) or value < 1):
            errors.append(
                messages.STATE_POLICY_POSITIVE_INT_OR_NULL_INVALID % key)
    sources = policy.get("sources")
    if not isinstance(sources, dict):
        errors.append(messages.STATE_POLICY_SOURCES_NOT_OBJECT)
    else:
        if sorted(sources.keys()) != sorted(POLICY_KEYS):
            errors.append(messages.STATE_POLICY_SOURCES_KEYS_MISMATCH
                          % ", ".join(POLICY_KEYS))
        for key, value in sources.items():
            if value not in _POLICY_SOURCES:
                errors.append(messages.STATE_POLICY_SOURCES_VALUE_INVALID
                              % (key, value, ", ".join(_POLICY_SOURCES)))
    if policy.get("assure") == "strict" \
            and policy.get("final_review") is not True:
        errors.append(messages.STATE_ASSURE_STRICT_FINAL_REVIEW_REQUIRED)
    return errors


def _validate_roles(roles):
    """校验顶层 roles 块（恰五键：worker_model / scout_model /
    reviewer_model / effective / sources）。

    worker_model 非空 str；scout_model / reviewer_model 为非空 str 或
    None；effective 恰 worker / scout / reviewer 三键、值为非空 str
    （观察不到时为 "unknown"）；sources 恰同样三键、值 ∈
    ROLE_MODEL_SOURCES。
    """
    if not isinstance(roles, dict):
        return [messages.STATE_ROLES_NOT_OBJECT]
    errors = []
    if sorted(roles.keys()) != sorted(_ROLES_KEYS):
        errors.append(messages.STATE_ROLES_KEYS_MISMATCH
                      % ", ".join(_ROLES_KEYS))
    worker_model = roles.get("worker_model")
    if not isinstance(worker_model, str) or worker_model == "":
        errors.append(messages.STATE_ROLES_WORKER_MODEL_INVALID)
    for key in ("scout_model", "reviewer_model"):
        value = roles.get(key)
        if value is not None and (not isinstance(value, str) or value == ""):
            errors.append(messages.STATE_ROLES_OPTIONAL_MODEL_INVALID % key)
    effective = roles.get("effective")
    if not isinstance(effective, dict):
        errors.append(messages.STATE_ROLES_EFFECTIVE_NOT_OBJECT)
    else:
        if sorted(effective.keys()) != sorted(_ROLE_SLOTS):
            errors.append(messages.STATE_ROLES_EFFECTIVE_KEYS_MISMATCH
                          % ", ".join(_ROLE_SLOTS))
        for key in _ROLE_SLOTS:
            value = effective.get(key)
            if not isinstance(value, str) or value == "":
                errors.append(messages.STATE_ROLES_EFFECTIVE_VALUE_INVALID
                              % key)
    sources = roles.get("sources")
    if not isinstance(sources, dict):
        errors.append(messages.STATE_ROLES_SOURCES_NOT_OBJECT)
    else:
        if sorted(sources.keys()) != sorted(_ROLE_SLOTS):
            errors.append(messages.STATE_ROLES_SOURCES_KEYS_MISMATCH
                          % ", ".join(_ROLE_SLOTS))
        for key, value in sources.items():
            if value not in ROLE_MODEL_SOURCES:
                errors.append(messages.STATE_ROLES_SOURCES_VALUE_INVALID
                              % (key, value, ", ".join(ROLE_MODEL_SOURCES)))
    return errors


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


def _validate_delivery(value, path):
    """校验交付身份（delivery；顶层 / validation / review 共用）。

    恰含四键：head（str 或 None）/ branch（str 或 None）/ facts（list，
    每项是含非空 str path 的 dict）/ observed_at（非空 str）。facts 只
    收最小形状（dict + 非空 str path）；逐层 Git 事实的完整性由观测入
    口（runtime.delivery，别的块所有）保证，本层不重复校验。
    """
    if not isinstance(value, dict):
        return [messages.STATE_NOT_OBJECT_PATH % path]
    errors = []
    if sorted(value.keys()) != sorted(_DELIVERY_KEYS):
        errors.append(messages.STATE_KEYS_MISMATCH
                      % (path, ", ".join(_DELIVERY_KEYS)))
    head = value.get("head")
    if head is not None and not isinstance(head, str):
        errors.append(messages.STATE_DELIVERY_HEAD_INVALID % path)
    branch = value.get("branch")
    if branch is not None and not isinstance(branch, str):
        errors.append(messages.STATE_DELIVERY_BRANCH_INVALID % path)
    facts = value.get("facts")
    if not isinstance(facts, list):
        errors.append(messages.STATE_DELIVERY_FACTS_NOT_ARRAY % path)
    else:
        for index, item in enumerate(facts):
            if not isinstance(item, dict):
                errors.append(
                    messages.STATE_DELIVERY_FACT_ITEM_INVALID
                    % (path, index))
                continue
            fact_path = item.get("path")
            if not isinstance(fact_path, str) or fact_path == "":
                errors.append(
                    messages.STATE_DELIVERY_FACT_ITEM_INVALID
                    % (path, index))
    observed_at = value.get("observed_at")
    if not isinstance(observed_at, str) or observed_at == "":
        errors.append(messages.STATE_DELIVERY_OBSERVED_AT_EMPTY % path)
    return errors


def _validate_run(run, path, block_ids):
    """校验批次 run 事实（恰七键；与 _validate_delivery 同风格）。

    run_id / bound_at / observed_at 非空 str；state ∈ RUN_STATES；
    stop_reason ∈ STOP_REASONS 或 None（state != "stopped" 时必须为
    None，state == "stopped" 时必须非 None）；source ∈ EVIDENCE_
    SOURCES；blocks 为 dict，键必须属于本批 blocks（block_ids），每
    个值恰含 status（∈ BLOCK_RESULT_STATUSES）与 gate（∈ GATE_STATES）。
    """
    if run is None:
        return []
    if not isinstance(run, dict):
        return [messages.STATE_RUN_NOT_OBJECT % path]
    errors = []
    if sorted(run.keys()) != sorted(_RUN_KEYS):
        errors.append(messages.STATE_RUN_KEYS_MISMATCH
                      % (path, ", ".join(_RUN_KEYS)))
    for key in ("run_id", "bound_at", "observed_at"):
        value = run.get(key)
        if not isinstance(value, str) or value == "":
            errors.append(messages.STATE_RUN_FIELD_EMPTY % (path, key))
    run_state = run.get("state")
    if run_state not in RUN_STATES:
        errors.append(_enum_error("%s.state" % path, run_state, RUN_STATES))
    stop_reason = run.get("stop_reason")
    if run_state in RUN_STATES:
        if run_state == "stopped":
            if stop_reason is None:
                errors.append(
                    messages.STATE_RUN_STOP_REASON_REQUIRED % path)
            elif stop_reason not in STOP_REASONS:
                errors.append(_enum_error(
                    "%s.stop_reason" % path, stop_reason, STOP_REASONS))
        elif stop_reason is not None:
            errors.append(messages.STATE_RUN_STOP_REASON_NULL_REQUIRED
                          % (path, run_state, stop_reason))
    source = run.get("source")
    if not isinstance(source, str) or source == "":
        errors.append(messages.STATE_RUN_FIELD_EMPTY % (path, "source"))
    elif source not in EVIDENCE_SOURCES:
        errors.append(_enum_error("%s.source" % path, source,
                                  EVIDENCE_SOURCES))
    run_blocks = run.get("blocks")
    if not isinstance(run_blocks, dict):
        errors.append(messages.STATE_RUN_BLOCKS_NOT_DICT % path)
    else:
        for block_id, entry in run_blocks.items():
            if block_ids is not None and block_id not in block_ids:
                errors.append(messages.STATE_RUN_BLOCK_KEY_NOT_IN_BATCH
                              % (path, block_id, ", ".join(block_ids)))
            if not isinstance(entry, dict):
                errors.append(messages.STATE_RUN_BLOCK_ENTRY_KEYS_MISMATCH
                              % (path, block_id))
                continue
            if sorted(entry.keys()) != sorted(_RUN_BLOCK_KEYS):
                errors.append(messages.STATE_RUN_BLOCK_ENTRY_KEYS_MISMATCH
                              % (path, block_id))
            status = entry.get("status")
            if status not in BLOCK_RESULT_STATUSES:
                errors.append(_enum_error(
                    "%s.blocks.%s.status" % (path, block_id), status,
                    BLOCK_RESULT_STATUSES))
            gate = entry.get("gate")
            if gate not in GATE_STATES:
                errors.append(_enum_error(
                    "%s.blocks.%s.gate" % (path, block_id), gate,
                    GATE_STATES))
    return errors


def _validate_batches(batches):
    """校验批次数组（九个必填键 + 可选的 script_sha256）+ 两条全任务
    不变量 + 逐批不变量。

    每项：batch 正 int（bool 不算）批内唯一且严格递增；kind ∈
    BATCH_KINDS；blocks 非空、非空 str、不重复；script / compiled_at
    非空 str；script_sha256 可选：None 或 64 位小写十六进制（九键的
    pre-change 账本照旧合法）；depends_on_batches 元素是小于本批号的
    正 int；reservation / submit 词汇；run 经 _validate_run；run 非
    None 时 submit 必须为 "accepted"；released 批次的 submit 不得为
    unknown（released 批次的提交结果恒为 not_submitted 或 rejected）；
    全任务至多一个「活预约」批次；run_id 全任务唯一。
    """
    if not isinstance(batches, list):
        return [messages.STATE_BATCHES_NOT_ARRAY]
    errors = []
    previous = None
    active_reservation_batches = []
    seen_run_ids = {}
    for index, batch in enumerate(batches):
        path = "batches[%d]" % index
        if not isinstance(batch, dict):
            errors.append(messages.STATE_BATCH_ITEM_NOT_OBJECT % index)
            continue
        if sorted(batch.keys()) not in (sorted(_BATCH_KEYS),
                                        sorted(_BATCH_KEYS
                                               + _BATCH_OPTIONAL_KEYS)):
            errors.append(messages.STATE_BATCH_KEYS_MISMATCH
                          % (index, ", ".join(_BATCH_KEYS)))
        number = batch.get("batch")
        if isinstance(number, bool) or not isinstance(number, int) \
                or number < 1:
            errors.append(messages.STATE_BATCH_NUMBER_INVALID % index)
            number = None
        else:
            if previous is not None and number <= previous:
                errors.append(messages.STATE_BATCH_NUMBER_NOT_INCREASING
                              % (index, number, previous))
            previous = number
        kind = batch.get("kind")
        if kind not in BATCH_KINDS:
            errors.append(_enum_error("%s.kind" % path, kind, BATCH_KINDS))
        block_ids = batch.get("blocks")
        if not isinstance(block_ids, list):
            errors.append(messages.STATE_BATCH_BLOCKS_NOT_ARRAY % index)
            block_ids = None
        elif block_ids == []:
            errors.append(messages.STATE_BATCH_BLOCKS_EMPTY % index)
            block_ids = None
        else:
            seen = set()
            for pos, block_id in enumerate(block_ids):
                if not isinstance(block_id, str) or block_id == "":
                    errors.append(
                        messages.STATE_BATCH_BLOCKS_ITEM_INVALID
                        % (index, pos))
                    continue
                if block_id in seen:
                    errors.append(messages.STATE_BATCH_BLOCKS_DUPLICATE
                                  % (index, block_id))
                seen.add(block_id)
        for key in ("script", "compiled_at"):
            value = batch.get(key)
            if not isinstance(value, str) or value == "":
                errors.append(messages.STATE_BATCH_FIELD_EMPTY
                              % (index, key))
        digest = batch.get("script_sha256")
        if digest is not None and (not isinstance(digest, str)
                                   or not _SCRIPT_SHA256_RE.match(digest)):
            errors.append(
                messages.STATE_BATCH_SCRIPT_SHA256_INVALID % index)
        deps = batch.get("depends_on_batches")
        if not isinstance(deps, list):
            errors.append(messages.STATE_BATCH_DEPS_NOT_ARRAY % index)
            deps = None
        else:
            for pos, dep in enumerate(deps):
                if isinstance(dep, bool) or not isinstance(dep, int) \
                        or dep < 1 or (number is not None and dep >= number):
                    errors.append(messages.STATE_BATCH_DEP_INVALID
                                  % (index, pos,
                                     number if number is not None else 0))
        reservation = batch.get("reservation")
        if reservation not in RESERVATION_STATES:
            errors.append(_enum_error(
                "%s.reservation" % path, reservation, RESERVATION_STATES))
        submit = batch.get("submit")
        if submit not in SUBMIT_STATES:
            errors.append(_enum_error(
                "%s.submit" % path, submit, SUBMIT_STATES))
        run = batch.get("run")
        errors.extend(_validate_run(
            run, "%s.run" % path, block_ids if isinstance(block_ids, list) else None))
        if run is not None and submit in SUBMIT_STATES and submit != "accepted":
            errors.append(messages.STATE_BATCH_RUN_REQUIRES_ACCEPTED_SUBMIT
                          % (index, submit))
        if reservation == "released" and submit == "unknown":
            errors.append(messages.STATE_BATCH_RELEASED_WITH_UNKNOWN_SUBMIT
                          % index)
        if isinstance(run, dict):
            run_id = run.get("run_id")
            if isinstance(run_id, str):
                if run_id in seen_run_ids:
                    errors.append(messages.STATE_BATCH_RUN_ID_DUPLICATE
                                  % (run_id, seen_run_ids[run_id], index))
                else:
                    seen_run_ids[run_id] = index
        if reservation == "reserved":
            run_state = None
            if isinstance(run, dict):
                run_state = run.get("state")
            if (run is None) or (run_state in ("running", "unknown")):
                active_reservation_batches.append(index)
    if len(active_reservation_batches) > 1:
        errors.append(messages.STATE_BATCH_ACTIVE_RESERVATION_CONFLICT
                      % ", ".join(
                          "batches[%d]" % i for i in active_reservation_batches))
    return errors


def _validate_validation(validation):
    """校验顶层 validation 块（None = 未记录；恰七键）。

    status ∈ VALIDATION_STATUSES；delivery 非 None 且经
    _validate_delivery("validation.delivery")；checks 为 list，每项恰
    含 command（非空 str）/ exit_code（int 或 None）/ note（str 或
    None）；evidence ∈ VALIDATION_EVIDENCE；batches 为不重复正 int
    的 list；summary 为 str 或 None；recorded_at 非空 str。
    """
    if validation is None:
        return []
    if not isinstance(validation, dict):
        return [messages.STATE_VALIDATION_NOT_OBJECT]
    errors = []
    if sorted(validation.keys()) != sorted(_VALIDATION_KEYS):
        errors.append(messages.STATE_VALIDATION_KEYS_MISMATCH
                      % ", ".join(_VALIDATION_KEYS))
    status = validation.get("status")
    if status not in VALIDATION_STATUSES:
        errors.append(messages.STATE_VALIDATION_STATUS_INVALID
                      % (status, ", ".join(VALIDATION_STATUSES)))
    delivery = validation.get("delivery")
    if delivery is None:
        errors.append(messages.STATE_VALIDATION_DELIVERY_REQUIRED)
    else:
        errors.extend(_validate_delivery(delivery, "validation.delivery"))
    checks = validation.get("checks")
    if not isinstance(checks, list):
        errors.append(messages.STATE_VALIDATION_CHECKS_NOT_ARRAY)
    else:
        for index, check in enumerate(checks):
            if not isinstance(check, dict):
                errors.append(messages.STATE_VALIDATION_CHECK_ITEM_INVALID
                              % index)
                continue
            if sorted(check.keys()) != sorted(_CHECK_KEYS):
                errors.append(messages.STATE_KEYS_MISMATCH
                              % ("validation.checks[%d]" % index,
                                 ", ".join(_CHECK_KEYS)))
            command = check.get("command")
            if not isinstance(command, str) or command == "":
                errors.append(messages.STATE_NONEMPTY_STRING_PATH
                              % ("validation.checks[%d].command" % index))
            exit_code = check.get("exit_code")
            if exit_code is not None and (isinstance(exit_code, bool)
                                          or not isinstance(exit_code, int)):
                errors.append(
                    messages.STATE_VALIDATION_CHECK_EXIT_CODE_INVALID
                    % index)
            note = check.get("note")
            if note is not None and not isinstance(note, str):
                errors.append(messages.STATE_VALIDATION_CHECK_NOTE_INVALID
                              % index)
    evidence = validation.get("evidence")
    if evidence not in VALIDATION_EVIDENCE:
        errors.append(messages.STATE_VALIDATION_EVIDENCE_INVALID
                      % (evidence, ", ".join(VALIDATION_EVIDENCE)))
    batch_numbers = validation.get("batches")
    if not isinstance(batch_numbers, list):
        errors.append(messages.STATE_VALIDATION_BATCHES_NOT_ARRAY)
        batch_numbers = None
    else:
        seen = set()
        for index, number in enumerate(batch_numbers):
            if isinstance(number, bool) or not isinstance(number, int) \
                    or number < 1:
                errors.append(messages.STATE_VALIDATION_BATCHES_ITEM_INVALID
                              % index)
            elif number in seen:
                errors.append(messages.STATE_VALIDATION_BATCHES_DUPLICATE
                              % number)
            seen.add(number)
    summary = validation.get("summary")
    if summary is not None and not isinstance(summary, str):
        errors.append(messages.STATE_VALIDATION_SUMMARY_INVALID)
    recorded_at = validation.get("recorded_at")
    if not isinstance(recorded_at, str) or recorded_at == "":
        errors.append(messages.STATE_VALIDATION_RECORDED_AT_EMPTY)
    return errors


def _validate_review(review):
    """校验顶层 review 块（None = 未记录；恰七键）。

    reviewer 非空 str；verdict ∈ REVIEW_VERDICTS；delivery 非 None 且
    经 _validate_delivery("review.delivery")；findings 为 str 或 None；
    round 非负 int（bool 不算）；dispatch 恰 agent_id（str 或 None）
    与 state（∈ REVIEW_DISPATCH_STATES）两键；recorded_at 非空 str。
    """
    if review is None:
        return []
    if not isinstance(review, dict):
        return [messages.STATE_REVIEW_NOT_OBJECT]
    errors = []
    if sorted(review.keys()) != sorted(_REVIEW_KEYS):
        errors.append(messages.STATE_REVIEW_KEYS_MISMATCH
                      % ", ".join(_REVIEW_KEYS))
    reviewer = review.get("reviewer")
    if not isinstance(reviewer, str) or reviewer == "":
        errors.append(messages.STATE_REVIEW_REVIEWER_EMPTY)
    verdict = review.get("verdict")
    if verdict not in REVIEW_VERDICTS:
        errors.append(messages.STATE_REVIEW_VERDICT_INVALID
                      % (verdict, ", ".join(REVIEW_VERDICTS)))
    delivery = review.get("delivery")
    if delivery is None:
        errors.append(messages.STATE_REVIEW_DELIVERY_REQUIRED)
    else:
        errors.extend(_validate_delivery(delivery, "review.delivery"))
    findings = review.get("findings")
    if findings is not None and not isinstance(findings, str):
        errors.append(messages.STATE_REVIEW_FINDINGS_INVALID)
    round = review.get("round")
    errors.extend(_require_nonneg_int("review.round", round,
                                      messages.STATE_REVIEW_ROUND_INVALID))
    dispatch = review.get("dispatch")
    if not isinstance(dispatch, dict):
        errors.append(messages.STATE_REVIEW_DISPATCH_NOT_OBJECT)
    else:
        if sorted(dispatch.keys()) != sorted(_DISPATCH_KEYS):
            errors.append(messages.STATE_REVIEW_DISPATCH_KEYS_MISMATCH
                          % ", ".join(_DISPATCH_KEYS))
        agent_id = dispatch.get("agent_id")
        if agent_id is not None and not isinstance(agent_id, str):
            errors.append(messages.STATE_REVIEW_DISPATCH_AGENT_ID_INVALID)
        dispatch_state = dispatch.get("state")
        if dispatch_state not in REVIEW_DISPATCH_STATES:
            errors.append(_enum_error("review.dispatch.state", dispatch_state,
                                      REVIEW_DISPATCH_STATES))
    recorded_at = review.get("recorded_at")
    if not isinstance(recorded_at, str) or recorded_at == "":
        errors.append(messages.STATE_REVIEW_RECORDED_AT_EMPTY)
    return errors


def _validate_cancel(cancel):
    """校验顶层 cancel 块（None = 无取消请求；恰两键）。

    requested_at 非空 str；confirmed_at 为 str 或 None。
    """
    if cancel is None:
        return []
    if not isinstance(cancel, dict):
        return [messages.STATE_CANCEL_NOT_OBJECT]
    errors = []
    if sorted(cancel.keys()) != sorted(_CANCEL_KEYS):
        errors.append(messages.STATE_CANCEL_KEYS_MISMATCH
                      % ", ".join(_CANCEL_KEYS))
    requested_at = cancel.get("requested_at")
    if not isinstance(requested_at, str) or requested_at == "":
        errors.append(messages.STATE_CANCEL_REQUESTED_AT_EMPTY)
    confirmed_at = cancel.get("confirmed_at")
    if confirmed_at is not None and not isinstance(confirmed_at, str):
        errors.append(messages.STATE_CANCEL_CONFIRMED_AT_INVALID)
    return errors


def _validate_resume(block) -> "list[str]":
    """校验 resume 块（恰七键闭合形状：模式 + 预算不变量）。

    恰含七键：mode ∈ RESUME_MODES / max 与 count（int，bool 不算，
    >= 0，且 count <= max）/ carrier_id / wake_at / armed_at（None 或
    非空 str）/ wake_state ∈ WAKE_STATES。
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
    for key in ("carrier_id", "wake_at", "armed_at"):
        value = block.get(key)
        if value is not None and (
                not isinstance(value, str) or value == ""):
            errors.append(
                messages.STATE_RESUME_CARRIER_FIELD_INVALID % key)
    wake_state = block.get("wake_state")
    if wake_state not in WAKE_STATES:
        errors.append(_enum_error(
            "resume.wake_state", wake_state, WAKE_STATES))
    return errors


def validate_state(state) -> "list[str]":
    """校验 v3.2 状态 dict，返回错误消息列表（英文，含字段路径）。

    空列表 = 合法；不抛异常；state 非 dict → ["state must be a JSON
    object"]。必填顶层键检查 + schema 恒为 3；各键经子校验器；未知
    顶层键忽略（沿用 v3.1 口径）。交叉约束：policy.assure="strict"
    时 policy.final_review 必须 True；批次两条不变量（活预约至多一
    个；run_id 全任务唯一）在 _validate_batches 收口。
    """
    if not isinstance(state, dict):
        return [messages.STATE_NOT_OBJECT]
    errors = []

    # 必填顶层键
    for key in _REQUIRED_TOP_KEYS:
        if key not in state:
            errors.append(messages.STATE_MISSING_REQUIRED_KEY % key)

    # schema 恒为整数 3（bool 不算）
    schema = state.get("schema")
    if isinstance(schema, bool) or not isinstance(schema, int) \
            or schema != SCHEMA_VERSION:
        errors.append(messages.STATE_SCHEMA_VERSION_MISMATCH
                      % (SCHEMA_VERSION, schema))

    # task_id / goal 非空 str + task_id 格式
    if "task_id" in state:
        task_id = state.get("task_id")
        if not isinstance(task_id, str) or task_id == "":
            errors.append(messages.STATE_TASK_ID_EMPTY)
        elif not _TASK_ID_RE.match(task_id):
            errors.append(messages.STATE_TASK_ID_FORMAT % task_id)
    if "goal" in state:
        goal = state.get("goal")
        if not isinstance(goal, str) or goal == "":
            errors.append(messages.STATE_GOAL_EMPTY)

    # repository / policy / roles（基线与冻结策略 / 角色冻结）
    if "repository" in state:
        errors.extend(_validate_repository(state.get("repository")))
    if "policy" in state:
        errors.extend(_validate_policy(state.get("policy")))
    if "roles" in state:
        errors.extend(_validate_roles(state.get("roles")))
    if "blocks" in state:
        errors.extend(_validate_blocks(state.get("blocks")))
    if "status" in state:
        status = state.get("status")
        if status not in TASK_STATUSES:
            errors.append(_enum_error("status", status, TASK_STATUSES))
    if "fix_rounds" in state:
        errors.extend(_require_nonneg_int(
            "fix_rounds", state.get("fix_rounds"),
            messages.STATE_FIX_ROUNDS_INVALID))
    if "batches" in state:
        errors.extend(_validate_batches(state.get("batches")))
    if "delivery" in state:
        value = state.get("delivery")
        if value is not None:
            errors.extend(_validate_delivery(value, "delivery"))
    if "validation" in state:
        errors.extend(_validate_validation(state.get("validation")))
    if "review" in state:
        errors.extend(_validate_review(state.get("review")))
    if "cancel" in state:
        errors.extend(_validate_cancel(state.get("cancel")))
    if "resume" in state:
        errors.extend(_validate_resume(state.get("resume")))
    return errors


# —— 构造 ——

def new_task_state(task_id, goal, *, repository, policy, roles, blocks=(),
                   resume=None) -> dict:
    """构造带默认值的 v3.2 完整状态 dict（只构造不校验）。

    参数：
      - task_id / goal：任务标识与目标（原样写入，合法性归
        validate_state）；
      - repository / policy / roles（关键字专用，必填）：调用方观测
        到的启动基线 / 冻结策略 / 模型角色——本函数不做 git 观察，
        补不上的事实由调用方给定后原样浅拷贝（root 若为非空 str 则
        经 bind_repository_root 归一为绝对路径）；
      - blocks：静态块节点 dict 列表（runtime.work_unit.new_node
        产物），浅拷贝为 list；非 list/tuple 抛 TypeError；
      - resume：None → 手动模式零预算初始块；dict → 取其 mode
        （缺省 "manual"）与 max（缺省 0），count 初始 0、carrier_id /
        wake_at / armed_at 初始 None、wake_state 初始 "none"。

    构造结果恒含十五键：schema 恒为 SCHEMA_VERSION、status 恒为
    "active"、fix_rounds 恒为 0、batches 恒为 []，delivery /
    validation / review / cancel 恒为 None（未记录态）。
    缺参（repository / policy / roles 未给）抛 TypeError。
    """
    if not isinstance(repository, dict):
        raise TypeError(
            messages.STATE_NEW_TASK_REPOSITORY_TYPE
            % type(repository).__name__)
    if not isinstance(policy, dict):
        raise TypeError(
            messages.STATE_NEW_TASK_POLICY_TYPE % type(policy).__name__)
    if not isinstance(roles, dict):
        raise TypeError(
            messages.STATE_NEW_TASK_ROLES_TYPE % type(roles).__name__)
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
        "schema": SCHEMA_VERSION,
        "task_id": task_id,
        "goal": goal,
        "repository": dict(repository),
        "policy": dict(policy),
        "roles": dict(roles),
        "blocks": list(blocks),
        "status": "active",
        "fix_rounds": 0,
        "batches": [],
        "delivery": None,
        "validation": None,
        "review": None,
        "cancel": None,
        "resume": {
            "mode": resume_block["mode"],
            "max": resume_block["max"],
            "count": 0,
            "carrier_id": None,
            "wake_at": None,
            "armed_at": None,
            "wake_state": "none",
        },
    }
    if isinstance(st["repository"].get("root"), str) and st["repository"]["root"] != "":
        bind_repository_root(st, st["repository"]["root"])
    return st


# —— 任务仓库根绑定（签名不变） ——

def bind_repository_root(st, repo_root) -> dict:
    """为任务绑定仓库根，就地写入并返回同一 dict。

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
    """读取任务绑定的仓库根，返回字符串或 None。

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
    """解析任务的生效仓库根：绑定优先，未绑定回退 fallback_root。

    fallback_root 通常是账本根（任务账本所在目录）——未绑定任务在其上
    求值 git，行为与单仓时代完全一致；绑定任务返回其归一后的绑定根
    （原字符串，不做二次解析）。
    """
    bound = bound_repository_root(task_state)
    return fallback_root if bound is None else bound


# —— 保存 / 读取 ——

# _read_state_raw 的「文件缺失」标记。不能用 None：文件存在而内容是
# JSON null 时 json.load 也给 None——那是非对象内容，按损坏处理
_STATE_MISSING = object()


def _read_state_raw(repo_root, task_id):
    """读取 state.json 的解析结果（不做任务标识归一，读盘口径）。

    返回解析后的 JSON 值（任意类型）；文件缺失 → _STATE_MISSING 标
    记（load_state 把它翻译成 None）；文件存在而内容是 JSON null →
    返回 None（json.load 的结果，非对象内容——按损坏处理，不是文件
    缺失）；JSON 损坏 → ValueError(messages.STATE_LOAD_CORRUPT %
    (path, exc))。发现逻辑用它先看 schema 再归一任务标识（L12：缺
    task_id 的 pre-3.2 旧账本归 needs_migration 而不是 corrupt）；
    load_state 在其上归一。
    """
    path = state_path(repo_root, task_id)
    if not path.is_file():
        return _STATE_MISSING
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        return raw
    except ValueError as exc:
        raise ValueError(
            messages.STATE_LOAD_CORRUPT % (path, exc)) from exc


def _transition_errors(previous, new_status):
    """按 TASK_TRANSITIONS 转换表校验一次 status 迁移，非法时抛 ValueError。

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


def _transaction_state(repo_root, transaction_task_id, *, allow_missing):
    """事务内严格重读当前盘上 state（仅供独占锁持有方调用）。

    锁内严格读口径（「损坏不被覆盖」不变式的读取侧收口）：
      - state.json 缺失 → None 仅当 allow_missing=True（显式允许首存 /
        创建的入口才可放行缺失），否则 ValueError；
      - pre-3.2 旧账本 → ValueError(messages.TASK_NEEDS_MIGRATION)——
        旧账本绝不改写、绝不自动升级（load_state 只读放行，写入口一律
        拒绝）；
      - JSON 损坏 / 任务标识归一失败 → ValueError（load_state 不静默，
        绝不以默认值顶替）；
      - 任务身份校验：盘上内容归一标识必须等于目标 task_id（目录与
        内容错位的账本拒绝作为事务基底）；
      - schema 校验：validate_state 非空即 ValueError——schema 残缺的
        盘面绝不作为事务基底，也绝不被整体态默认值静默覆盖。
    """
    current = load_state(repo_root, transaction_task_id)
    if current is None:
        if allow_missing:
            return None
        raise ValueError(messages.STATE_TX_TASK_MISSING % transaction_task_id)
    if _ledger_is_pre_32(current):
        raise ValueError(messages.TASK_NEEDS_MIGRATION % transaction_task_id)
    disk_id = normalize_task_id(current)
    if disk_id != transaction_task_id:
        raise ValueError(
            messages.STATE_TX_ID_MISMATCH % (disk_id, transaction_task_id))
    errors = validate_state(current)
    if errors:
        raise ValueError(
            messages.STATE_TX_SCHEMA_INVALID % "; ".join(errors))
    return current


def _transaction_commit(path, transaction_task_id, new_state):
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
    if new_state.get("task_id") != transaction_task_id:
        raise ValueError(
            messages.STATE_TX_NEW_TASK_ID_MISMATCH
            % (new_state.get("task_id"), transaction_task_id))
    atomic_write_json(path, new_state, sort_keys=False)
    return path


def update_task_state(repo_root, task_id, mutate, *,
                      allow_missing=False, after_commit=None,
                      lock_timeout_seconds=None) -> dict:
    """per-task 读-改-校验-写状态事务原语。

    单锁单事务（本函数是唯一锁持有者，绝不嵌套取锁）：
      1. 取目标 state.json 的 durable_io 独占锁（<state.json>.lock）；
      2. 锁内严格重读当前字节（_transaction_state：缺失仅在
         allow_missing=True 时放行；pre-3.2 旧账本 / JSON 损坏 / 任务
         标识错位 / schema 残缺一律 ValueError——损坏盘面绝不被覆盖）；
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
      6. after_commit（关键字专用，可省）：非 None 时在 _transaction_
         commit 返回后、锁释放前以 after_commit(new_state) 调用一次
         （new_state = mutate 的返回值，即已提交并落盘的状态）。钩子
         在锁内运行——这是「锁内零 git / 子进程 I/O」的唯一许可例外
         ：它只允许触碰写者守卫记录（经 writer_guard.acquire_at /
         release_at / held_by，规范仓库根必须在取锁之前解析好），绝
         不 git / 子进程 / canonical_root；钩子的异常原样上抛（锁照
         常释放）。None（缺省）→ 行为与不带钩子完全一致；
      7. 释放锁，返回新 state。

    lock_timeout_seconds（关键字专用，可省）→ None（缺省）取
    exclusive_lock 的默认等待（10 秒）；非 bool 且 >= 0 的数字原样
    作为 timeout_seconds= 传给 exclusive_lock（0 表示一拿不到锁立即
    放弃）；其余取值在取锁之前抛
    ValueError(messages.STATE_TX_LOCK_TIMEOUT_INVALID % …)——盘面
    零副作用（锁从未被取过）。补偿路径用它把第二次等待压到 2 秒，
    reserve 自身的事务恒用默认等待。

    journal 事件由调用方在本函数成功返回（提交成功）后追加——状态与
    账本跨文件非 ACID（崩溃窗口如实存在）。锁忙超时（缺省 10 秒，
    或显式 lock_timeout_seconds 耗尽）以 durable_io.LockBusyError
    原样上抛（确定型失败，绝不无限等待）。
    """
    lock_kwargs = {}
    if lock_timeout_seconds is not None:
        if isinstance(lock_timeout_seconds, bool) \
                or not isinstance(lock_timeout_seconds, (int, float)) \
                or lock_timeout_seconds < 0:
            raise ValueError(
                messages.STATE_TX_LOCK_TIMEOUT_INVALID
                % (lock_timeout_seconds,))
        lock_kwargs["timeout_seconds"] = lock_timeout_seconds
    path = state_path(repo_root, task_id)
    with exclusive_lock(_state_lock_path(repo_root, task_id), **lock_kwargs):
        current = _transaction_state(repo_root, task_id,
                                     allow_missing=allow_missing)
        new_state = mutate(current)
        if not isinstance(new_state, dict):
            raise ValueError(
                messages.STATE_TX_MUTATE_RETURN_INVALID
                % type(new_state).__name__)
        _transition_errors(current, new_state.get("status"))
        _transaction_commit(path, task_id, new_state)
        if after_commit is not None:
            after_commit(new_state)
    return new_state


def save_state(repo_root, state, *, task_id=None) -> pathlib.Path:
    """校验并原子保存状态文件，返回最终路径。

    - validate_state 有错误 → ValueError（错误清单拼接）；
    - 写入路径的 task_id 取参数 task_id，否则取 state["task_id"]；
    - 目录 / 内容一致性：显式 task_id 参数非 None 时必须等于
      state["task_id"]，不一致 → ValueError；
    - per-task 事务：先取 <state.json>.lock 独占锁，锁内严格重读盘上
      现状（缺失视为首存放行；pre-3.2 旧账本 / JSON 损坏 / 任务标识
      错位 / schema 残缺一律 ValueError——旧账本与损坏盘面绝不被
      覆盖），再过状态转换门（TASK_TRANSITIONS；终态一律不得静默
      重开；旧 == 新同态重放放行），最后原子替换落盘并释放锁；
    - 本函数是「整体态替换」语义：写入调用方提供的完整 state（过期
      整态 dict 会覆盖盘上无关新字段——字段级并发安全必须走
      update_task_state 的读-改-写事务）；
    - 目录不存在自动创建（durable_io 负责）；
    - 原子写：复用 runtime.durable_io.atomic_write_json。
    """
    errors = validate_state(state)
    if errors:
        raise ValueError(messages.STATE_SAVE_INVALID % "; ".join(errors))
    tid = task_id if task_id is not None else state["task_id"]
    if task_id is not None and task_id != state.get("task_id"):
        raise ValueError(
            messages.STATE_SAVE_DIR_ID_MISMATCH
            % (task_id, state.get("task_id")))
    path = state_path(repo_root, tid)
    with exclusive_lock(_state_lock_path(repo_root, tid)):
        current = _transaction_state(repo_root, tid, allow_missing=True)
        _transition_errors(current, state.get("status"))
        _transaction_commit(path, tid, state)
    return path


def load_state(repo_root, task_id) -> "dict | None":
    """读取任务状态文件；文件不存在 → None；JSON 损坏 → ValueError（不静默）。

    只做任务标识归一（normalize_task_id，只认 task_id 键）并把结果
    写回 raw["task_id"]。本函数不做 schema 校验（读原样返回）——消费
    方载入后经 validate_state 校验。pre-3.2 旧账本（schema 键缺失或
    != 3）照常返回：只读可用，写入口（save_state /
    update_task_state）一律拒绝，绝不自动升级。
    文件存在而内容是 JSON null → ValueError（非对象内容，按损坏处
    理，绝不报告成「任务缺失」——base 口径；文件缺失才返回 None）。
    """
    raw = _read_state_raw(repo_root, task_id)
    if raw is _STATE_MISSING:
        return None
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
    """扫描 tasks_root 下全部子目录，返回任务五分类 dict。

    返回结构（五个键恒存在，桶内条目均为 (目录名, reason) 二元组，
    按目录名排序）：
      - "active"：state.json 可读、schema == 3 且 status ∈
        {active, waiting_user}（reason 为 status 字符串）；
      - "terminal"：status ∈ TERMINAL_STATUSES（reason 为 status 字符串）；
      - "corrupt"：state.json 存在但 JSON 损坏 / 任务标识归一失败
        （ValueError）、读取时 OSError，或 status 不在五态词汇内
        (reason 用英文 "unknown status: <status>")；
      - "orphaned"：目录存在但无 state.json（reason 为「无 state.json」）。
        目录存在而 state.json 内容是 JSON null 不进 orphaned——非对象
        内容按损坏处理（raw 为 None 时进 corrupt，not-a-dict reason）。
    发现完整性语义：损坏的 state.json 不再被解释成「没有任务」——
    corrupt 与 orphaned 都被显式报告，由调用方决定拦截或降级。
    pre-3.2 旧账本归入 needs_migration（reason 为英文短语），不进
    active 也不进 corrupt——旧账本不是错误，是迁移候选。分类顺序：
    先看 schema（_ledger_is_pre_32），后归一任务标识——缺 `task_id`
    的 pre-3.2 旧账本归 needs_migration（不进 corrupt）；schema-3 账
    本缺 task_id 仍归 corrupt。raw 非 dict（含 JSON null 解析出的
    None）归 corrupt（not-a-dict reason）。tasks_root 不存在 → 五桶
    全空；tasks_root 下的非目录项
    跳过；单目录解析失败不中断扫描（健壮性优先）。
    """
    discovery = {"active": [], "terminal": [], "corrupt": [],
                 "orphaned": [], "needs_migration": []}
    root = tasks_root(repo_root)
    if not root.is_dir():
        return discovery
    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        if not entry.is_dir():
            continue
        try:
            raw = _read_state_raw(repo_root, entry.name)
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
        if raw is _STATE_MISSING:
            discovery["orphaned"].append(
                (entry.name, messages.STATE_DISCOVER_NO_STATE))
            continue
        if not isinstance(raw, dict):
            discovery["corrupt"].append(
                (entry.name, _short_reason(
                    messages.STATE_DISCOVER_CORRUPT
                    % messages.STATE_NORMALIZE_NOT_DICT)))
            continue
        if _ledger_is_pre_32(raw):
            discovery["needs_migration"].append(
                (entry.name, messages.STATE_DISCOVER_NEEDS_MIGRATION
                 % SCHEMA_VERSION))
            continue
        try:
            normalize_task_id(raw)
        except ValueError as exc:
            discovery["corrupt"].append(
                (entry.name, _short_reason(
                    messages.STATE_DISCOVER_CORRUPT % exc)))
            continue
        status = raw.get("status")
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

    旧账本（needs_migration 桶）不再算进 active。单个任务目录解析
    处理失败（JSON 损坏 / 缺任务标识 / 无 state.json / 读取时 OSError /
    未知 status / 旧账本）不进 active，也不中断扫描。
    """
    return [name for name, _status in discover_tasks(repo_root)["active"]]
