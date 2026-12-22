#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3.2 任务生命周期层（task lifecycle）。

职责：
    v3.2 批次生命周期与任务记账的编排入口：任务启动（启动基线 = 一次
    交付观测；绝不取预约）、批次登记与预约取得 / 释放（写者守卫为跨
    进程互斥，补偿语义不留错误预约）、run 绑定（没有预约不得提交；
    run_id 全任务唯一）、run 事实登记、取消请求登记、验收记录（scope
    检查消费 Git 事实，passed 不允许越界改动）、终审记录（按事实排序
    闸 + 修复轮上限）、唤醒武装 / 唤醒恢复记账、状态推进、终态收尾。

依赖：
    仅 Python 3 标准库 + runtime.state / runtime.delivery /
    runtime.ownership（scope_report）/ runtime.journal /
    runtime.writer_guard；零第三方依赖，3.7 兼容（注解引号形式）。
    结构性拒绝一律 ValueError（TypeError 只用于 options 形状这类调用
    方编程错误）；交付观测的结构性错误以 delivery.DeliveryError 原样
    上抛；写者守卫的结构性错误以 writer_guard.WriterGuardError 原样
    上抛。
"""

import copy
import hashlib
import os
from datetime import datetime, timezone

from runtime import delivery, journal, messages, ownership, state, writer_guard

# —— 任务级 journal 事件词汇（本模块追加的事件名绝不出此表） ——

# 再导出 journal.TASK_EVENTS（单源：journal 层强制成员资格，本层只
# 声明同一词汇）。
TASK_JOURNAL_EVENTS = journal.TASK_EVENTS

# set_status 的可设置状态词汇（恰两值；终态只能经 complete / fail /
# cancel 收尾产生）
_SETTABLE_STATUSES = ("active", "waiting_user")

# mark_submit 的 submit 词汇（恰两值）；accepted 只能经 bind_run 产生；
# not_submitted 描述「当前这次预约」的提交结果——record_batch 登记、
# reserve 取得预约与 release_reservation 释放预约时（重）置，rejected /
# unknown 经 mark_submit 登记
_SUBMIT_MARKS = ("rejected", "unknown")

# —— 内部助手 ——

def _utc_now() -> str:
    """v3.2 统一时间戳口径：UTC ISO8601（毫秒精度）。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _load_task_state(repo_root, task_id) -> dict:
    """载入可操作的任务状态；缺失 → ValueError（全部变更入口的入口闸）。

    JSON 损坏由 state.load_state 抛 ValueError 自然上抛（绝不覆盖损
    坏文件）。
    """
    st = state.load_state(repo_root, task_id)
    if st is None:
        raise ValueError(messages.TASK_MISSING % task_id)
    return st


def _ensure_not_terminal(st, op) -> None:
    """终态冻结：status 已是终态时拒绝一切记录 / 改写（op 为入口名）。

    终态任务的 batches / validation / review / cancel / resume 一律
    冻结（终态不得再有新事实落账）。
    """
    status = st.get("status")
    if status in state.TERMINAL_STATUSES:
        raise ValueError(
            messages.TASK_TERMINAL_FROZEN
            % (op, st.get("task_id"), status))


def _ensure_not_waiting_user(st, task_id) -> None:
    """暂停 / 停泊（waiting_user）的任务不派发：reserve 拒绝（规格
    红线——暂停阻止新派发但不虚构已停止 Worker）。先经 wake <task>
    --resume 或授权追加修复轮（review … --extra-round）回到 active。"""
    if st.get("status") == "waiting_user":
        raise ValueError(
            messages.TASK_RESERVE_WAITING_USER
            % (task_id, task_id, task_id))


def _ensure_transition_allowed(st, new_status, op) -> None:
    """按 state.TASK_TRANSITIONS 校验一次 status 迁移；非法 → ValueError。

    与 state._transition_errors 同一矩阵、同一规则（旧 == 新幂等放
    行；终态无表项 = 任何变化拒绝），但落盘走 state.update_task_state
    状态事务（其转换门会对锁内新鲜 state 再校验一次）。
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


def _batch_arg_number(batch) -> int:
    """批号参数形状闸：正整数（bool 不算）；否则 ValueError。"""
    if isinstance(batch, bool) or not isinstance(batch, int) or batch < 1:
        raise ValueError(messages.TASK_BATCH_ARG_INVALID % (batch,))
    return batch


def _require_batch(st, task_id, number) -> dict:
    """按批号取批次记录；批次缺失（batches 缺失 / 形状异常 / 无此批
    号）→ ValueError(messages.TASK_BATCH_MISSING)。"""
    batches = st.get("batches")
    if not isinstance(batches, list):
        raise ValueError(messages.TASK_BATCH_MISSING % (task_id, number))
    for batch in batches:
        if isinstance(batch, dict) and batch.get("batch") == number:
            return batch
    raise ValueError(messages.TASK_BATCH_MISSING % (task_id, number))


def _run_of(batch):
    """容错读批次 run 事实（缺键 / 形状异常 → None）。"""
    run = batch.get("run")
    return run if isinstance(run, dict) else None


def _run_state_of(batch) -> str:
    """容错读批次 run 的 state（run 缺失 → None）。"""
    run = _run_of(batch)
    return run.get("state") if run is not None else None


# —— 派生助手（recovery / completion 复用） ——

def live_reservation_batches(st) -> list:
    """活预约批次：reservation == "reserved" 且（run 为 None 或
    run.state ∈ ("running", "unknown")）——与 state._validate_batches
    的同一谓词。返回批次 dict 列表（盘上顺序）。"""
    result = []
    if not isinstance(st, dict):
        return []
    batches = st.get("batches")
    if not isinstance(batches, list):
        return []
    for batch in batches:
        if not isinstance(batch, dict):
            continue
        run_state = _run_state_of(batch)
        if batch.get("reservation") == "reserved" and (
                batch.get("run") is None
                or run_state in ("running", "unknown")):
            result.append(batch)
    return result


def in_flight_batches(st) -> list:
    """在途批次：run 非 None 且 run.state 不在 TERMINAL_RUN_STATES
    （state == "unknown" 也算在途——没有任何状态事实）。返回批次
    dict 列表（盘上顺序）。"""
    result = []
    if not isinstance(st, dict):
        return []
    batches = st.get("batches")
    if not isinstance(batches, list):
        return []
    for batch in batches:
        if not isinstance(batch, dict):
            continue
        run = _run_of(batch)
        if run is not None and run.get("state") not in state.TERMINAL_RUN_STATES:
            result.append(batch)
    return result


def block_results(st) -> list:
    """每块一项 {id, status, gate}（单一出处；completion / CLI 共用）。

    取包含该块的最大批次号的 run.blocks 条目（批次按号升序回放，后
    到者覆盖先到者）；没有任何 run 上报过该块时 status / gate 为
    None。块 id 集合 = 静态 blocks 声明 ∪ 有上报的 id，按块 id 升序。
    非 dict 状态 / 缺键形状异常一律容错跳过。
    """
    batches = []
    raw_batches = st.get("batches") if isinstance(st, dict) else None
    if isinstance(raw_batches, list):
        batches = [item for item in raw_batches if isinstance(item, dict)]

    def _number(batch):
        value = batch.get("batch")
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        return 0

    batches.sort(key=_number)
    reported = {}
    for batch in batches:
        run = batch.get("run")
        blocks = run.get("blocks") if isinstance(run, dict) else None
        if not isinstance(blocks, dict):
            continue
        for block_id, entry in blocks.items():
            if isinstance(entry, dict):
                reported[block_id] = entry
    ids = []
    nodes = st.get("blocks") if isinstance(st, dict) else None
    if isinstance(nodes, list):
        for node in nodes:
            if isinstance(node, dict):
                node_id = node.get("id")
                if isinstance(node_id, str) and node_id:
                    ids.append(node_id)
    results = []
    for block_id in sorted(set(ids) | set(reported)):
        entry = reported.get(block_id)
        results.append({
            "id": block_id,
            "status": entry.get("status") if entry else None,
            "gate": entry.get("gate") if entry else None,
        })
    return results


def latest_batch_by_block(st) -> dict:
    """每块取包含它的最大批次号（只算 batches 里出现过的块）。

    - 批次按盘上顺序回放，同块取最大批号（盘上批号严格递增，最大
      即「最后一次包含」）；非 dict 批次 / 缺批号 / blocks 形状异常
      一律容错跳过；
    - 从未进过任何批次的块不在结果里（静态 blocks 声明不算——块
      存在不等于它交付过）。
    """
    latest = {}
    raw_batches = st.get("batches") if isinstance(st, dict) else None
    if not isinstance(raw_batches, list):
        return latest
    for batch in raw_batches:
        if not isinstance(batch, dict):
            continue
        number = batch.get("batch")
        if isinstance(number, bool) or not isinstance(number, int):
            continue
        block_ids = batch.get("blocks")
        if not isinstance(block_ids, list):
            continue
        for block_id in block_ids:
            if not isinstance(block_id, str) or block_id == "":
                continue
            current = latest.get(block_id)
            if current is None or number > current:
                latest[block_id] = number
    return latest


def stale_downstream(st) -> "list[tuple[str, str]]":
    """修复后的必要重验边清单（(上游块 id, 下游块 id) 元组列表）。

    对任务块图（静态 blocks 的 depends_on）里的每条依赖边 上游 → 下
    游：两块都进过批次且 latest_batch_by_block[下游] < latest_batch_
    by_block[上游] → 该边入列——含义：上游在下游最后一次交付之后又
    被修订 / 修复过，下游的旧结果不能再当作当前交付的证据。返回按
    (上游, 下游) 排序的去重列表；验收与 compile 输出共用。
    """
    latest = latest_batch_by_block(st)
    edges = set()
    nodes = st.get("blocks") if isinstance(st, dict) else None
    if not isinstance(nodes, list):
        return []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        node_id = node.get("id")
        if not isinstance(node_id, str) or node_id == "":
            continue
        deps = node.get("depends_on")
        if not isinstance(deps, list):
            continue
        for dep in deps:
            if not isinstance(dep, str) or dep == "":
                continue
            up_batch = latest.get(dep)
            down_batch = latest.get(node_id)
            if up_batch is None or down_batch is None:
                continue
            if down_batch < up_batch:
                edges.add((dep, node_id))
    return sorted(edges)


# —— 相关路径派生（完成守卫与验收 scope 检查共用的同一派生） ——

def ownership_scopes(task_state) -> "list[str]":
    """派生任务 ownership scope 并集：blocks 全节点 ownership 非空字符串并集。

    这是 blocks 声明层（glob 语言）的 scope 汇总原语，供验收 scope
    检查与完成守卫共用：
      - 遍历 task_state["blocks"]（缺键 / 非数组 / 条目非 dict 一律
        跳过——形状纠错归 state.validate_state，本函数是容错派生）；
      - 收集每节点 ownership 内全部非空字符串 scope；
      - 去重并按 str 排序返回。
    空 blocks → 空列表。返回值是 scope 字符串（ownership 模式语言）。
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


# —— 块合并助手 ——

def merge_blocks(existing, batch):
    """按 id 把 batch 合并进 existing（同 id 替换、新 id 追加），返回
    新 list（不改动入参）。

    batch 的每个条目必须是含非空字符串 "id" 键的 dict（结构性拒绝
    ValueError，消息带下标）；同 id 后到者替换先到者。existing 非
    list 时按空列表处理（容错派生）。
    """
    if not isinstance(batch, (list, tuple)):
        raise ValueError(
            messages.TASK_BATCH_BLOCKS_TYPE % type(batch).__name__)
    merged = list(existing) if isinstance(existing, list) else []
    index_by_id = {}
    for index, node in enumerate(merged):
        node_id = node.get("id") if isinstance(node, dict) else None
        if isinstance(node_id, str) and node_id != "":
            index_by_id[node_id] = index
    for position, node in enumerate(batch):
        if not isinstance(node, dict):
            raise ValueError(
                messages.TASK_BATCH_BLOCK_INVALID % (position, node))
        node_id = node.get("id")
        if not isinstance(node_id, str) or node_id == "":
            raise ValueError(
                messages.TASK_BATCH_BLOCK_INVALID % (position, node))
        if node_id in index_by_id:
            merged[index_by_id[node_id]] = node
        else:
            index_by_id[node_id] = len(merged)
            merged.append(node)
    return merged
# —— 启动 / 读取 ——

def start_task(repo_root, task_id, goal, blocks, options, worktree=None,
               spec_path=None, spec_blob=None) -> dict:
    """校验并持久化一个新任务，返回构造出的完整状态 dict。

    - options 恰含 policy / roles / resume 三键（dict / dict / dict
      或 None），否则 TypeError；
    - worktree：None（现状）或恰含 path / branch 的 dict（形状非法 →
      ValueError）。给出时：repository.root = 规范化后的 worktree
      path（独立工作区自己），repository.worktree = 该 dict（path 存
      绝对路径的正斜杠形式），基线观测在该路径上做；账本仍落在
      repo_root 参数所指的目录；
    - spec_path / spec_blob：None 或非空 str（形状非法 → ValueError）。
      给出时 journal 的 task_started 事件 payload 增加 spec_path /
      spec_blob 两键；
    - 任务已存在（盘上有任何 state.json，含 pre-3.2 旧账本；损坏文
      件经 load_state 抛 ValueError）→ ValueError——绝不覆盖；
    - root = writer_guard.canonical_root(repo_root)（规范仓库根）；
      baseline = delivery.observe(root)（DeliveryError 原样上抛）；
    - repository 恰五键：root / branch / start_head / dirty_at_start
      （= baseline["facts"]，只含 index / worktree / untracked 三层）
      / worktree（None 或 worktree 参数）；
    - state.new_task_state 构造 → validate_state 有错即拒绝且零落盘
      → update_task_state(allow_missing=True)（锁内复核仍不存在——
      预检与提交之间被并发创建的任务绝不以过时整态 dict 覆盖）；
    - journal task_started（payload：assure / final_review /
      worker_model；给了规格时另带 spec_path / spec_blob）；**本函数
      绝不取预约**。
    """
    if not isinstance(options, dict):
        raise TypeError(
            messages.TASK_START_OPTIONS_TYPE % type(options).__name__)
    if sorted(options.keys()) != ["policy", "resume", "roles"]:
        raise TypeError(
            messages.TASK_START_OPTIONS_KEYS_INVALID
            % ", ".join(sorted(str(key) for key in options.keys())))
    for key in ("policy", "roles"):
        if not isinstance(options[key], dict):
            raise TypeError(
                messages.TASK_START_OPTIONS_FIELD_TYPE
                % (key, type(options[key]).__name__))
    resume = options["resume"]
    if resume is not None and not isinstance(resume, dict):
        raise TypeError(
            messages.TASK_START_OPTIONS_RESUME_TYPE
            % type(resume).__name__)
    # —— 入口形状闸（worktree / spec）：持久化边界上一次收口 ——
    if worktree is not None:
        if not isinstance(worktree, dict) \
                or sorted(worktree.keys()) != ["branch", "path"]:
            raise ValueError(
                messages.TASK_START_WORKTREE_INVALID
                % type(worktree).__name__)
        wt_path = worktree.get("path")
        wt_branch = worktree.get("branch")
        if not isinstance(wt_path, str) or wt_path == "":
            raise ValueError(
                messages.TASK_START_WORKTREE_PATH_INVALID % (wt_path,))
        if wt_branch is not None \
                and (not isinstance(wt_branch, str) or wt_branch == ""):
            raise ValueError(
                messages.TASK_START_WORKTREE_BRANCH_INVALID % (wt_branch,))
    if (spec_path is not None and (not isinstance(spec_path, str)
                                   or spec_path == "")) \
            or (spec_blob is not None and (not isinstance(spec_blob, str)
                                           or spec_blob == "")):
        raise ValueError(
            messages.TASK_START_SPEC_INVALID % (spec_path, spec_blob))
    if state.load_state(repo_root, task_id) is not None:
        raise ValueError(messages.TASK_START_ALREADY_EXISTS % task_id)
    root = writer_guard.canonical_root(repo_root)
    if worktree is not None:
        wt_root = writer_guard.canonical_root(wt_path)
        observed_root = wt_root
    else:
        wt_root = None
        observed_root = root
    baseline = delivery.observe(observed_root)
    repository = {
        "root": observed_root,
        "branch": baseline["branch"],
        "start_head": baseline["head"],
        "dirty_at_start": baseline["facts"],
        "worktree": None,
    }
    if worktree is not None:
        repository["worktree"] = {
            "path": os.path.abspath(wt_path).replace(os.sep, "/"),
            "branch": wt_branch,
        }
    st = state.new_task_state(
        task_id, goal, repository=repository, policy=options["policy"],
        roles=options["roles"], blocks=blocks, resume=resume)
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
    event = {
        "event": "task_started",
        "assure": st["policy"]["assure"],
        "final_review": st["policy"]["final_review"],
        "worker_model": st["roles"]["worker_model"],
    }
    if spec_path is not None:
        event["spec_path"] = spec_path
    if spec_blob is not None:
        event["spec_blob"] = spec_blob
    journal.append_event(repo_root, task_id, event)
    return st


def load_task(repo_root, task_id) -> "dict | None":
    """读取任务状态 → dict | None（文件不存在 → None）。

    只做 state.load_state；JSON 损坏由 state.load_state 抛 ValueError
    自然上抛（不静默）。
    """
    return state.load_state(repo_root, task_id)
# —— 批次登记与预约 ——

def assert_script_unused(st, script) -> None:
    """script 不得等于本任务任何既有批次的 script（批次源码不被覆盖
    的公共前置检查）。

    对 st["batches"] 里每条 dict 批次比较 script（非 dict 批次容错
    跳过）；命中即抛 ValueError（TASK_BATCH_SCRIPT_REUSED，点名路径
    与既有批次号）。record_batch 的锁内检查与 compile 写盘之前的
    预检共用本函数（compile 先拒绝复用，再写脚本文件——旧脚本不被
    覆盖）。
    """
    for existing_batch in st.get("batches") or []:
        if isinstance(existing_batch, dict) \
                and existing_batch.get("script") == script:
            raise ValueError(
                messages.TASK_BATCH_SCRIPT_REUSED
                % (script, existing_batch.get("batch")))


def _script_digest(script) -> "str | None":
    """编译产物脚本的 SHA-256（64 位小写十六进制）；文件读不到 → None
    （钩子见到 None 不放行，照常弹确认卡）。"""
    try:
        with open(script, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return None


def record_batch(repo_root, task_id, blocks, script, kind="implement",
                 depends_on_batches=()) -> dict:
    """登记一个新批次，返回更新后的状态 dict。

    - 任务须存在且非终态；kind ∈ BATCH_KINDS；
    - blocks（静态节点 dict 列表）按 id 合并进任务 blocks（merge_blocks：
      同 id 替换、新 id 追加），合并后的候选状态过 validate_state，
      有错即拒绝且零落盘；
    - 新批次号 = 现有最大号 + 1（从 1 起，不回收）；script 必须是绝
      对路径的正斜杠形式，且不得等于本任务任何既有批次的 script
      （已提交或仍有效的批次源码不被覆盖）；
    - depends_on_batches 只做形状校验（都是小于本批号的正 int）；成
      功依赖的语义检查归 dependency.graph_errors（start / compile 共用闸）；
    - 追加批次记录（十键：九个必填键 + script_sha256 = 编译产物脚本
      的 SHA-256，文件读不到为 None；reservation none / submit
      not_submitted / run None）→ journal batch_compiled（payload：
      batch / blocks / kind）。摘要在进入 update_task_state 的锁外
      预读：每次调用恰好读一次脚本文件，锁内回调只复用内存值。
    """
    if kind not in state.BATCH_KINDS:
        raise ValueError(
            messages.TASK_BATCH_KIND_INVALID
            % (kind, ", ".join(state.BATCH_KINDS)))
    if not isinstance(script, str) or script == "" \
            or "\\" in script or not os.path.isabs(script):
        raise ValueError(messages.TASK_BATCH_SCRIPT_INVALID % (script,))
    if not isinstance(blocks, (list, tuple)):
        raise ValueError(
            messages.TASK_BATCH_BLOCKS_TYPE % type(blocks).__name__)
    if not isinstance(depends_on_batches, (list, tuple)):
        raise ValueError(
            messages.TASK_BATCH_DEPS_TYPE % type(depends_on_batches).__name__)
    st = _load_task_state(repo_root, task_id)
    _ensure_not_terminal(st, "record_batch")
    compiled_at = _utc_now()
    script_digest = _script_digest(script)
    batch_holder = {"number": None, "ids": None}

    def _mutate(current):
        # 锁内对新鲜 state 重放同一构造；全部计算纯内存、零子进程 I/O
        _ensure_not_terminal(current, "record_batch")
        batches = current.get("batches")
        if not isinstance(batches, list):
            batches = []
        numbers = [b["batch"] for b in batches
                   if isinstance(b, dict)
                   and isinstance(b.get("batch"), int)
                   and not isinstance(b.get("batch"), bool)]
        number = max(numbers) + 1 if numbers else 1
        merged = merge_blocks(current.get("blocks") or [], blocks)
        assert_script_unused(current, script)
        candidate = dict(current)
        candidate["blocks"] = merged
        ids = []
        for node in blocks:
            node_id = node.get("id")
            if node_id not in ids:
                ids.append(node_id)
        batch_ids = list(ids)
        deps = []
        for position, dep in enumerate(depends_on_batches):
            if isinstance(dep, bool) or not isinstance(dep, int) \
                    or dep < 1 or dep >= number:
                raise ValueError(
                    messages.TASK_BATCH_DEP_INVALID
                    % (position, number))
        for dep in depends_on_batches:
            deps.append(dep)
        record = {
            "batch": number,
            "kind": kind,
            "blocks": batch_ids,
            "script": script,
            "compiled_at": compiled_at,
            "depends_on_batches": deps,
            "reservation": "none",
            "submit": "not_submitted",
            "run": None,
            "script_sha256": script_digest,
        }
        candidate["batches"] = list(batches) + [record]
        errors = state.validate_state(candidate)
        if errors:
            raise ValueError(
                messages.TASK_BATCH_STATE_INVALID % "; ".join(errors))
        batch_holder["number"] = number
        batch_holder["ids"] = batch_ids
        return candidate

    new_state = state.update_task_state(repo_root, task_id, _mutate)
    journal.append_event(
        repo_root, task_id,
        {"event": "batch_compiled", "batch": batch_holder["number"],
         "blocks": batch_holder["ids"], "kind": kind})
    return new_state
# —— 预约（写者守卫为跨进程互斥；补偿语义不留错误预约） ——

class ContinuityRefused(ValueError):
    """reserve 的延续性闸拒绝：携带判定 verdict，供 CLI 原样输出。"""

    def __init__(self, message, verdict):
        ValueError.__init__(self, message)
        self.verdict = verdict


def _timer_armed_and_future(block) -> bool:
    """resume 块的计时器此刻是否武装好（armed 且 wake_at 严格在未来）。

    wake_at 解析失败（None / 坏串）一律不算武装好——闸门绝不因坏时
    间戳放行。runtime.resume 在函数体内 import（task.py 的运行时依
    赖不进模块顶部）。
    """
    from runtime import resume
    if block.get("wake_state") != "armed":
        return False
    moment = resume.parse_iso_utc(block.get("wake_at"))
    if moment is None:
        return False
    return moment > datetime.now(timezone.utc)


def _ensure_continuity(st, task_id, verdict) -> None:
    """reserve 的延续性闸（预检与锁内复核共用）。

    - 手动档（resume.mode 非 "auto"）：直接放行——手动任务没有计
      时器可要求；
    - verdict 为 None：任务自己的计时器武装好（armed 且未来）才放
      行；否则拒绝，异常携带自构的 unarmed 判定（armed 但 wake_at
      已过 → reason expired，否则 not_armed）——CLI 原样交给主会话
      照判定里的 wake.command 重新武装后再 reserve；
    - verdict 形状非法（verdict_ok 不过）→ 普通 ValueError（调用
      方编程错误，不是延续性拒绝）；
    - verdict["required"] 为真 → ContinuityRefused 携带调用方自己
      的判定对象（不是拷贝）；
    - 其余（armed 自证 / off / not_applicable / waived）放行。
    """
    from runtime import continuity
    block = st.get("resume") if isinstance(st.get("resume"), dict) else {}
    if block.get("mode") != "auto":
        return
    if verdict is None:
        if _timer_armed_and_future(block):
            return
        wake_state = block.get("wake_state")
        raise ContinuityRefused(
            messages.TASK_RESERVE_CONTINUITY_MISSING
            % (task_id, wake_state, block.get("wake_at")),
            {
                "required": True,
                "state": continuity.STATE_UNARMED,
                "reason": (continuity.REASON_EXPIRED
                           if wake_state == "armed"
                           else continuity.REASON_NOT_ARMED),
                "carrier_id": block.get("carrier_id"),
                "wake_at": block.get("wake_at"),
                "liveness": None,
                "wake": None,
            })
    if not continuity.verdict_ok(verdict):
        raise ValueError(
            messages.TASK_RESERVE_CONTINUITY_SHAPE_INVALID
            % (", ".join(continuity.VERDICT_KEYS),))
    if verdict["required"]:
        raise ContinuityRefused(
            messages.TASK_RESERVE_CONTINUITY_REQUIRED
            % (task_id, verdict["state"], verdict["reason"]), verdict)


def _ensure_reserve_invariants(record, task_id, number, st) -> None:
    """reserve 正常路径的前置不变量（预检与锁内复核共用）——本批次已
    reserved 时 reserve 先走幂等路径（补回写者守卫），不到这里：
      - 预约已释放（released / none）却带 run → TASK_RESERVE_ALREADY_
        BOUND（已预约批次带 run 只补回守卫，不做这个拒绝）；
      - 同一任务另一批次持有活预约 → TASK_BATCH_LIVE_RESERVATION。"""
    if record.get("run") is not None:
        run = _run_of(record)
        raise ValueError(
            messages.TASK_RESERVE_ALREADY_BOUND
            % (number, task_id, run.get("run_id") if run else None))
    for other in live_reservation_batches(st):
        if other.get("batch") != number:
            raise ValueError(
                messages.TASK_BATCH_LIVE_RESERVATION
                % (number, task_id, other.get("batch")))


def _ensure_release_precondition(record, task_id, number, op) -> None:
    """release_reservation / mark_submit 的前置：批次须 reserved 且无
    run（已绑定的预约不能这样释放）。"""
    run = _run_of(record)
    if record.get("reservation") != "reserved" or run is not None:
        raise ValueError(
            messages.TASK_RELEASE_PRECONDITION
            % (op, number, task_id, record.get("reservation"),
               "bound" if run is not None else "None"))


def _release_guard_if_unreserved(new_state, guard_root, task_id) -> None:
    """（after_commit 钩子，锁内运行）本任务再无 reserved 批次时释放写
    者守卫：释放与否只依锁内已提交状态判定——任一批次仍 reserved 则
    不动；否则以锁外解析好的规范根 release_at 释放。writer_guard.
    release_at 幂等；守卫属其它任务时拒绝且不误删。

    本函数只在 state.update_task_state 的 after_commit 钩子里运行
    （锁内）：锁内除写者守卫记录（writer_guard.release_at，规范根由
    调用方在取锁前解析好）外零 I/O——绝不 git / 子进程 /
    canonical_root，也绝不读任务状态文件（判定只看钩子收到的已提交
    状态）。
    """
    batches = new_state.get("batches")
    reserved = [
        batch for batch in (batches or [])
        if isinstance(batch, dict)
        and batch.get("reservation") == "reserved"]
    if reserved:
        return
    writer_guard.release_at(guard_root, task_id)


def _holder_finished(ledger_root, root, holder) -> bool:
    """守卫持有者是否已结束且不可能还有 Worker 在执行（规格 3.7 的
    清理条件，一票否决）：任务终态、没有在途批次、没有提交结果未知
    的批次，且两个账本根下没有任何否决。

    持有者的账本未必在守卫记录挂靠的仓库根下：账本在持有者启动时的
    账本根（调用方传入的 repo_root），工作区是 Git 仓库的子目录时两
    者不同。依次在两个账本根下读持有者（先是调用方的账本根
    ledger_root，再是仓库根 root）：任一账本根下读出持有者但不满足
    结束条件（结构不是 dict / 非终态 / 有在途批次 / 有提交结果未知
    的批次）→ 立即返回 False；读取抛异常（JSON 损坏等）→ 立即返回
    False——只要有一处说明持有者可能还在，就不清理；读出 None（这
    个账本根下没有它的账本）→ 看下一个。两个账本根都看完：至少一处
    读到已结束且没有否决 → True；两处都没有账本 → False：不猜，照
    常冲突拒绝。一票否决挡住的场景：调用方账本根下有同名未结束任务
    并持有守卫而仓库根账本里另有同名已结束任务；一个账本根下持有者
    账本 JSON 损坏而另一个账本根下有同名已结束任务。两个账本根是同
    一路径时会重复读同一份账本，无害，不必特判。"""
    if not isinstance(holder, str) or holder == "":
        return False
    finished = False
    for candidate in (ledger_root, root):
        try:
            st = state.load_state(candidate, holder)
        except Exception:
            return False
        if st is None:
            continue
        if not isinstance(st, dict) \
                or st.get("status") not in state.TERMINAL_STATUSES:
            return False
        if in_flight_batches(st):
            return False
        if any(isinstance(batch, dict) and batch.get("submit") == "unknown"
               for batch in st.get("batches") or []):
            return False
        finished = True
    return finished


def _acquire_writer_guard(root, task_id, ledger_root) -> dict:
    """为 task_id 取得已规范仓库根 root 的写者守卫（reserve 正常路径
    与幂等路径共用）：acquire_at 冲突且持有者已结束（_holder_finished
    的两账本根清理条件）→ 清掉残留记录（release_at）后再 acquire_at
    一次；仍冲突原样返回，调用方报 TASK_RESERVE_GUARD_CONFLICT。root
    必须已是 canonical_root() 的产物——本函数绝不 canonical_root、绝
    不在状态锁内被调用（调用方锁外预取时用）。"""
    outcome = writer_guard.acquire_at(root, task_id)
    if outcome.get("ok"):
        return outcome
    holder = (outcome.get("conflict") or {}).get("task_id")
    if _holder_finished(ledger_root, root, holder):
        writer_guard.release_at(root, holder)
        outcome = writer_guard.acquire_at(root, task_id)
    return outcome


def _ensure_guard_held(guard_root, task_id, number):
    """锁内：守卫仍归本任务才算数——被并发的释放清掉就在这里补取（补
    取冲突按第 5 步同一口径拒绝）。

    root 必须已是 canonical_root() 的产物（锁内绝不 canonical_root
    、绝不跑子进程；只允许触碰写者守卫记录：writer_guard.held_by /
    acquire_at）。held_by 只读不写：守卫还在本任务名下时本函数零写
    入，不触碰 created_at。
    """
    if writer_guard.held_by(guard_root, task_id):
        return
    outcome = writer_guard.acquire_at(guard_root, task_id)
    if not outcome.get("ok"):
        conflict = outcome.get("conflict") or {}
        raise ValueError(messages.TASK_RESERVE_GUARD_CONFLICT
                         % (conflict.get("task_id"), task_id, number))


# reserve 失败补偿等待任务状态锁的上界（秒）：补偿是尽力而为的清理，
# 不在已经等满一个默认锁等待之后，再等一个
_COMPENSATION_LOCK_WAIT_SECONDS = 2.0


def _compensate_guard(repo_root, task_id, guard_root):
    """补偿：锁内读已提交状态，本任务没有 reserved 批次才释放守卫（是
    否由本次调用新建无关）。补偿自身的异常不遮蔽原异常。

    一次零变更状态事务（独占锁下锁内新鲜重读盘面；异常时原调用者
    的状态锁已释放，绝不嵌套取锁）+ after_commit 钩子里依已提交状态
    判定释放；补偿对任务状态锁的等待有上界——至多
    _COMPENSATION_LOCK_WAIT_SECONDS（2 秒，经
    update_task_state(lock_timeout_seconds=...) 传入）：补偿是尽力
    而为的清理，不在已经等满一个默认锁等待之后再等一个。连补偿自己
    的状态锁都取不到（LockBusyError 等）→ 放弃补偿：宁留残留（下一
    次 reserve 可经持有者已结束清理规则回收），绝不盲放。
    """
    def _mutate(current):
        return current
    try:
        state.update_task_state(
            repo_root, task_id, _mutate,
            after_commit=lambda fresh: _release_guard_if_unreserved(
                fresh, guard_root, task_id),
            lock_timeout_seconds=_COMPENSATION_LOCK_WAIT_SECONDS)
    except Exception:
        pass


def reserve(repo_root, task_id, batch, continuity=None) -> dict:
    """为批次取得预约（写者守卫 acquire + 批次 reservation=reserved、
    submit 重置回 not_submitted），返回更新后的状态 dict。按固定顺序：

      1. 读状态；终态拒绝；waiting_user（暂停 / 停泊）拒绝——暂停的
         任务不派发（先 wake <task> --resume 或授权追加修复轮回到
         active）；延续性闸拒绝（自动续跑任务计时器未武装好且无豁免
         判定 → ContinuityRefused，判定随异常携带供 CLI 原样输出——
         先照判定里的 wake.command 重新武装计时器，再 reserve）；批次
         须存在；
      2. 本批次已 reserved → 幂等路径（先于「已绑定 run」拒绝）：状
         态零变更，写者守卫由本任务取得——缺记录补回（acquire 同任务
         幂等），冲突且持有者已结束 → 清理后重取一次，仍冲突 → 冲突
         拒绝（点名持有者）。带 run 的已预约批次也走这里：run 在途、
         守卫记录丢失的形态（完成守卫的 missing-writer-reservation
         指引「重跑 reserve 补回」）正是这条路径的用武之地；预约已释
         放（released / none）却带 run 的批次到不了这里，照旧被第 3
         步拒绝；
      3. 该批次预约已释放（released / none）却带 run → 拒绝；同一任
         务另一批次持有活预约 → 拒绝；
      4. run 预算：冻结策略 policy.max_workflow_runs 非 None 且任务
         里 run 非 None 的批次数已达上限 → 不取预约，先把任务停泊进
         waiting_user（一次状态事务），再拒绝；
      5. 锁外预取守卫（guard_root 在此之前已规范解析；此步不取状态
         锁）：_acquire_writer_guard——acquire 冲突时，持有者已终态
         、且没有在途批次、没有提交结果未知的批次 → 清掉残留记录后
         再 acquire 一次；仍冲突 → 拒绝（点名持有者 task_id）——第
         2 步与第 5 步共用 _acquire_writer_guard；
      6. 锁内复核第 3 步的不变量与延续性闸（新鲜盘面上计时器仍武装
         好才写预约），再锁内确认守卫仍归本任务（_ensure_guard_held
         ：被并发的释放清掉就在这里补取，补取冲突按第 5 步同一口径
         拒绝），通过后置 reservation = "reserved"
         并把 submit 重置回 not_submitted（submit 恒描述「当前这次预
         约」的提交结果；该路径上的批次一定没有 run，不触碰「有 run
         必须 accepted」的状态校验）；
      7. 补偿：第 6 步因复核失败或任何异常抛出 → _compensate_guard
         在它自己的一次状态事务里锁内读已提交状态——本任务没有
         reserved 批次才释放守卫（是否由本次调用新建无关），补偿自
         身的异常不遮蔽原异常——不留错误预约（补偿对状态锁的等待至
         多 2 秒，见 _COMPENSATION_LOCK_WAIT_SECONDS；reserve 自身的
         事务保持默认等待）；
      8. journal batch_reserved（payload：batch）。
    """
    st = _load_task_state(repo_root, task_id)
    _ensure_not_terminal(st, "reserve")
    _ensure_not_waiting_user(st, task_id)
    _ensure_continuity(st, task_id, continuity)
    number = _batch_arg_number(batch)
    record = _require_batch(st, task_id, number)
    root = state.resolve_repository_root(st, repo_root)
    # 守卫规范根在锁外解析（canonical_root 会跑 git）——锁内只允许
    # 触碰守卫记录（writer_guard.held_by / acquire_at / release_at）
    guard_root = writer_guard.canonical_root(root)
    if record.get("reservation") == "reserved":
        # 幂等路径（先于「已绑定 run」拒绝）：批次已 reserved → 状态
        # 零变更；写者守卫由本任务取得——缺记录补回（acquire 同任务
        # 幂等），冲突且持有者已结束 → 清理后重取一次，仍冲突 → 冲突
        # 拒绝（点名持有者）。带 run 的已预约批次也走这里：run 在途、
        # 守卫记录丢失时这正是唯一补救（完成守卫的指引「重跑 reserve
        # 补回」），不改任何状态。延续性闸已在第 1 步把关（幂等路径
        # 也在闸后——计时不好的自动续跑任务连守卫补回也不做）
        outcome = _acquire_writer_guard(guard_root, task_id, repo_root)
        if not outcome.get("ok"):
            conflict = outcome.get("conflict") or {}
            raise ValueError(
                messages.TASK_RESERVE_GUARD_CONFLICT
                % (conflict.get("task_id"), task_id, number))
        return st
    _ensure_reserve_invariants(record, task_id, number, st)
    # run 预算（幂等路径之后追加）：冻结策略 max_workflow_runs 非
    # None 且任务里 run 非 None 的批次数已达上限 → 不取预约、不取写
    # 者守卫，先把任务停泊进 waiting_user（一次状态事务），再拒绝
    policy = st.get("policy") if isinstance(st.get("policy"), dict) else {}
    limit = policy.get("max_workflow_runs")
    if limit is not None:
        used = sum(1 for item in st.get("batches") or []
                   if isinstance(item, dict)
                   and _run_of(item) is not None)
        if used >= limit:
            _park_waiting_user(repo_root, task_id, st)
            raise ValueError(
                messages.TASK_RESERVE_RUN_BUDGET_EXHAUSTED
                % (task_id, used, limit, number))
    outcome = _acquire_writer_guard(guard_root, task_id, repo_root)
    if not outcome.get("ok"):
        conflict = outcome.get("conflict") or {}
        raise ValueError(
            messages.TASK_RESERVE_GUARD_CONFLICT
            % (conflict.get("task_id"), task_id, number))
    try:
        def _mutate(current):
            # 锁内复核第 3 步的不变量（终态冻结、暂停不派发一并复核）
            _ensure_not_terminal(current, "reserve")
            _ensure_not_waiting_user(current, task_id)
            _ensure_continuity(current, task_id, continuity)
            fresh = _require_batch(current, task_id, number)
            _ensure_reserve_invariants(fresh, task_id, number, current)
            if fresh.get("reservation") == "reserved":
                # 预检与锁之间已被本任务置为 reserved → 零变更放行
                return current
            # 守卫确认（锁内）：预取后守卫可能已被并发释放清掉——被清
            # 掉就在这里补取；补取冲突按第 5 步同一口径拒绝
            _ensure_guard_held(guard_root, task_id, number)
            fresh["reservation"] = "reserved"
            fresh["submit"] = "not_submitted"
            return current

        new_state = state.update_task_state(repo_root, task_id, _mutate)
    except Exception:
        # 补偿接住状态事务的任何异常（LockBusyError / OSError 等），
        # 不只 ValueError：锁内读已提交状态、没有 reserved 批次才释放
        # 守卫（是否由本次调用新建无关）；补偿自身的异常不遮蔽原异常
        _compensate_guard(repo_root, task_id, guard_root)
        raise
    # journal 事件仅在事务提交成功（且未走补偿路径）后追加
    journal.append_event(
        repo_root, task_id, {"event": "batch_reserved", "batch": number})
    return new_state


def release_reservation(repo_root, task_id, batch) -> dict:
    """释放「明确未提交 / 被拒绝」批次的预约，返回更新后的状态 dict。

    - 批次须 reserved 且无 run（已绑定的预约不能这样释放）→ 置
      released 并把 submit 重置回 not_submitted（submit 恒描述「当前
      这次预约」的提交结果——释放即回到「未提交」初值，不把上一次
      mark_submit 的 unknown / rejected 残留给下一次预约）；守卫释放
      在同一事务的 after_commit 钩子里锁内判定：本任务再无 reserved
      批次才释放（守卫规范根在取锁前解析）；journal batch_reserved
      （payload：batch、released: true）；
    - 任务保持可重试（同一批次可再次 reserve）。
    """
    st = _load_task_state(repo_root, task_id)
    _ensure_not_terminal(st, "release_reservation")
    number = _batch_arg_number(batch)
    record = _require_batch(st, task_id, number)
    _ensure_release_precondition(record, task_id, number,
                                 "release_reservation")
    # 守卫规范根在锁外解析（canonical_root 会跑 git）——锁内只允许
    # 触碰守卫记录（writer_guard.release_at）
    guard_root = writer_guard.canonical_root(
        state.resolve_repository_root(st, repo_root))

    def _mutate(current):
        _ensure_not_terminal(current, "release_reservation")
        fresh = _require_batch(current, task_id, number)
        _ensure_release_precondition(fresh, task_id, number,
                                     "release_reservation")
        fresh["reservation"] = "released"
        fresh["submit"] = "not_submitted"
        return current

    new_state = state.update_task_state(
        repo_root, task_id, _mutate,
        after_commit=lambda fresh: _release_guard_if_unreserved(
            fresh, guard_root, task_id))
    journal.append_event(
        repo_root, task_id,
        {"event": "batch_reserved", "batch": number, "released": True})
    return new_state


def mark_submit(repo_root, task_id, batch, submit) -> dict:
    """登记批次的提交结果（rejected / unknown），返回更新后的状态。

    - unknown：保留预约，只把批次 submit 置为 unknown（提交结果未知
      ，待核实，不重派、不释放）；
    - rejected：置 rejected 并按 release_reservation 的释放逻辑释放
      预约；守卫释放与 release_reservation 同一机制：同一事务的
      after_commit 钩子里锁内判定（本任务再无 reserved 批次才释放，
      守卫规范根在取锁前解析）；
    - 锁内复核释放前置（与锁外预检同一谓词）：锁外预检与锁之间批次
      已被并发释放 → 拒绝，绝不写出 released + unknown 的孤岛状态
      （state._validate_batches 的逐批不变量兜底同一断言）；
    - journal batch_reserved（payload：batch、submit）。
    """
    if submit not in _SUBMIT_MARKS:
        raise ValueError(messages.TASK_MARK_SUBMIT_INVALID % (submit,))
    st = _load_task_state(repo_root, task_id)
    _ensure_not_terminal(st, "mark_submit")
    number = _batch_arg_number(batch)
    record = _require_batch(st, task_id, number)
    _ensure_release_precondition(record, task_id, number, "mark_submit")
    guard_root = None
    if submit == "rejected":
        # 守卫规范根在锁外解析（canonical_root 会跑 git）
        guard_root = writer_guard.canonical_root(
            state.resolve_repository_root(st, repo_root))

    def _mutate(current):
        _ensure_not_terminal(current, "mark_submit")
        fresh = _require_batch(current, task_id, number)
        # H1 收口：锁内复核释放前置——锁外预检与锁之间批次已被并发
        # 释放 → 在锁内拒绝，绝不写出 released + unknown 的孤岛状态
        _ensure_release_precondition(fresh, task_id, number, "mark_submit")
        fresh["submit"] = submit
        if submit == "rejected":
            fresh["reservation"] = "released"
        return current

    after_commit = None
    if guard_root is not None:
        after_commit = lambda fresh: _release_guard_if_unreserved(
            fresh, guard_root, task_id)
    new_state = state.update_task_state(
        repo_root, task_id, _mutate, after_commit=after_commit)
    journal.append_event(
        repo_root, task_id,
        {"event": "batch_reserved", "batch": number, "submit": submit})
    return new_state
# —— run 绑定与事实登记 ——

def _ensure_bind_preconditions(st, task_id, number, record, run_id) -> None:
    """bind_run 的前置不变量（预检与锁内复核共用）。

    顺序按规格：预约闸 → run_id 冲突闸 → 在途替换闸。
    """
    if record.get("reservation") != "reserved":
        raise ValueError(
            messages.TASK_BATCH_NOT_RESERVED
            % (number, task_id, record.get("reservation")))
    run_id_owner = None
    for other in st.get("batches") or []:
        if isinstance(other, dict) and other is not record:
            other_run = _run_of(other)
            if other_run is not None and other_run.get("run_id") == run_id:
                run_id_owner = other
    if run_id_owner is not None:
        raise ValueError(
            messages.TASK_RUN_ID_ALREADY_BOUND
            % (run_id, run_id_owner.get("batch"), task_id))
    existing = _run_of(record)
    if existing is not None and existing.get("run_id") != run_id:
        if existing.get("state") not in state.TERMINAL_RUN_STATES:
            raise ValueError(
                messages.TASK_RUN_IN_FLIGHT
                % (number, task_id, existing.get("run_id"),
                   existing.get("state")))


def bind_run(repo_root, task_id, batch, run_id) -> dict:
    """把宿主 run 绑定到已预约的批次，返回更新后的状态 dict。

    （取代 v3.1 的 record_launch：只做绑定，不取预约。）

    - 形状闸：run_id 非空 str；批次须存在；
    - 批次 reservation 必须是 reserved（没有预约不得提交——先
      reserve）；
    - 同批次同 run_id → 幂等返回；别的批次已绑定该 run_id → 拒绝；
    - 同批次已有另一个 run：只有当它已记录为终态（TERMINAL_RUN_
      STATES）才允许替换（AmendWorkflow 修订的情形）；否则拒绝；
    - 锁内写入 submit = "accepted" 与恰七键 run 事实；journal
      run_bound（payload：batch / run_id）。
    """
    if not isinstance(run_id, str) or run_id == "":
        raise ValueError(messages.TASK_BIND_RUN_ID_INVALID % (run_id,))
    st = _load_task_state(repo_root, task_id)
    _ensure_not_terminal(st, "bind_run")
    number = _batch_arg_number(batch)
    record = _require_batch(st, task_id, number)
    _ensure_bind_preconditions(st, task_id, number, record, run_id)
    bound_at = _utc_now()
    bound_holder = {"changed": False}

    def _mutate(current):
        # 锁内复核全部前置；同 run_id 幂等放行（零变更提交、不落新事件）
        _ensure_not_terminal(current, "bind_run")
        fresh = _require_batch(current, task_id, number)
        _ensure_bind_preconditions(current, task_id, number, fresh, run_id)
        existing = _run_of(fresh)
        if existing is not None and existing.get("run_id") == run_id:
            return current
        bound_holder["changed"] = True
        fresh["submit"] = "accepted"
        fresh["run"] = {
            "run_id": run_id,
            "bound_at": bound_at,
            "state": "running",
            "stop_reason": None,
            "source": "agent_attested",
            "observed_at": bound_at,
            "blocks": {},
        }
        return current

    new_state = state.update_task_state(repo_root, task_id, _mutate)
    if bound_holder["changed"]:
        journal.append_event(
            repo_root, task_id,
            {"event": "run_bound", "batch": number, "run_id": run_id})
    return new_state
# —— run 事实登记 ——

def _validate_result_blocks(blocks, block_ids, number) -> None:
    """record_result 的 blocks 形状闸（锁外预检）：
      - blocks 非 dict → ValueError；
      - 键必须属于本批次 blocks；值恰含 status / gate 且词汇合法。"""
    if not isinstance(blocks, dict):
        raise ValueError(
            messages.TASK_RESULT_BLOCKS_TYPE % type(blocks).__name__)
    for key, value in blocks.items():
        if key not in block_ids:
            raise ValueError(
                messages.TASK_RESULT_BLOCK_UNKNOWN
                % (key, number, ", ".join(str(i) for i in block_ids)))
        if not isinstance(value, dict) \
                or sorted(value.keys()) != ["gate", "status"] \
                or value["status"] not in state.BLOCK_RESULT_STATUSES \
                or value["gate"] not in state.GATE_STATES:
            raise ValueError(
                messages.TASK_RESULT_BLOCK_INVALID
                % (key, ", ".join(state.BLOCK_RESULT_STATUSES),
                   ", ".join(state.GATE_STATES), value))


def record_result(repo_root, task_id, batch, run_id, run_state,
                  stop_reason=None, source="agent_attested", blocks=None):
    """登记批次 run 的事实（终态或中间事实），返回更新后的状态 dict。

    - 批次须有 run 且 run_id 一致（TASK_RESULT_RUN_MISMATCH）；
    - run_state ∈ RUN_STATES；stopped 必须带 STOP_REASONS 之一、其余
      状态 stop_reason 必须为 None；source ∈ EVIDENCE_SOURCES；
      run_state == "unknown" 时 source 必须是 "unknown"，其它状态不
      允许 "unknown"；
    - blocks（可省略）：dict，键属于本批次 blocks，值恰含 status /
      gate；给出即整体替换 run.blocks（不与旧值合并）；
    - 锁内更新 run 字段与 observed_at；journal run_recorded（payload：
      batch / run_id / state / stop_reason / source）；本函数不释放
      预约。
    """
    number = _batch_arg_number(batch)
    if run_state not in state.RUN_STATES:
        raise ValueError(
            messages.TASK_RESULT_STATE_INVALID
            % (run_state, ", ".join(state.RUN_STATES)))
    if source not in state.EVIDENCE_SOURCES:
        raise ValueError(
            messages.TASK_RESULT_SOURCE_INVALID
            % (source, ", ".join(state.EVIDENCE_SOURCES)))
    if run_state == "stopped":
        if stop_reason is None or not isinstance(stop_reason, str) \
                or stop_reason not in state.STOP_REASONS:
            raise ValueError(
                messages.TASK_RESULT_STOP_REASON_REQUIRED
                % (", ".join(state.STOP_REASONS), stop_reason))
    elif stop_reason is not None:
        raise ValueError(
            messages.TASK_RESULT_STOP_REASON_NULL_REQUIRED
            % (run_state, stop_reason))
    if run_state == "unknown" and source != "unknown":
        raise ValueError(
            messages.TASK_RESULT_SOURCE_UNKNOWN_REQUIRED % (source,))
    if run_state != "unknown" and source == "unknown":
        raise ValueError(
            messages.TASK_RESULT_SOURCE_UNKNOWN_FORBIDDEN % (run_state,))
    st = _load_task_state(repo_root, task_id)
    _ensure_not_terminal(st, "record_result")
    record = _require_batch(st, task_id, number)
    run = _run_of(record)
    if run is None or run.get("run_id") != run_id:
        raise ValueError(
            messages.TASK_RESULT_RUN_MISMATCH
            % (number, task_id, run_id,
               run.get("run_id") if run else None))
    if blocks is not None:
        _validate_result_blocks(blocks, record.get("blocks") or [],
                                number)
    observed_at = _utc_now()

    def _mutate(current):
        # 锁内复核全部前置（run_id 一致性 + blocks 键归属），随后原位
        # 更新 run 字段与 observed_at；blocks 给出即整体替换
        _ensure_not_terminal(current, "record_result")
        fresh = _require_batch(current, task_id, number)
        fresh_run = _run_of(fresh)
        if fresh_run is None or fresh_run.get("run_id") != run_id:
            raise ValueError(
                messages.TASK_RESULT_RUN_MISMATCH
                % (number, task_id, run_id,
                   fresh_run.get("run_id") if fresh_run else None))
        if blocks is not None:
            _validate_result_blocks(blocks, fresh.get("blocks") or [],
                                    number)
        fresh_run["state"] = run_state
        fresh_run["stop_reason"] = stop_reason
        fresh_run["source"] = source
        fresh_run["observed_at"] = observed_at
        if blocks is not None:
            fresh_run["blocks"] = dict(blocks)
        return current

    state.update_task_state(repo_root, task_id, _mutate)
    journal.append_event(
        repo_root, task_id,
        {"event": "run_recorded", "batch": number, "run_id": run_id,
         "state": run_state, "stop_reason": stop_reason,
         "source": source})
    return state.load_state(repo_root, task_id)
# —— 取消请求登记 ——

def request_cancel(repo_root, task_id) -> dict:
    """登记取消请求（不改任务状态——「取消待确认」是派生阶段），
    返回 {"state": 新状态, "in_flight": in_flight_batches(新状态)}。

    - 任务须存在且非终态；cancel 块已有则幂等返回（不覆盖既有
      requested_at，不重复落事件）；
    - 锁内置 {"requested_at": 现在, "confirmed_at": None}；成功后落
      cancel_requested 事件。
    """
    st = _load_task_state(repo_root, task_id)
    _ensure_not_terminal(st, "request_cancel")
    event_holder = {"created": False}

    def _mutate(current):
        _ensure_not_terminal(current, "request_cancel")
        if isinstance(current.get("cancel"), dict):
            return current  # 幂等：不覆盖既有 requested_at
        current["cancel"] = {"requested_at": _utc_now(),
                             "confirmed_at": None}
        event_holder["created"] = True
        return current

    new_state = state.update_task_state(repo_root, task_id, _mutate)
    if event_holder["created"]:
        journal.append_event(
            repo_root, task_id, {"event": "cancel_requested"})
    return {"state": new_state,
            "in_flight": in_flight_batches(new_state)}


# —— 验收记录 ——

def _ensure_has_run_batch(st, task_id, op) -> None:
    """零 run 拦截（record_validation；op = 入口名）：任务还没有任何
    绑定 run 的批次 → ValueError——实施必须先交给工作流（record_batch、
    reserve、bind_run）。"""
    for batch in st.get("batches") or []:
        if isinstance(batch, dict) and batch.get("run") is not None:
            return
    raise ValueError(messages.TASK_NO_WORKFLOW_RUN % (op, task_id))


def _validation_check_error(checks):
    """record_validation 的 checks 形状闸：每项恰含 command（非空
    str）/ exit_code（int 或 None，bool 不算）/ note（str 或 None）；
    返回英文错误串或 None。"""
    if checks is None:
        checks = []
    if not isinstance(checks, (list, tuple)):
        return (messages.TASK_VALIDATION_CHECKS_TYPE
                % type(checks).__name__)
    for index, item in enumerate(checks):
        if not isinstance(item, dict) \
                or sorted(item.keys()) != ["command", "exit_code", "note"] \
                or not isinstance(item.get("command"), str) \
                or item.get("command") == "" \
                or isinstance(item.get("exit_code"), bool) \
                or (item.get("exit_code") is not None
                    and not isinstance(item.get("exit_code"), int)) \
                or (item.get("note") is not None
                    and not isinstance(item.get("note"), str)):
            return (messages.TASK_VALIDATION_CHECK_INVALID
                    % (index, item))
    return None


def _validation_missing_results(st) -> "list[tuple[int, str]]":
    """已完成但没登记任何块结果的 run 清单（(批号, run_id) 列表）。

    只要求 state == "completed" 的 run 报告块结果（failed / stopped
    的 run 不要求——它的块要么在后续批次里重新交付，要么仍然缺结
    果，由「块全部成功」一条把门）。
    """
    missing = []
    for batch in st.get("batches") or []:
        if not isinstance(batch, dict):
            continue
        run = _run_of(batch)
        if run is None:
            continue
        blocks = run.get("blocks")
        if run.get("state") == "completed" and not isinstance(blocks, dict):
            blocks = None
        if run.get("state") == "completed" and not blocks:
            missing.append((batch.get("batch"),
                            run.get("run_id")))
    return missing


def _validation_failing_blocks(results) -> list:
    """block_results 结果里未通过验收口径的块清单（<id>: status=<…>
    gate=<…> 文本行）。"""
    lines = []
    for item in results:
        if item.get("status") == "complete" \
                and item.get("gate") in ("passed", "not_applicable"):
            continue
        lines.append("- %s: status=%s gate=%s"
                     % (item.get("id"), item.get("status"),
                        item.get("gate")))
    return lines


def _validation_gate_block_ids(st) -> "list[str]":
    """被覆盖批次里声明了 gate 的块 id 清单（static_only 证据把门用）。

    被覆盖批次 = validation 记录将覆盖的批次（本任务全部带 run 的批
    次）；声明了 gate = 静态 blocks 节点带非空 gate 命令数组。
    """
    covered = set()
    for batch in st.get("batches") or []:
        if isinstance(batch, dict) and _run_of(batch) is not None:
            for block_id in (batch.get("blocks") or []):
                if isinstance(block_id, str):
                    covered.add(block_id)
    declared = []
    for node in st.get("blocks") or []:
        if not isinstance(node, dict):
            continue
        node_id = node.get("id")
        if node_id in covered and node.get("gate"):
            declared.append(node_id)
    return sorted(declared)


def record_validation(repo_root, task_id, status, checks=None,
                      evidence="run", summary=None) -> dict:
    """记录任务级验收（passed / failed），返回更新后的状态 dict。

    - status ∈ VALIDATION_STATUSES；evidence ∈ VALIDATION_EVIDENCE；
      checks 每项恰含 command / exit_code / note；终态任务冻结；
    - 没有任何带 run 的批次 → TASK_NO_WORKFLOW_RUN；存在在途批次 →
      TASK_VALIDATION_RUN_IN_FLIGHT（点名批次与 run_id）；
    - 锁外观测：observed = delivery.observe(root,
      base_head=repository.start_head)；report =
      ownership.scope_report(observed["facts"], ownership_scopes(st),
      repository.dirty_at_start)；passed 且 out_of_scope 非空 →
      TASK_VALIDATION_OUT_OF_SCOPE（逐条列出路径）；failed 不受范围
      检查阻挡；
    - status == "passed" 的更严条件（在既有闸之后、写入之前追加；
      failed 不受限）：
        1. 结果齐全：每个 state == "completed" 的 run 都登记过块结
           果（run.blocks 非空）→ 否则 TASK_VALIDATION_RESULT_MISSING
           （点名批次号与 run_id）；failed / stopped 的 run 不要求；
        2. 块全部成功：block_results 每块 status == "complete" 且
           gate ∈ (passed, not_applicable) → 否则
           TASK_VALIDATION_BLOCKS_NOT_PASSED（逐块点名）；
        3. 证据口径：not_run 不能配 passed →
           TASK_VALIDATION_EVIDENCE_NOT_RUN；static_only 只在
           policy.allow_real_execution 为假或被覆盖批次里所有块都没
           有 gate 时允许 → 否则 TASK_VALIDATION_STATIC_NOT_ALLOWED；
        4. 下游重验：stale_downstream 非空（上游在下游最后一次交付
           之后又被修订 / 修复过）→ TASK_VALIDATION_STALE_DOWNSTREAM
           （逐边点名；把下游块放进新批次重跑，或由用户决定放弃 /
           结束任务；failed 不受限）。
    - 锁内写入恰七键 validation 块与顶层 delivery（最近一次记录的
      交付身份）；journal validation_recorded（payload：status /
      batches / evidence）。
    """
    if status not in state.VALIDATION_STATUSES:
        raise ValueError(
            messages.TASK_RECORD_VALIDATION_STATUS_INVALID
            % (status, ", ".join(state.VALIDATION_STATUSES)))
    if evidence not in state.VALIDATION_EVIDENCE:
        raise ValueError(
            messages.TASK_VALIDATION_EVIDENCE_INVALID
            % (evidence, ", ".join(state.VALIDATION_EVIDENCE))
            )
    error = _validation_check_error(checks)
    if error is not None:
        raise ValueError(error)
    st = _load_task_state(repo_root, task_id)
    _ensure_not_terminal(st, "record_validation")
    _ensure_has_run_batch(st, task_id, "record_validation")
    in_flight = in_flight_batches(st)
    if in_flight:
        batch = in_flight[0]
        run = _run_of(batch)
        raise ValueError(
            messages.TASK_VALIDATION_RUN_IN_FLIGHT
            % ("record_validation", task_id, batch.get("batch"),
               run.get("run_id"), run.get("state")))
    repository = st.get("repository") or {}
    start_head = repository.get("start_head")
    dirty = repository.get("dirty_at_start")
    if not isinstance(dirty, list):
        dirty = []
    root = state.resolve_repository_root(st, repo_root)
    observed = delivery.observe(root, base_head=start_head)
    report = ownership.scope_report(
        observed["facts"], ownership_scopes(st), dirty)
    if status == "passed" and report["out_of_scope"]:
        paths = ", ".join(report["out_of_scope"])
        raise ValueError(
            messages.TASK_VALIDATION_OUT_OF_SCOPE
            % (len(report["out_of_scope"]), paths))
    if status == "passed":
        # 结果齐全：completed 的 run 必须登记过块结果（failed /
        # stopped 的 run 不要求）
        missing = _validation_missing_results(st)
        if missing:
            number, run_id = missing[0]
            raise ValueError(
                messages.TASK_VALIDATION_RESULT_MISSING
                % (number, run_id, number, run_id))
        # 块全部成功：每块 status == complete 且 gate ∈ (passed,
        # not_applicable)
        failing = _validation_failing_blocks(block_results(st))
        if failing:
            raise ValueError(
                messages.TASK_VALIDATION_BLOCKS_NOT_PASSED
                % "\n".join(failing))
        # 证据口径：not_run 不能配 passed；static_only 只在真实执行
        # 被禁或被覆盖批次里所有块都没有 gate 时允许
        if evidence == "not_run":
            raise ValueError(messages.TASK_VALIDATION_EVIDENCE_NOT_RUN)
        if evidence == "static_only":
            policy = st.get("policy") \
                if isinstance(st.get("policy"), dict) else {}
            gate_blocks = _validation_gate_block_ids(st)
            if policy.get("allow_real_execution") is not False \
                    and gate_blocks:
                raise ValueError(
                    messages.TASK_VALIDATION_STATIC_NOT_ALLOWED
                    % ", ".join(gate_blocks))
        # 下游重验（在既有闸之后追加）：上游在下游最后一次交付之后又
        # 被修订 / 修复过 → 下游的旧结果不能再当作当前交付的证据 →
        # passed 拒绝（逐边点名；failed 不受限）
        stale = stale_downstream(st)
        if stale:
            raise ValueError(
                messages.TASK_VALIDATION_STALE_DOWNSTREAM
                % (len(stale),
                   ", ".join("%s -> %s" % edge for edge in stale)))
    validation = {
        "status": status,
        "delivery": observed,
        "checks": [dict(item) for item in (checks or [])],
        "evidence": evidence,
        "batches": sorted(
            b.get("batch") for b in (st.get("batches") or [])
            if isinstance(b, dict) and b.get("run") is not None
            and isinstance(b.get("batch"), int)),
        "summary": summary,
        "recorded_at": _utc_now(),
    }
    return _commit_validation(repo_root, task_id, st, validation, observed)


def _commit_validation(repo_root, task_id, st, validation, observed) -> dict:
    """验收记录的锁内提交（快照在锁外取好，这里只做复核 + 写入 +
    journal 追加）。"""
    def _mutate(current):
        # 锁内复核：终态冻结 / 零 run 拦截 / 在途拦截
        _ensure_not_terminal(current, "record_validation")
        _ensure_has_run_batch(current, task_id, "record_validation")
        in_flight = in_flight_batches(current)
        if in_flight:
            batch = in_flight[0]
            run = _run_of(batch)
            raise ValueError(
                messages.TASK_VALIDATION_RUN_IN_FLIGHT
                % ("record_validation", task_id, batch.get("batch"),
                   run.get("run_id"), run.get("state")))
        current["validation"] = validation
        current["delivery"] = observed
        return current

    new_state = state.update_task_state(repo_root, task_id, _mutate)
    journal.append_event(
        repo_root, task_id,
        {"event": "validation_recorded", "status": validation["status"],
         "batches": validation["batches"], "evidence": validation["evidence"]})
    return new_state
# —— 终审记录 ——

def _park_waiting_user(repo_root, task_id, st) -> dict:
    """把活动任务停泊进 waiting_user（一次状态事务；停泊共用通道）。

    任务状态为 active → 经一次 set_status 状态事务迁入 waiting_user
    （落 waiting_user 事件，from = 原状态）；已是 waiting_user → 不重
    复迁移（set_status 同态幂等，不落事件、零迁移）。返回迁移后的状态
    。修复轮上限与 run 预算共用同一停泊通道。
    """
    if st.get("status") == "waiting_user":
        return st
    return set_status(repo_root, task_id, "waiting_user")



def _ensure_review_fact_gates(st, task_id) -> None:
    """终审按事实排序闸（预检与锁内复核共用）。

    - 没有任何验收记录 → TASK_REVIEW_NO_VALIDATION；
    - 验收 status != "passed" → TASK_REVIEW_VALIDATION_FAILED；
    - 存在带 run 但不在 validation.batches 里的批次，或在途批次非空
      → TASK_REVIEW_STALE_AFTER_LAUNCH（点名批次）。
    """
    validation = st.get("validation")
    if not isinstance(validation, dict):
        raise ValueError(messages.TASK_REVIEW_NO_VALIDATION % task_id)
    if validation.get("status") != "passed":
        raise ValueError(
            messages.TASK_REVIEW_VALIDATION_FAILED
            % (task_id, validation.get("status")))
    validated = set()
    recorded = validation.get("batches")
    if isinstance(recorded, list):
        for item in recorded:
            if isinstance(item, int) and not isinstance(item, bool):
                validated.add(item)
    stale = []
    for batch in st.get("batches") or []:
        if isinstance(batch, dict) and _run_of(batch) is not None \
                and batch.get("batch") not in validated:
            stale.append(batch.get("batch"))
    in_flight = in_flight_batches(st)
    if stale or in_flight:
        numbers = sorted(set(stale) | set(
            b.get("batch") for b in in_flight))
        raise ValueError(
            messages.TASK_REVIEW_STALE_AFTER_LAUNCH
            % (", ".join(str(n) for n in numbers), task_id))


def _ensure_new_delivery_since_fix_verdict(st, verdict, task_id) -> None:
    """同一交付不得再审（规格 3.6）：已有 fix-first / rethink 裁决、
    本次裁决与之不同、且当前验收的交付与那次终审记录的交付相同（中
    间没有新实施）→ 拒绝——没有新实施不得重复审同一交付。同一裁决
    的重复登记仍走幂等返回（不消耗修复轮，本闸放行）。"""
    existing = st.get("review")
    if not isinstance(existing, dict) \
            or existing.get("verdict") not in ("fix-first", "rethink"):
        return
    if verdict == existing.get("verdict"):
        return
    validation = st.get("validation")
    recorded_delivery = existing.get("delivery")
    current_delivery = (validation.get("delivery")
                        if isinstance(validation, dict) else None)
    if not isinstance(recorded_delivery, dict) \
            or not isinstance(current_delivery, dict):
        return
    if delivery.compare(recorded_delivery, current_delivery):
        raise ValueError(
            messages.TASK_REVIEW_SAME_DELIVERY
            % (task_id, existing.get("verdict"), verdict, task_id))


def record_review(repo_root, task_id, reviewer, verdict, findings=None,
                  max_fix_rounds=2, dispatch_agent=None,
                  extra_round=False, interrupted=False) -> dict:
    """记录任务级终审裁决（pending / ship / fix-first / rethink），
    返回更新后的状态。

    - 形状闸同 v3.1（reviewer 非空 str；verdict ∈ REVIEW_VERDICTS；
      findings 非 None 须为非空 str；pending 不允许 findings；
      max_fix_rounds 非负 int（bool 不算）；dispatch_agent 为 str 或
      None）；extra_round 只对 fix-first / rethink 有意义（其它裁决
      给出 → ValueError）；interrupted 只对 pending 有意义（其它裁
      决给出 → ValueError）；
    - 重复登记幂等：已有终审记录、verdict 相同、且 review.delivery
      与 validation.delivery 相同（中间没有新的验收）→ 直接返回当前
      状态（不改 fix_rounds、不追加事件）；两个例外：pending 且
      interrupted=True 而现有 dispatch.state 不是 "interrupted"——
      把进行中的终审改记为被中断，照常写入；pending（不带
      interrupted=True）且给了 dispatch_agent 而现有 dispatch.state
      为 "interrupted"——被中断的终审重新登记在途，照常写入
      （dispatch 回到 dispatched）；其余重复登记一律幂等；
    - 同一交付不得再审（_ensure_new_delivery_since_fix_verdict）：
      已有 fix-first / rethink 裁决且交付未变时，登记其它裁决拒绝
      ——没有新实施不得重复审同一交付（同一裁决的重复登记仍幂等）；
    - 顺序闸按事实（_ensure_review_fact_gates）；不再比较时间戳；
    - 修复轮上限：fix-first / rethink 都计入（fix_rounds 加一，不再
      归零）；fix_rounds + 1 > max_fix_rounds 且 extra_round 为假 →
      不记录本次裁决，先把任务停泊进 waiting_user，再抛
      TASK_REVIEW_FIX_ROUND_CAP_PARKED；extra_round=True 跳过上限检
      查照常记录，任务因上限停泊在 waiting_user 时同一事务里转回
      active；
    - interrupted=True（verdict == "pending"）：记录块的
      dispatch.state 写 "interrupted"（agent_id 取 dispatch_agent）——
      终审待核实（review_verify）的唯一事实来源；
    - 重新登记在途（verdict == "pending"、不带 interrupted=True、
      给了 dispatch_agent，而现有 dispatch.state 为 "interrupted"）：
      照常写入——dispatch 回到 {"agent_id": <传入的 agent id>,
      "state": "dispatched"}，下一步回到 review_pending、完成守卫
      放行回合；
    - 记录块恰七键（reviewer / verdict / delivery=validation.delivery
      的深拷贝 / findings / round=裁决前 fix_rounds / dispatch /
      recorded_at）；顶层 delivery 不动——终审针对的就是验收时的那
      份观测；ship 不改 fix_rounds；
    - journal review_recorded（payload：reviewer / verdict / round；
      extra_round 授权时附带 "extra_round": true）。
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
    if dispatch_agent is not None and not isinstance(dispatch_agent, str):
        raise ValueError(
            messages.TASK_REVIEW_DISPATCH_AGENT_INVALID
            % (dispatch_agent,))
    if extra_round and verdict not in ("fix-first", "rethink"):
        raise ValueError(
            messages.TASK_REVIEW_EXTRA_ROUND_VERDICT_INVALID % (verdict,))
    if interrupted and verdict != "pending":
        raise ValueError(
            messages.TASK_REVIEW_INTERRUPTED_VERDICT_INVALID
            % (verdict,))
    st = _load_task_state(repo_root, task_id)
    _ensure_not_terminal(st, "record_review")
    _ensure_review_fact_gates(st, task_id)
    # 重复登记幂等（中间没有新验收的同一裁决）：不改 fix_rounds、不
    # 落事件、直接返回当前状态。两个例外：pending 且 interrupted=True
    # 而现有 dispatch.state 尚不是 "interrupted"（把进行中的终审改记
    # 为被中断）——照常写入；pending 不带 --interrupted 且给了
    # dispatch_agent 而现有 dispatch.state 为 "interrupted"（被中断
    # 的终审重新登记在途）——照常写入。其余重复登记一律幂等。
    existing = st.get("review")
    if isinstance(existing, dict) and existing.get("verdict") == verdict:
        validation = st.get("validation")
        recorded_delivery = existing.get("delivery")
        current_delivery = (validation.get("delivery")
                            if isinstance(validation, dict) else None)
        if isinstance(recorded_delivery, dict) \
                and isinstance(current_delivery, dict) \
                and delivery.compare(recorded_delivery, current_delivery):
            dispatch_existing = existing.get("dispatch")
            already_interrupted = (
                isinstance(dispatch_existing, dict)
                and dispatch_existing.get("state") == "interrupted")
            # 被中断的终审重新登记在途：pending（不带 --interrupted）且给了
            # --dispatch <agent id>，而现有 dispatch.state 为 "interrupted"
            # ——照常写入（dispatch 回到 dispatched、记下新的 agent id），完
            # 成守卫才肯放行回合、下一步回到 review_pending
            resumed_dispatch = (verdict == "pending" and not interrupted
                                and dispatch_agent is not None
                                and already_interrupted)
            if not ((verdict == "pending" and interrupted
                     and not already_interrupted) or resumed_dispatch):
                return st
    # 同一交付不得再审（规格 3.6）：fix-first / rethink 之后交付未变
    # 时，登记其它裁决拒绝——置于幂等返回之后、修复轮上限预检之前
    _ensure_new_delivery_since_fix_verdict(st, verdict, task_id)
    # 修复轮上限预检（锁外快速失败）：fix-first / rethink 命中且没有
    # extra_round 授权 → 不记录本次评审——先把活动任务停泊进
    # waiting_user（一次状态事务；已是 waiting_user 不重复迁移），再
    # 抛上限错误
    fix_rounds = st.get("fix_rounds")
    if isinstance(fix_rounds, bool) or not isinstance(fix_rounds, int):
        fix_rounds = 0
    if verdict in ("fix-first", "rethink") \
            and fix_rounds + 1 > max_fix_rounds and not extra_round:
        _park_waiting_user(repo_root, task_id, st)
        raise ValueError(
            messages.TASK_REVIEW_FIX_ROUND_CAP_PARKED % (max_fix_rounds,))
    recorded = {"round": None, "extra_round": bool(extra_round)}

    def _mutate(current):
        # 锁内复核全部前置（事实闸 + 同一交付闸 + 上限），随后写入恰
        # 七键记录块
        _ensure_not_terminal(current, "record_review")
        _ensure_review_fact_gates(current, task_id)
        _ensure_new_delivery_since_fix_verdict(current, verdict, task_id)
        current_fix_rounds = current.get("fix_rounds")
        if isinstance(current_fix_rounds, bool) \
                or not isinstance(current_fix_rounds, int):
            current_fix_rounds = 0
        if verdict in ("fix-first", "rethink") \
                and current_fix_rounds + 1 > max_fix_rounds \
                and not extra_round:
            raise ValueError(
                messages.TASK_REVIEW_FIX_ROUND_CAP
                % (current_fix_rounds, max_fix_rounds))
        validation = current.get("validation")
        current["review"] = {
            "reviewer": reviewer,
            "verdict": verdict,
            "delivery": copy.deepcopy(validation.get("delivery")),
            "findings": findings,
            "round": current_fix_rounds,
            "dispatch": {
                "agent_id": dispatch_agent,
                "state": ("interrupted" if verdict == "pending"
                          and interrupted
                          else "dispatched" if verdict == "pending"
                          else "none"),
            },
            "recorded_at": _utc_now(),
        }
        if verdict in ("fix-first", "rethink"):
            current["fix_rounds"] = current_fix_rounds + 1
        recorded["round"] = current_fix_rounds
        # extra_round 授权且任务因上限停泊在 waiting_user → 同一事务
        # 里转回 active（waiting_user → active 迁移门放行）
        if extra_round and current.get("status") == "waiting_user":
            current["status"] = "active"
        return current

    new_state = state.update_task_state(repo_root, task_id, _mutate)
    event = {"event": "review_recorded", "reviewer": reviewer,
             "verdict": verdict, "round": recorded["round"]}
    if recorded["extra_round"]:
        event["extra_round"] = True
    journal.append_event(repo_root, task_id, event)
    return new_state


# —— 唤醒武装 / 唤醒恢复记账（语义不变，迁到新状态形状） ——

def arm_wake(repo_root, task_id, carrier_id, wake_at) -> dict:
    """武装 auto 模式的唤醒载体，返回更新后的状态 dict。

    - carrier_id / wake_at 均为非空 str（结构性拒绝 ValueError）；
    - 任务必须存在且非终态；status == "waiting_user" 拒绝（等用户期
      间不给计时器——先经 `wake <task_id> --resume` 转回 active）；
      resume.mode 必须为 "auto"（manual 模式拒绝）；
    - 锁内设置 resume.carrier_id / wake_at / armed_at（当前时间戳）
      并置 wake_state = "armed"；成功后落 wake_armed 事件（payload：
      carrier_id / wake_at / count）。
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


def record_wake_resumed(repo_root, task_id, carrier_id=None) -> dict:
    """记录一次定时唤醒恢复落账，返回更新后的状态 dict。

    - 任务必须存在且非终态；resume.mode 必须为 "auto"；resume.count
      必须小于 resume.max（预算耗尽拒绝）；
    - carrier_id 为 None：行为与不带载体校验的旧口径完全一致（用户
      的「继续」与未带载体的唤醒恢复不经本参数）；
    - carrier_id 给出（非空 str，否则同样拒绝）：锁内要求
      resume.wake_state == "armed" 且 resume.carrier_id == carrier_id
      ——只有与当前武装载体一致的唤醒才计数（载体不一致 / 未武装 →
      TASK_WAKE_CARRIER_STALE，零计数）；
    - 通过后与原逻辑相同：锁内 count 加一、wake_state 置 "fired"
      （carrier_id 保留供追溯）；status 为 waiting_user 时置回
      active（迁移经 update_task_state 的转换门二次把关）；
    - 成功后落 wake_resumed 事件（payload：count / max / carrier_id
      ，count / max 取提交后落盘值）。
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
        if carrier_id is not None and (
                not isinstance(carrier_id, str) or carrier_id == ""
                or block.get("wake_state") != "armed"
                or block.get("carrier_id") != carrier_id):
            # 带载体校验（锁内权威）：只有当前武装的载体能推进自动预算
            raise ValueError(
                messages.TASK_WAKE_CARRIER_STALE
                % (carrier_id, task_id, block.get("carrier_id"),
                   block.get("wake_state")))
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
         "max": committed["max"], "carrier_id": carrier_id})
    return new_state


def record_wake_fired(repo_root, task_id, carrier_id, *, counted) -> dict:
    """记录一次定时唤醒到点（wake 到点落账：计数档 / 巡视档），返回
    更新后的状态 dict。

    - counted 必须是 bool（结构性拒绝 ValueError）；carrier_id 必须
      是非空 str（同样 ValueError）；
    - 任务必须存在且非终态；resume.mode 必须为 "auto"（锁外预检与
      锁内复核各一次）；
    - 锁内：resume.wake_state 必须为 "armed" 且 resume.carrier_id 与
      carrier_id 一致（否则 TASK_WAKE_FIRED_CARRIER_STALE——零写入
      零计数：只有任务自己武装的载体能登记它的到点）；counted 为真
      且 count >= max → TASK_WAKE_FIRED_BUDGET_EXHAUSTED（同样零写
      入——巡视唤醒不消耗预算，不做这条检查）；通过后：counted 为
      真 → count 加一；两种档位 wake_state 都置 "fired"（carrier_id
      原样保留供追溯）；
    - 事务提交成功后恰落一条事件：counted → wake_resumed（payload：
      count / max / carrier_id），否则 wake_patrol（定时唤醒到点但
      主会话无事可做——不计数，预算不受影响）。
    """
    if not isinstance(counted, bool):
        raise ValueError(messages.TASK_WAKE_FIRED_COUNTED_INVALID % (counted,))
    if not isinstance(carrier_id, str) or carrier_id == "":
        raise ValueError(
            messages.TASK_WAKE_FIRED_CARRIER_REQUIRED % (carrier_id,))
    st = _load_task_state(repo_root, task_id)
    _ensure_not_terminal(st, "record_wake_fired")
    resume_block = st.get("resume")
    mode = (resume_block.get("mode")
            if isinstance(resume_block, dict) else None)
    if mode != "auto":
        raise ValueError(
            messages.TASK_WAKE_FIRED_MODE_INVALID % (task_id, mode))
    committed = {"count": None, "max": None}

    def _mutate(current):
        # 锁内权威复核：终态冻结、手动档拒绝、载体一致性、预算（计数档）
        _ensure_not_terminal(current, "record_wake_fired")
        block = current["resume"]
        if block.get("mode") != "auto":
            raise ValueError(
                messages.TASK_WAKE_FIRED_MODE_INVALID
                % (task_id, block.get("mode")))
        if block.get("wake_state") != "armed" \
                or block.get("carrier_id") != carrier_id:
            # 只有当前武装的载体能登记自动唤醒（载体不一致 / 未武装
            # → 零写入，计数不动）
            raise ValueError(
                messages.TASK_WAKE_FIRED_CARRIER_STALE
                % (carrier_id, task_id, block.get("carrier_id"),
                   block.get("wake_state")))
        count = block.get("count")
        mx = block.get("max")
        if counted and count >= mx:
            raise ValueError(
                messages.TASK_WAKE_FIRED_BUDGET_EXHAUSTED
                % (task_id, count, mx))
        if counted:
            block["count"] = count + 1
        block["wake_state"] = "fired"
        committed["count"] = block["count"]
        committed["max"] = mx
        return current

    new_state = state.update_task_state(repo_root, task_id, _mutate)
    journal.append_event(
        repo_root, task_id,
        {"event": "wake_resumed" if counted else "wake_patrol",
         "count": committed["count"], "max": committed["max"],
         "carrier_id": carrier_id})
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
      掉）；其它目标状态不受影响；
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
        # carrier_id 保留供追溯；其它目标状态不受影响）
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

def _ensure_no_in_flight(st, task_id, op) -> None:
    """fail / cancel 的在途闸：存在在途批次 → TASK_FINISH_RUN_IN_FLIGHT
    （点名批次与 run_id，说明须先让宿主停止并 record_result 记到终态）。"""
    in_flight = in_flight_batches(st)
    if in_flight:
        batch = in_flight[0]
        run = _run_of(batch)
        raise ValueError(
            messages.TASK_FINISH_RUN_IN_FLIGHT
            % (op, task_id, run.get("run_id"), batch.get("batch"),
               run.get("state")))


def _ensure_no_unknown_submit(st, task_id, op) -> None:
    """fail / cancel 的未知提交闸：存在 submit == "unknown" 的批次 →
    拒绝（未知提交按「可能正在执行」对待——保持占用、先核实：有 run
    就 launch 绑定并登记终态；确认没有 run 才释放预约）。"""
    unknown = [
        batch.get("batch") for batch in (st.get("batches") or [])
        if isinstance(batch, dict) and batch.get("submit") == "unknown"]
    if unknown:
        raise ValueError(
            messages.TASK_FINISH_SUBMIT_UNKNOWN
            % (op, task_id, ", ".join(str(n) for n in unknown),
               task_id, task_id))


def _finish(repo_root, task_id, terminal_status, outcome, *,
            require_idle) -> dict:
    """终态收尾公共通道：在途闸与未知提交闸（fail / cancel）+ 终态
    迁移 + 写者守卫释放 + task_finished 事件。

    - fail / cancel 先查在途批次，非空 → 拒绝；再查提交结果未知的批
      次（未知提交按「可能正在执行」对待——保持占用、先核实），非空
      → 拒绝；cancel 成功时置 cancel.confirmed_at = now（cancel 为
      None 时先建）；
    - 迁移门同 set_status（旧 == 目标终态 → 同终态重放放行：不重复
      施加终态，但事件与守卫释放幂等重做——hook 重入安全；跨终态
      迁移一律拒绝）；实际迁移与重放判定一并经 state.update_task_
      state 状态事务落盘（锁内对新鲜盘面判定，绝不依赖锁外 pre-load
      的陈旧读数）；
    - 事件统一为 task_finished，payload {"outcome", "from"}（from =
      收尾前状态，恒取锁内新鲜盘面的收尾前状态）；事件仅在状态事务
      提交成功后追加；
    - 施加终态的同一状态事务里，resume.wake_state 非 "none" 一并清为
      "none"（计时器已被主会话停掉，账本不再宣称 armed / fired）；
      carrier_id / wake_at / armed_at 原样保留作历史（state 的 resume
      校验本就允许 wake_state == "none" 而非空 carrier_id，无需放宽）；
      同终态重放走零变更放行，不重复改；
    - 状态事务提交并确认盘上仍为同终态（防御闸）后：先释放写者守卫
      （journal 写失败不会留下「终态任务仍持有守卫」的残留），再追加
      task_finished 事件；
    - runtime.writer_guard.release 幂等；守卫属其它任务时 release 拒
      绝且不误删——终态事实不因此回滚。
    """
    st = _load_task_state(repo_root, task_id)
    # 预检快速失败（结构性拒绝在锁外给出；锁内 mutate 权威复核）
    if require_idle:
        _ensure_no_in_flight(st, task_id, outcome)
        _ensure_no_unknown_submit(st, task_id, outcome)
    _ensure_transition_allowed(st, terminal_status, outcome)
    event_from = {"value": None}

    def _mutate(current):
        # 锁内新鲜盘面权威判定重放：同终态 → 零变更放行（不重复改）；
        # 否则在途闸、未知提交闸与迁移门复核后施加终态（update_task_
        # state 的转换门二次把关）
        if require_idle:
            _ensure_no_in_flight(current, task_id, outcome)
            _ensure_no_unknown_submit(current, task_id, outcome)
        event_from["value"] = current.get("status")
        if current.get("status") == terminal_status:
            return current
        _ensure_transition_allowed(current, terminal_status, outcome)
        current["status"] = terminal_status
        # 计时状态一并清掉（wake_state 非 "none" → "none"）：计时器已
        # 被主会话停掉，账本不再宣称 armed / fired；carrier_id /
        # wake_at / armed_at 保留作历史，不改
        resume_block = current.get("resume")
        if isinstance(resume_block, dict) \
                and resume_block.get("wake_state") != "none":
            resume_block["wake_state"] = "none"
        if outcome == "cancelled":
            cancel_block = current.get("cancel")
            now = _utc_now()
            if isinstance(cancel_block, dict):
                cancel_block["confirmed_at"] = now
            else:
                current["cancel"] = {"requested_at": now,
                                     "confirmed_at": now}
        return current

    st = state.update_task_state(repo_root, task_id, _mutate)
    if st.get("status") != terminal_status:
        raise ValueError(
            messages.TASK_FINISH_POST_COMMIT_MISMATCH
            % (outcome, task_id, st.get("status"), terminal_status))
    writer_guard.release(
        state.resolve_repository_root(st, repo_root), task_id)
    journal.append_event(
        repo_root, task_id,
        {"event": "task_finished", "outcome": outcome,
         "from": event_from["value"]})
    return st


def complete(repo_root, task_id) -> dict:
    """完成任务（→ completed + task_finished 事件 + 释放写者守卫）。

    完成判定本身归 completion.evaluate；本函数不加在途闸
    （complete 不变）。
    """
    return _finish(repo_root, task_id, "completed", "completed",
                   require_idle=False)


def fail(repo_root, task_id) -> dict:
    """失败收尾（→ failed + task_finished 事件 + 释放写者守卫）；
    在途 run 非空即拒绝。"""
    return _finish(repo_root, task_id, "failed", "failed",
                   require_idle=True)


def cancel(repo_root, task_id) -> dict:
    """取消任务（→ cancelled + task_finished 事件 + 释放写者守卫）；
    在途 run 非空即拒绝；成功时确认时刻落 cancel.confirmed_at。"""
    return _finish(repo_root, task_id, "cancelled", "cancelled",
                   require_idle=True)
