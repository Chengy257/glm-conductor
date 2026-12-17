#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3 任务生命周期层（task lifecycle）。

职责：
    v3 任务生命周期的唯一编排入口：在状态层（runtime.state）与任务级
    变更标识（runtime.change_id）之上，提供 v3 CLI 需要的小而全操作面
    ——任务启动、实施 run 记账、任务级验证 / 终审记录（两个顺序闸 +
    修复轮上限）、唤醒武装与唤醒恢复记账、状态推进、终态收尾
    （journal 事件 + 写者守卫释放）。

    全部记录都是任务级最小记录：validation / review 各一条，新鲜度
    锚定 change_id；review 只在全部实施之后（终审顺序闸），fix-first
    受修复轮上限约束、rethink 归零。绝不镜像宿主子代理生命周期，
    绝不写 receipt，无逐单元证据面。

接口：
    start_task(repo_root, task_id, goal, blocks, options)
        校验后持久化 v3 state（options 恒含 assure / final_review /
        worker_model（必需）/ resume 四键；worker_model 缺失 →
        TypeError）；任务已存在即拒绝（绝不覆盖
        既有账本，含损坏文件——load_state 抛 ValueError）；成功后落
        task_started 事件。
    load_task(repo_root, task_id)
        读取任务状态 → dict | None（只做 state.load_state；JSON 损坏
        抛 ValueError）。
    record_launch(repo_root, task_id, run_id, kind="implement",
                  resumed_from=None)
        实施 run 记账：在生效仓库根上 writer_guard.acquire 取得（或
        重入更新）本仓库写者守卫（冲突方持有即拒绝——报冲突方
        task_id）；向 workflow_runs 追加恰一条 {run_id, kind,
        resumed_from, recorded_at}（锁内对新鲜 state 施加，复核非终
        态）；镜像 runtime.workflow.adapter.record_run 的 run-id 关联
        单据（账本根锚定）；落 workflow_started 事件。
    record_validation(repo_root, task_id, status, summary=None,
                      commands=None)
        任务级验证记录（status ∈ passed/failed；零 run 任务拒绝——
        实施必须先交给工作流，compile、CreateWorkflow、launch）；
        change_id 经 runtime.change_id.compute_change_id 现算现存
        （相关改动文件集 = ownership scope 并集 ∩ git 工作区实际改
        动）；记录块含 recorded_at（v3 顺序闸二的新鲜度锚）。
    record_review(repo_root, task_id, reviewer, verdict, findings=None,
                  max_fix_rounds=2)
        任务级终审记录（verdict ∈ ship/fix-first/rethink/pending）；
        零 run 任务拒绝；两个顺序闸：闸一要求 validation 完整记录
        （status / change_id / recorded_at 齐备）；闸二要求验收后未
        再启动实施 run（workflow_runs 最大 recorded_at 不得晚于
        validation.recorded_at——先完成全部实施并重新 validate）。
        裁决对 fix_rounds 的影响：fix-first 加一（超过 max_fix_rounds
        → 不记录本次评审并把活动任务停泊进 waiting_user——任务停下
        等用户，R1 §8）、rethink 归零、ship 不变；记录块 round 取本
        次裁决前已有的 fix_rounds。
    arm_wake(repo_root, task_id, carrier_id, wake_at)
        auto 模式唤醒武装：写入 resume 的 carrier_id / wake_at /
        armed_at（当前时间戳），wake_state 置 "armed"；waiting_user
        任务拒绝（先经 wake <task_id> --resume 转回 active）、manual
        模式拒绝；落 wake_armed 事件。
    record_wake_resumed(repo_root, task_id)
        定时唤醒恢复记账：resume.count 加一并置 wake_state 为
        "fired"（carrier_id 保留供追溯）；waiting_user 任务转回
        active；预算耗尽拒绝；落 wake_resumed 事件。
    set_status(repo_root, task_id, new_status)
        状态推进：只接受 active 与 waiting_user（终态只能经
        complete / fail / cancel）；迁移按 state.TASK_TRANSITIONS
        （旧 == 新幂等放行）；目标为 waiting_user 时事务内清掉计时中
        的唤醒载体（armed → none，carrier_id 保留）；迁入 waiting_user
        落 waiting_user 事件，迁入 active 不落事件。
    complete(repo_root, task_id) / fail(...) / cancel(...)
        终态收尾：迁移到 completed / failed / cancelled + 统一
        task_finished 事件（payload 含 outcome 与 from）+ 在生效仓库
        根上释放写者守卫（幂等；守卫属其它任务时不误删）；同终态
        重放幂等放行（事件与释放重做），跨终态迁移一律拒绝。

journal 词汇（TASK_JOURNAL_EVENTS，恰八名，再导出 journal.TASK_EVENTS）：
    task_started / workflow_started / validation_recorded /
    review_recorded / wake_armed / wake_resumed / waiting_user /
    task_finished。
    本模块追加的事件名绝不出此表；也绝不经由任何通用状态迁移入口
    追加词汇外事件——状态门用 state.TASK_TRANSITIONS 自己走，落盘
    一律经 state.update_task_state 状态事务。

状态写盘纪律：
    本模块全部状态变更入口一律经 state.update_task_state 单锁事务落
    盘：任务缺失的结构性拒绝与全部慢观察（change_id 的 git 现算、
    写者守卫 acquire / release）在锁外执行，操作专属变更在锁内对新
    鲜 state 应用并复核既有前置（终态冻结 / 迁移门 / 顺序闸 / 预算
    不变量）——过时整态 dict 绝不覆盖盘上无关新字段。journal 事件
    仅在事务提交成功后追加。

变更标识的相关改动文件集：
    ownership_scopes(task_state) = blocks 全节点 ownership scope 并
    集（去重排序；DAG 声明的 glob 语言，绝不当作字面文件路径哈希）。
    relevant_changed_files(task_state, repo_root) = scope 并集拥有的
    当前 git 实际改动文件（ownership.git_touched_files +
    ownership.classify_paths，在 resolve_repository_root 生效根上求
    值）。record_validation / record_review 与完成守卫的新鲜度比对
    必须同调 relevant_changed_files，change_id 才可比。

依赖：
    仅 Python 3 标准库 + runtime.state / runtime.change_id /
    runtime.ownership（touched 清单与 scope 匹配）/ runtime.journal /
    runtime.writer_guard / runtime.workflow.adapter（只写关联单据，
    绝不启动任何 Workflow）；零第三方依赖，3.7 兼容（注解引号形式）。
    结构性拒绝一律 ValueError（TypeError 只用于 options /
    worker_model 缺失这类调用方编程错误）；change_id 求值的结构性错
    误（非 git 仓库等）以 change_id.ChangeIdError 原样上抛；touched
    清单 / scope 匹配的结构性错误以 ownership.OwnershipError 原样
    上抛。
"""

from datetime import datetime, timezone

from runtime import change_id, journal, messages, ownership, state, writer_guard
from runtime.workflow import adapter as workflow_adapter

# —— 任务级 journal 事件词汇（恰八名；本模块追加的事件名绝不出此表） ——

# 再导出 journal.TASK_EVENTS（单源：journal 层强制成员资格，本层只
# 声明同一词汇）。
TASK_JOURNAL_EVENTS = journal.TASK_EVENTS

# set_status 的可设置状态词汇（恰两值；终态只能经 complete / fail /
# cancel 收尾产生）
_SETTABLE_STATUSES = ("active", "waiting_user")


# —— 内部助手 ——

def _utc_now() -> str:
    """v3 统一时间戳口径：UTC ISO8601（毫秒精度）。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _parse_ts(value) -> datetime:
    """解析 ISO8601 时间戳为 datetime（带 Z 的先把 Z 换成 +00:00）。

    仅用于内存内时间比较（record_review 顺序闸二）；解析失败抛
    ValueError 自然上抛——schema 已保证 recorded_at 为非空 str。
    """
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _load_task_state(repo_root, task_id) -> dict:
    """载入可操作的任务状态；缺失 → ValueError。

    与 load_task 的差别：任务缺失不返回 None 而是拒绝——全部变更入口
    的目标都必须是已存在的任务；JSON 损坏由 state.load_state 抛
    ValueError 自然上抛（绝不覆盖损坏文件）。
    """
    st = state.load_state(repo_root, task_id)
    if st is None:
        raise ValueError(messages.TASK_MISSING % task_id)
    return st


def _ensure_not_terminal(st, op) -> None:
    """终态冻结：status 已是终态时拒绝一切记录 / 改写（op 为入口名）。

    终态任务的 validation / review / workflow_runs / resume 一律冻结
    （终态不得再有新事实落账）。
    """
    status = st.get("status")
    if status in state.TERMINAL_STATUSES:
        raise ValueError(
            messages.TASK_TERMINAL_FROZEN
            % (op, st.get("task_id"), status))


def _ensure_transition_allowed(st, new_status, op) -> None:
    """按 state.TASK_TRANSITIONS 校验一次 status 迁移；非法 → ValueError。

    与 state._transition_errors 同一矩阵、同一规则（旧 == 新放行；终
    态无表项 = 任何变化拒绝），但落盘走 state.update_task_state 状态
    事务（其转换门会对锁内新鲜 state 再校验一次）。
    """
    old_status = st.get("status")
    if old_status == new_status:
        return
    allowed = state.TASK_TRANSITIONS.get(old_status, ())
    if new_status not in allowed:
        targets = ", ".join(allowed) if allowed \
            else messages.TASK_TRANSITION_NO_TARGETS
        raise ValueError(
            messages.TASK_TRANSITION_DISALLOWED
            % (op, old_status, new_status, old_status, targets))


def _ensure_has_workflow_run(st, task_id, op) -> None:
    """零 run 拦截：任务还没有任何实施 run → ValueError。

    record_validation / record_review 共用：验收与终审是对实施 run
    结果的记账，实施必须先交给工作流（compile、CreateWorkflow、
    launch）——「主会话不实施」在任务层由这一步获得机械保证。
    """
    runs = st.get("workflow_runs")
    if not isinstance(runs, list) or not runs:
        raise ValueError(messages.TASK_NO_WORKFLOW_RUN % (op, task_id))


# —— 相关路径派生与相关改动文件集（完成守卫共用的同一派生） ——

def ownership_scopes(task_state) -> "list[str]":
    """派生任务 ownership scope 并集：blocks 全节点 ownership 非空字符串并集。

    这是 blocks 声明层（glob 语言）的 scope 汇总原语，供完成守卫与
    relevant_changed_files 共用：
      - 遍历 task_state["blocks"]（缺键 / 非数组 / 条目非 dict 一律
        跳过——形状纠错归 state.validate_state，本函数是容错派生）；
      - 收集每节点 ownership 内全部非空字符串 scope；
      - 去重并按 str 排序返回。
    空 blocks → 空列表。返回值是 scope 字符串（ownership 模式语言），
    绝不当作字面文件路径哈希——实际改动文件集由 relevant_changed_files
    经 ownership 模块解析。
    """
    paths = set()
    if not isinstance(task_state, dict):
        return []
    blocks = task_state.get("blocks")
    if not isinstance(blocks, list):
        return []
    for node in blocks:
        if not isinstance(node, dict):
            continue
        scopes = node.get("ownership")
        if not isinstance(scopes, (list, tuple)):
            continue
        for scope in scopes:
            if isinstance(scope, str) and scope != "":
                paths.add(scope)
    return sorted(paths)


def relevant_changed_files(task_state, repo_root) -> "list[str]":
    """解析任务相关改动文件集：scope 并集拥有的当前 git 实际改动文件。

    这是 record_validation / record_review 存 change_id 与完成守卫
    新鲜度比对共用的唯一文件集派生（两侧同调此函数，change_id 才可
    比）。责任分离：ownership scopes（blocks 声明）→ ownership 模块
    解析仓库实际 touched 文件 → 任务级相关改动文件集 → change_id
    哈希精确文件 + 基线修订（scope 的 glob 语言绝不教给 change_id）：
      - scopes = ownership_scopes(task_state)（blocks 声明的并集）；
      - effective_root = state.resolve_repository_root(task_state,
        repo_root)（RB-2：绑定优先、账本根回退）；
      - touched = ownership.git_touched_files(effective_root)；
      - owned, _out = ownership.classify_paths(touched, scopes)；
      - 返回 sorted(set(owned))。
    结构性错误（OwnershipError）原样上抛；空 scope → 空列表。
    """
    scopes = ownership_scopes(task_state)
    if not scopes:
        return []
    effective_root = state.resolve_repository_root(task_state, repo_root)
    touched = ownership.git_touched_files(effective_root)
    owned, _out = ownership.classify_paths(touched, scopes)
    return sorted(set(owned))


def _compute_change_id(st, repo_root) -> str:
    """按任务绑定仓库根（RB-2）现算 change_id（文件集见
    relevant_changed_files）。

    绑定优先、账本根回退（state.resolve_repository_root）；非 git
    仓库等结构性错误以 ChangeIdError 原样上抛。
    """
    effective_root = state.resolve_repository_root(st, repo_root)
    return change_id.compute_change_id(
        effective_root, relevant_changed_files(st, repo_root))


# —— 启动 / 读取 ——

def start_task(repo_root, task_id, goal, blocks, options) -> dict:
    """校验并持久化一个新任务，返回构造出的完整状态 dict。

    - options 为 dict：assure（缺省 "standard"）/ final_review（缺省
      True）/ worker_model（必需，缺失 → TypeError）/ resume（dict
      或 None，缺省 None）；options 非 dict → TypeError；
      v3 的免确认是仓库级配置（config.auto_approve_workflow），与
      任务无关——本函数不再从 options 读取任何同名项；
    - 持久化前显式 validate_state（聚合英文错误，任一错误即拒绝且零
      落盘，消息用 "; " 连接）；state.update_task_state 状态事务
      （首存放行）的再校验二次把关；锁内复核任务仍不存在——预检与提
      交之间被并发创建的任务绝不以过时整态 dict 覆盖；
    - 任务已存在（盘上有 state.json，含损坏文件——load_state 抛
      ValueError）即拒绝：绝不静默覆盖既有任务账本；
    - 仓库根绑定（RB-2）：repository.root 记为 repo_root 的归一绝对
      路径；写者守卫关联发生在实施启动时（record_launch），本函数
      绝不 acquire；
    - 成功后落 task_started 事件（payload：assure / final_review /
      worker_model；仅在状态事务提交成功后追加）。
    """
    if not isinstance(options, dict):
        raise TypeError(
            messages.TASK_START_OPTIONS_TYPE % type(options).__name__)
    if "worker_model" not in options:
        raise TypeError(messages.TASK_START_WORKER_MODEL_REQUIRED)
    if state.load_state(repo_root, task_id) is not None:
        raise ValueError(messages.TASK_START_ALREADY_EXISTS % task_id)
    st = state.new_task_state(
        task_id, goal, repository_root=repo_root, blocks=blocks,
        assure=options.get("assure", "standard"),
        final_review=options.get("final_review", True),
        worker_model=options["worker_model"],
        resume=options.get("resume"))
    errors = state.validate_state(st)
    if errors:
        raise ValueError(
            messages.TASK_START_STATE_INVALID % "; ".join(errors))

    def _mutate(current):
        # 锁内新鲜盘面复核：预检与提交之间任务被并发创建即拒绝
        if current is not None:
            raise ValueError(
                messages.TASK_START_ALREADY_EXISTS % task_id)
        return st

    state.update_task_state(repo_root, task_id, _mutate, allow_missing=True)
    journal.append_event(
        repo_root, task_id,
        {"event": "task_started", "assure": st["assure"],
         "final_review": st["final_review"],
         "worker_model": st["worker_model"]})
    return st


def load_task(repo_root, task_id) -> "dict | None":
    """读取任务状态 → dict | None（文件不存在 → None）。

    只做 state.load_state（v2 的遗留检测面已退役）；JSON 损坏由
    state.load_state 抛 ValueError 自然上抛（不静默）。
    """
    return state.load_state(repo_root, task_id)


# —— 实施 run 记账 ——

def record_launch(repo_root, task_id, run_id, kind="implement",
                  resumed_from=None) -> dict:
    """记录一次实施 run 启动，返回更新后的状态 dict。

    四步（顺序固定）：
      0. 形状闸：run_id 非空 str；kind ∈ RUN_KINDS；resumed_from 为
         None 或非空 str——词汇外一律 ValueError（先校验后写盘零副
         作用）；
      1. 写者守卫：在生效仓库根（resolve_repository_root：绑定优先、
         账本根回退）上 writer_guard.acquire（同任务重入更新语义；
         冲突方持有 → ValueError 报冲突方 task_id——宁可拒绝记账）；
      2. 向 workflow_runs 追加 {run_id, kind, resumed_from,
         recorded_at}（state.update_task_state 状态事务内对新鲜
         state 施加，终态冻结锁内复核）；
      3. 镜像 runtime.workflow.adapter.record_run（run-id 关联单据，
         落账本根 repo_root 的 .glm-conductor/workflow-runs/）；
      4. 落 workflow_started 事件（payload：workflow_run_id / kind /
         resumed_from）。
    """
    if not isinstance(run_id, str) or run_id == "":
        raise ValueError(messages.TASK_LAUNCH_RUN_ID_EMPTY % (run_id,))
    if kind not in state.RUN_KINDS:
        raise ValueError(
            messages.TASK_LAUNCH_KIND_INVALID
            % (kind, ", ".join(state.RUN_KINDS)))
    if resumed_from is not None and (
            not isinstance(resumed_from, str) or resumed_from == ""):
        raise ValueError(
            messages.TASK_LAUNCH_RESUMED_FROM_INVALID % (resumed_from,))
    st = _load_task_state(repo_root, task_id)
    _ensure_not_terminal(st, "record_launch")
    effective_root = state.resolve_repository_root(st, repo_root)
    outcome = writer_guard.acquire(
        effective_root, task_id, workflow_run_id=run_id)
    if not outcome.get("ok"):
        conflict = outcome.get("conflict") or {}
        raise ValueError(
            messages.TASK_LAUNCH_GUARD_CONFLICT
            % (conflict.get("task_id"), conflict.get("workflow_run_id"),
               task_id))
    recorded_at = _utc_now()

    def _mutate(current):
        # 锁内新鲜盘面复核终态冻结；run 记账施加在锁内新鲜 state 上
        _ensure_not_terminal(current, "record_launch")
        current["workflow_runs"].append({
            "run_id": run_id,
            "kind": kind,
            "resumed_from": resumed_from,
            "recorded_at": recorded_at,
        })
        return current

    new_state = state.update_task_state(repo_root, task_id, _mutate)
    workflow_adapter.record_run(task_id, run_id, repo_root=repo_root)
    journal.append_event(
        repo_root, task_id,
        {"event": "workflow_started", "workflow_run_id": run_id,
         "kind": kind, "resumed_from": resumed_from})
    return new_state


# —— 任务级验证 / 终审记录 ——

def _require_validation_record(st, task_id) -> None:
    """终审顺序闸一：validation 完整记录才放行，否则 ValueError。

    完整记录 = status 非 None、change_id 与 recorded_at 均为非空 str
    （v3 新增 recorded_at 锚——顺序闸二的时间比较靠它；只经
    record_validation 产生）。record_review 预检与锁内复核共用。
    """
    validation = st.get("validation")
    if not isinstance(validation, dict) \
            or validation.get("status") is None \
            or not isinstance(validation.get("change_id"), str) \
            or validation.get("change_id") == "" \
            or not isinstance(validation.get("recorded_at"), str) \
            or validation.get("recorded_at") == "":
        raise ValueError(
            messages.TASK_REVIEW_NO_VALIDATION % task_id)


def _ensure_review_after_last_run(st, task_id) -> None:
    """终审顺序闸二：验收之后不得再启动实施 run（终审只能在全部实施之后）。

    workflow_runs 非空时取其中最大 recorded_at（ISO 字符串解析为
    datetime 比较，绝不字符串比较；带 Z 的先换 +00:00）；validation.
    recorded_at 早于它 → ValueError（先完成全部实施并重新 validate）。
    前置：顺序闸一已通过（validation.recorded_at 为非空 str）。
    """
    runs = st.get("workflow_runs")
    if not isinstance(runs, list) or not runs:
        return
    validation = st.get("validation")
    last_run = max(
        runs, key=lambda run: _parse_ts(run.get("recorded_at")))
    if _parse_ts(validation.get("recorded_at")) < _parse_ts(
            last_run.get("recorded_at")):
        raise ValueError(
            messages.TASK_REVIEW_STALE_AFTER_LAUNCH
            % (last_run.get("recorded_at"),
               validation.get("recorded_at"), task_id))


def record_validation(repo_root, task_id, status, summary=None,
                      commands=None) -> dict:
    """记录任务级验证结果（passed / failed），返回更新后的状态 dict。

    - status ∈ state.VALIDATION_STATUSES（passed / failed），词汇外
      拒绝；终态任务冻结（_ensure_not_terminal）；
    - 零 run 拦截：workflow_runs 为空 → 拒绝（实施必须先交给工作流
      ——compile、CreateWorkflow、launch；零 run 检查排在全部既有
      预检之后、change_id 现算之前，既有测试断言的拒绝消息不变；
      锁内复核里排在终态复核之后）；
    - change_id 经 compute_change_id 现算现存（git 观察在状态锁外执
      行，记录块在 state.update_task_state 事务内对锁内新鲜 state 应
      用，终态冻结锁内复核）；
    - 记录块恰五键：status / change_id / summary / commands /
      recorded_at（当前 UTC 时间戳——v3 顺序闸的新鲜度锚）；
    - 成功后落 validation_recorded 事件（含 status 与 change_id；仅
      在状态事务提交成功后追加）。
    """
    if status not in state.VALIDATION_STATUSES:
        raise ValueError(
            messages.TASK_RECORD_VALIDATION_STATUS_INVALID
            % (status, ", ".join(state.VALIDATION_STATUSES)))
    if summary is not None and (not isinstance(summary, str)
                                or summary == ""):
        raise ValueError(
            messages.TASK_RECORD_VALIDATION_SUMMARY_INVALID % (summary,))
    if commands is not None:
        if not isinstance(commands, (list, tuple)):
            raise ValueError(
                messages.TASK_RECORD_VALIDATION_COMMANDS_TYPE
                % type(commands).__name__)
        for item in commands:
            if not isinstance(item, str) or item == "":
                raise ValueError(
                    messages.TASK_RECORD_VALIDATION_COMMAND_ITEM_EMPTY)
    st = _load_task_state(repo_root, task_id)
    _ensure_not_terminal(st, "record_validation")
    # 零 run 拦截（锁外预检，排在全部既有预检之后、change_id 现算之前）
    _ensure_has_workflow_run(st, task_id, "record_validation")
    # git 观察（change_id 现算）在状态锁外执行（慢 I/O 绝不入锁），
    # 记录块在锁内事务中对新鲜 state 应用
    change_id_value = _compute_change_id(st, repo_root)
    validation_record = {
        "status": status,
        "change_id": change_id_value,
        "summary": summary,
        "commands": list(commands) if commands is not None else None,
        "recorded_at": _utc_now(),
    }

    def _mutate(current):
        _ensure_not_terminal(current, "record_validation")
        # 零 run 拦截锁内复核：排在终态复核之后
        _ensure_has_workflow_run(current, task_id, "record_validation")
        current["validation"] = validation_record
        return current

    new_state = state.update_task_state(repo_root, task_id, _mutate)
    journal.append_event(
        repo_root, task_id,
        {"event": "validation_recorded", "status": status,
         "change_id": change_id_value})
    return new_state


# —— 修复轮上限停泊（R1 §8） ——

def _park_for_fix_round_cap(repo_root, task_id, st) -> dict:
    """修复轮上限命中时把活动任务停泊进 waiting_user（R1 §8）。

    任务状态为 active → 经一次 set_status 状态事务迁入 waiting_user
    （落 waiting_user 事件，from = 原状态）；已是 waiting_user → 不重
    复迁移（set_status 同态幂等，不落事件、零迁移）。返回迁移后的状态。
    """
    if st.get("status") == "waiting_user":
        return st
    return set_status(repo_root, task_id, "waiting_user")


def record_review(repo_root, task_id, reviewer, verdict, findings=None,
                  max_fix_rounds=2) -> dict:
    """记录任务级终审裁决（ship / fix-first / rethink / pending），返回更新后的状态。

    - reviewer：非空 str；verdict ∈ state.REVIEW_VERDICTS；findings：
      可选非空 str 或 None；max_fix_rounds：int（bool 不算）且 >= 0，
      否则 ValueError；终态任务冻结；
    - verdict "pending"（终审进行中登记）：findings 给出 → ValueError
      （发现归最终裁决）；记录块 findings 恒 None、round 取当前
      fix_rounds；**不改变** fix_rounds；随后的 ship / fix-first /
      rethink 再调用会覆盖这条记录；修复轮上限只对 fix-first 生效
      （pending 不触上限、不停泊）；
    - 顺序闸一（先验证后评审）：validation 完整记录（status /
      change_id / recorded_at 齐备），否则拒绝；
    - 顺序闸二（终审只能在全部实施之后）：workflow_runs 非空时最大
      recorded_at 不得晚于 validation.recorded_at（datetime 比较），
      否则拒绝——最后一次验收之后又启动过实施 run 时，必须先完成全
      部实施并重新 validate；
    - 零 run 拦截：workflow_runs 为空 → 拒绝（检查排在全部既有预检
      之后、change_id 现算之前；锁内复核排在终态与顺序闸复核之后）；
    - 裁决对 fix_rounds 影响：fix-first 加一（fix_rounds + 1 超过
      max_fix_rounds → 不记录本次评审，先把活动任务停泊进 waiting_user
      （一次状态事务；已是 waiting_user 不重复迁移），再抛 ValueError
      ——修复轮上限已到，任务停下等用户，R1 §8）、rethink 归零、
      ship 不变；
    - 记录块恰五键：reviewer / verdict / change_id / findings /
      round（round = 本次裁决前已有的 fix_rounds）；
    - 闸与裁决全部在锁内对新鲜 state 权威复核（预检快速失败）；
    - 成功后落 review_recorded 事件（payload：reviewer / verdict /
      change_id / round；仅在状态事务提交成功后追加）。
    """
    if not isinstance(reviewer, str) or reviewer == "":
        raise ValueError(
            messages.TASK_RECORD_REVIEW_REVIEWER_EMPTY % (reviewer,))
    if verdict not in state.REVIEW_VERDICTS:
        raise ValueError(
            messages.TASK_RECORD_REVIEW_VERDICT_INVALID
            % (verdict, ", ".join(state.REVIEW_VERDICTS)))
    if findings is not None and (not isinstance(findings, str)
                                 or findings == ""):
        raise ValueError(
            messages.TASK_RECORD_REVIEW_FINDINGS_INVALID % (findings,))
    if verdict == "pending" and findings is not None:
        raise ValueError(messages.TASK_REVIEW_PENDING_FINDINGS_INVALID)
    if isinstance(max_fix_rounds, bool) or not isinstance(
            max_fix_rounds, int) or max_fix_rounds < 0:
        raise ValueError(
            messages.TASK_REVIEW_MAX_FIX_ROUNDS_INVALID
            % (max_fix_rounds,))
    st = _load_task_state(repo_root, task_id)
    _ensure_not_terminal(st, "record_review")
    _require_validation_record(st, task_id)
    _ensure_review_after_last_run(st, task_id)
    # 修复轮上限预检（锁外快速失败）：命中即不记录本次评审——先把
    # 活动任务停泊进 waiting_user（一次状态事务；已是 waiting_user
    # 不重复迁移），再抛上限错误（R1 §8）
    fix_rounds = st.get("fix_rounds")
    if isinstance(fix_rounds, bool) or not isinstance(fix_rounds, int):
        fix_rounds = 0
    if verdict == "fix-first" and fix_rounds + 1 > max_fix_rounds:
        _park_for_fix_round_cap(repo_root, task_id, st)
        raise ValueError(
            messages.TASK_REVIEW_FIX_ROUND_CAP_PARKED % (max_fix_rounds,))
    # 零 run 拦截（锁外预检，排在全部既有预检之后、change_id 现算之前）
    _ensure_has_workflow_run(st, task_id, "record_review")
    # git 观察（change_id 现算）在状态锁外执行，记录块锁内应用
    change_id_value = _compute_change_id(st, repo_root)
    review_holder = {"round": None}

    def _mutate(current):
        _ensure_not_terminal(current, "record_review")
        _require_validation_record(current, task_id)
        _ensure_review_after_last_run(current, task_id)
        # 零 run 拦截锁内复核（排在终态与顺序闸复核之后）
        _ensure_has_workflow_run(current, task_id, "record_review")
        current_fix_rounds = current.get("fix_rounds")
        if verdict == "fix-first" \
                and current_fix_rounds + 1 > max_fix_rounds:
            raise ValueError(
                messages.TASK_REVIEW_FIX_ROUND_CAP
                % (current_fix_rounds, max_fix_rounds))
        review_holder["round"] = current_fix_rounds
        current["review"] = {
            "reviewer": reviewer,
            "verdict": verdict,
            "change_id": change_id_value,
            "findings": findings,
            "round": current_fix_rounds,
        }
        if verdict == "fix-first":
            current["fix_rounds"] = current_fix_rounds + 1
        elif verdict == "rethink":
            current["fix_rounds"] = 0
        # pending：不动 fix_rounds（记录块 round 取裁决前已有的
        # fix_rounds；随后的 ship / fix-first / rethink 会覆盖此记录）
        return current

    new_state = state.update_task_state(repo_root, task_id, _mutate)
    journal.append_event(
        repo_root, task_id,
        {"event": "review_recorded", "reviewer": reviewer,
         "verdict": verdict, "change_id": change_id_value,
         "round": review_holder["round"]})
    return new_state


# —— 唤醒武装 / 唤醒恢复记账 ——

def arm_wake(repo_root, task_id, carrier_id, wake_at) -> dict:
    """武装 auto 模式的唤醒载体，返回更新后的状态 dict。

    - carrier_id / wake_at 均为非空 str（结构性拒绝 ValueError）；
    - 任务必须存在且非终态；status == "waiting_user" 拒绝（等用户期
      间不给计时器——先经 `wake <task_id> --resume` 转回 active，
      v3.1 q1 §2）；resume.mode 必须为 "auto"（manual 模式拒绝——自
      动唤醒只在显式授权的 auto 模式可用）；
    - 锁内设置 resume.carrier_id / wake_at / armed_at（当前时间戳）
      并置 wake_state = "armed"（state.update_task_state 状态事务内
      对新鲜 state 施加，终态冻结、waiting_user 拒绝与 auto 模式闸
      锁内复核）；
    - 成功后落 wake_armed 事件（payload：carrier_id / wake_at /
      count）。
    """
    if not isinstance(carrier_id, str) or carrier_id == "":
        raise ValueError(messages.TASK_ARM_ID_EMPTY % (carrier_id,))
    if not isinstance(wake_at, str) or wake_at == "":
        raise ValueError(messages.TASK_ARM_WAKE_AT_EMPTY % (wake_at,))
    st = _load_task_state(repo_root, task_id)
    _ensure_not_terminal(st, "arm_wake")
    if st.get("status") == "waiting_user":
        raise ValueError(messages.TASK_ARM_WAITING_USER % task_id)
    resume_block = st.get("resume")
    mode = (resume_block.get("mode")
            if isinstance(resume_block, dict) else None)
    if mode != "auto":
        raise ValueError(
            messages.TASK_ARM_MODE_INVALID % (task_id, mode))
    armed_at = _utc_now()
    count_holder = {"count": None}

    def _mutate(current):
        _ensure_not_terminal(current, "arm_wake")
        if current.get("status") == "waiting_user":
            raise ValueError(messages.TASK_ARM_WAITING_USER % task_id)
        block = current["resume"]
        if block.get("mode") != "auto":
            raise ValueError(
                messages.TASK_ARM_MODE_INVALID % (task_id, block.get("mode")))
        block["carrier_id"] = carrier_id
        block["wake_at"] = wake_at
        block["armed_at"] = armed_at
        block["wake_state"] = "armed"
        count_holder["count"] = block["count"]
        return current

    state.update_task_state(repo_root, task_id, _mutate)
    journal.append_event(
        repo_root, task_id,
        {"event": "wake_armed", "carrier_id": carrier_id,
         "wake_at": wake_at, "count": count_holder["count"]})
    return state.load_state(repo_root, task_id)


def record_wake_resumed(repo_root, task_id) -> dict:
    """记录一次定时唤醒恢复落账，返回更新后的状态 dict。

    - 任务必须存在且非终态；resume.mode 必须为 "auto"；resume.count
      必须小于 resume.max（预算耗尽拒绝）；
    - 锁内：count 加一、wake_state 置 "fired"（carrier_id 保留供追
      溯）；status 为 waiting_user 时置回 active（迁移经
      update_task_state 的转换门二次把关）；
    - 成功后落 wake_resumed 事件（payload：count / max，取提交后落
      盘值）。
    """
    st = _load_task_state(repo_root, task_id)
    _ensure_not_terminal(st, "record_wake_resumed")
    resume_block = st.get("resume")
    mode = (resume_block.get("mode")
            if isinstance(resume_block, dict) else None)
    if mode != "auto":
        raise ValueError(
            messages.TASK_WAKE_MODE_INVALID % (task_id, mode))
    committed = {"count": None, "max": None}

    def _mutate(current):
        _ensure_not_terminal(current, "record_wake_resumed")
        block = current["resume"]
        if block.get("mode") != "auto":
            raise ValueError(
                messages.TASK_WAKE_MODE_INVALID % (task_id, block.get("mode")))
        count = block.get("count")
        mx = block.get("max")
        if count >= mx:
            raise ValueError(
                messages.TASK_WAKE_BUDGET_EXHAUSTED
                % (task_id, count, mx))
        block["count"] = count + 1
        block["wake_state"] = "fired"
        if current.get("status") == "waiting_user":
            current["status"] = "active"
        committed["count"] = block["count"]
        committed["max"] = mx
        return current

    new_state = state.update_task_state(repo_root, task_id, _mutate)
    journal.append_event(
        repo_root, task_id,
        {"event": "wake_resumed", "count": committed["count"],
         "max": committed["max"]})
    return new_state


# —— 状态推进 ——

def set_status(repo_root, task_id, new_status) -> dict:
    """把任务状态迁移到 new_status，返回迁移后的状态 dict。

    - 只接受 active 与 waiting_user（终态只能经 complete / fail /
      cancel 收尾产生）；词汇外拒绝；
    - 迁移门与 state.TASK_TRANSITIONS 同一矩阵（旧 == 新幂等放行）；
      迁移经 state.update_task_state 状态事务落盘：锁内对新鲜 state
      复核迁移门（其转换门二次把关）；
    - 目标为 waiting_user 时：事务内若 resume.wake_state == "armed"，
      把它置为 "none"（carrier_id 保留供追溯——计时中的载体一并清
      掉，R1 §3）；其它目标状态不受影响；
    - 迁入 waiting_user（实际发生迁移）时追加 waiting_user 事件
      （payload：from = 旧状态）；迁入 active 不追加事件；同态幂等
      重放不落事件。
    """
    if new_status not in _SETTABLE_STATUSES:
        raise ValueError(
            messages.TASK_SET_STATUS_INVALID
            % (new_status, ", ".join(_SETTABLE_STATUSES)))
    st = _load_task_state(repo_root, task_id)
    _ensure_transition_allowed(st, new_status, "set_status")
    event_holder = {"committed": False, "from": None}

    def _mutate(current):
        old_status = current.get("status")
        # 锁内新鲜盘面复核迁移门（update_task_state 的转换门二次把关）
        _ensure_transition_allowed(current, new_status, "set_status")
        current["status"] = new_status
        # 目标 waiting_user：计时中的唤醒载体一并清掉（armed → none，
        # carrier_id 保留供追溯；其它目标状态不受影响，R1 §3）
        if new_status == "waiting_user":
            resume_block = current.get("resume")
            if isinstance(resume_block, dict) \
                    and resume_block.get("wake_state") == "armed":
                resume_block["wake_state"] = "none"
        # 无实际迁移（旧 == 新幂等重放）不落事件
        if old_status != new_status and new_status == "waiting_user":
            event_holder["committed"] = True
            event_holder["from"] = old_status
        return current

    new_state = state.update_task_state(repo_root, task_id, _mutate)
    if event_holder["committed"]:
        journal.append_event(
            repo_root, task_id,
            {"event": "waiting_user", "from": event_holder["from"]})
    return new_state


# —— 终态收尾 ——

def _finish(repo_root, task_id, terminal_status, outcome) -> dict:
    """终态收尾公共通道：终态迁移 + task_finished 事件 + 写者守卫释放。

    - 迁移门同 set_status（旧 == 目标终态 → 同终态重放放行：不重复
      施加终态，但事件与守卫释放幂等重做——hook 重入安全；跨终态
      迁移一律拒绝）；实际迁移与重放判定一并经 state.update_task_
      state 状态事务落盘（锁内对新鲜盘面判定，绝不依赖锁外 pre-load
      的陈旧读数）；
    - 事件统一为 task_finished，payload {"outcome", "from"}（from =
      收尾前状态，恒取锁内新鲜盘面的收尾前状态）；事件仅在状态事务
      提交成功后追加；
    - 事件与守卫释放在确认盘上仍为同终态后进行（防御闸）；
    - 双根分工（FR-01）：state.json / journal 留在账本根 repo_root；
      写者守卫在生效仓库根上释放（resolve_repository_root：绑定优
      先、账本根回退）；
    - runtime.writer_guard.release 幂等；守卫属其它任务时 release 拒
      绝且不误删——终态事实不因此回滚。
    """
    st = _load_task_state(repo_root, task_id)
    # 预检快速失败（结构性拒绝在锁外给出；锁内 mutate 权威复核）
    _ensure_transition_allowed(st, terminal_status, outcome)
    event_from = {"value": None}

    def _mutate(current):
        # 锁内新鲜盘面权威判定重放：同终态 → 零变更放行；否则迁移门
        # 复核后施加终态（update_task_state 的转换门二次把关）
        event_from["value"] = current.get("status")
        if current.get("status") == terminal_status:
            return current
        _ensure_transition_allowed(current, terminal_status, outcome)
        current["status"] = terminal_status
        return current

    st = state.update_task_state(repo_root, task_id, _mutate)
    if st.get("status") != terminal_status:
        raise ValueError(
            messages.TASK_FINISH_POST_COMMIT_MISMATCH
            % (outcome, task_id, st.get("status"), terminal_status))
    journal.append_event(
        repo_root, task_id,
        {"event": "task_finished", "outcome": outcome,
         "from": event_from["value"]})
    writer_guard.release(
        state.resolve_repository_root(st, repo_root), task_id)
    return st


def complete(repo_root, task_id) -> dict:
    """完成任务（→ completed + task_finished 事件 + 释放写者守卫）。"""
    return _finish(repo_root, task_id, "completed", "completed")


def fail(repo_root, task_id) -> dict:
    """失败收尾（→ failed + task_finished 事件 + 释放写者守卫）。"""
    return _finish(repo_root, task_id, "failed", "failed")


def cancel(repo_root, task_id) -> dict:
    """取消任务（→ cancelled + task_finished 事件 + 释放写者守卫）。"""
    return _finish(repo_root, task_id, "cancelled", "cancelled")
