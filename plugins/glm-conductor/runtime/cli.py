#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3 运行层 CLI（v3 P1-C：10 个动词命令的薄壳操作面）。

职责：
    以单行 JSON stdout 的手写参数解析薄壳提供 10 个动词命令：
    start / compile / launch / validate / review / finish / status /
    wake / config / doctor。校验与变换全部在领域层（runtime.config /
    runtime.resume / runtime.state / runtime.task / runtime.workflow
    .compiler / runtime.writer_guard / runtime.quota.resolver），本模
    块只做参数解析、调用领域层、输出单行 JSON、退出码映射。

调用形态：
    python3 plugins/glm-conductor/runtime/cli.py <command> [位置参数]
    [--flag value]；所有命令都接受 --repo <path>（账本根兼仓库根），
    缺省当前工作目录。

输出与退出码契约：
    stdout 恒恰好一行 JSON（json.dumps(..., ensure_ascii=True)）：
      - 成功：本命令的结果对象；
      - 退出码 2（请求被拒绝：用法错误 / 未知命令 / 参数取值非法 /
        任务不存在 / 领域层 ValueError，含 ConfigError）：
        {"error": "<英文消息>"}；
      - 退出码 1（意外错误：I/O 故障 / 缺陷）：
        {"error": "<异常类型>: <消息>"}。
    未知命令或无参数：退出码 2，stderr 打印用法文本
    （messages.CLI_USAGE）。

compile 的领域拒绝翻译（规格未单独给出其退出码，按「请求被拒绝」
档收口）：compile_workflow 的 WorkflowCompileError 与 ownership 的
OwnershipConflictError / OwnershipError 不是 ValueError 子类，统一
包装为 ValueError（消息原样）→ 退出码 2——与 v2 CLI 的 compile 面
对同类拒绝的退出码口径一致。

依赖方向：
    本模块是薄壳；插件根经 sys.path 引导（沿用现有写法），入口函数
    main(argv=None) -> int。领域模块在命令函数体内 import（monkeypatch
    友好，沿用 v2 CLI 的既有风格）。

依赖：
    仅 Python 3 标准库（datetime / json / os / pathlib / sys）
    + runtime.config / runtime.messages / runtime.resume / runtime.state
    + 各命令函数体内按需 runtime.task / runtime.writer_guard /
      runtime.workflow.compiler / runtime.ownership /
      runtime.quota.resolver；零第三方依赖，3.7 兼容语法。
"""

import copy
import json
import os
import pathlib
import sys
from datetime import datetime, timezone

# 接线插件根以复用 runtime（CLI 脚本与 runtime/ 同插件）
PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from runtime import config, messages, resume, state  # noqa: E402

# v3 十个动词命令（按字母序；分发逻辑以本常量为准）
COMMANDS = ("compile", "config", "doctor", "finish", "launch", "review",
            "start", "status", "validate", "wake")

# doctor 读取宿主 agent 状态文件的环境变量名
AGENTS_STATE_ENV = "ZCODE_AGENTS_STATE"


class _UsageError(ValueError):
    """用法 / 命令 / 参数取值错误——请求拒绝类，退出码 2。"""


def _emit(payload):
    """向 stdout 写单行 JSON（ensure_ascii=True，契约锚点）。"""
    sys.stdout.write(json.dumps(payload, ensure_ascii=True) + "\n")


def _resolve_repo(raw):
    """--repo <path> 解析：缺省当前工作目录。"""
    return raw if raw else os.getcwd()


def _repo_absolute(repo):
    """repo 的归一绝对路径（abspath 先行——Python 3.7 的 Windows
    resolve() 对不存在的相对路径不做绝对化，与
    state.bind_repository_root 同款口径）。"""
    return str(pathlib.Path(os.path.abspath(repo)).resolve())


def _carrier_posix(path):
    """续跑载体路径的正斜杠形态（仅替换分隔符，其余字符一律不变）：
    Windows 反斜杠路径不加引号粘进 Git Bash 类 shell 会丢失分隔符。"""
    return pathlib.Path(path).as_posix()


def _utc_now():
    """当前 UTC 时刻（doctor 高峰提示的可注入时钟锚点；测试
    monkeypatch 本函数即可固定 doctor 看到的当前时刻）。"""
    return datetime.now(timezone.utc)


def _parse_args(command, args, value_flags=(), boolean_flags=(),
                repeatable=(), usage=""):
    """手写旗标解析（v3 薄壳统一入口；沿用现有手写风格，不引入 argparse）。

    返回 (positions, flags, multi) 三元组：
      - positions：按出现顺序收集的裸位置参数；
      - flags：值旗标 → 字符串值（重复给值 → 最后一次生效）；布尔
        旗标出现 → True（缺省 None，取值用 flags.get(name)）；
      - multi：repeatable 值旗标 → 全部取值的 list（按出现顺序）。
    非 repeatable 旗标出现超过一次 → 用法错误；未知旗标 → 用法错误；
    值旗标缺取值 → 用法错误。旗标可出现在任意位置（位置参数区间内
    的 -- 词法按旗标解释）。
    """
    positions = []
    flags = {}
    multi = {}
    seen = {}
    index = 0
    while index < len(args):
        token = args[index]
        if token.startswith("--"):
            if token in boolean_flags:
                seen[token] = seen.get(token, 0) + 1
                flags[token] = True
                index += 1
            elif token in value_flags:
                if index + 1 >= len(args):
                    raise _UsageError(
                        (messages.CLI_USAGE_FLAG_MISSING_VALUE
                         % (command, token)) + usage)
                seen[token] = seen.get(token, 0) + 1
                flags[token] = args[index + 1]
                if token in repeatable:
                    multi.setdefault(token, []).append(args[index + 1])
                index += 2
            else:
                raise _UsageError(
                    (messages.CLI_USAGE_UNKNOWN_FLAG
                     % (command, token)) + usage)
        else:
            positions.append(token)
            index += 1
    for flag in list(value_flags) + list(boolean_flags):
        if flag in repeatable:
            continue
        if seen.get(flag, 0) > 1:
            raise _UsageError(
                (messages.CLI_USAGE_FLAG_ONCE % (command, flag)) + usage)
    return positions, flags, multi


def _load_model_manifest(path):
    """读取 --models 模型清单（start 第 2 步）：JSON 数组或含 models
    键的对象，每项为模型 id 字符串或含 id 键的对象 → 全部 id 列表。

    文件不可读 / JSON 损坏 / 形状非法 → ValueError（退出码 2）。"""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except OSError as exc:
        raise ValueError(
            messages.CLI_START_MODELS_READ_ERROR % (path, exc)) from exc
    except ValueError as exc:  # json.JSONDecodeError 是 ValueError 子类
        raise ValueError(
            messages.CLI_START_MODELS_PARSE_ERROR % (path, exc)) from exc
    if isinstance(document, list):
        entries = document
    elif (isinstance(document, dict)
          and isinstance(document.get("models"), list)):
        entries = document["models"]
    else:
        raise ValueError(
            messages.CLI_START_MODELS_SHAPE_INVALID
            % (path, type(document).__name__))
    ids = []
    for entry in entries:
        if isinstance(entry, str) and entry != "":
            ids.append(entry)
        elif (isinstance(entry, dict)
              and isinstance(entry.get("id"), str)
              and entry.get("id") != ""):
            ids.append(entry["id"])
        else:
            raise ValueError(
                messages.CLI_START_MODELS_ENTRY_INVALID % (entry,))
    return ids


def _load_block_nodes(path, graph_check=True):
    """读取块文件（start 第 3 步与 compile 第 1 步共用）：接受
    {"task_context": {...}, "nodes": [...]} 或直接的 node 数组；节点
    形状（work_unit.validate_node）恒校验，整图（dependency.
    graph_errors）校验仅当 graph_check=True 时做——start 的块文件必须
    自包含（文件级整图校验保持不变），而 compile 的增量合并按
    v3 P1-C2 §7.1 不做文件级缺失引用检查（整图校验归合并后任务的
    state.validate_state）。返回节点列表。

    文件不可读 / JSON 损坏 / 既非对象又非数组 / nodes 非数组 / 节点
    非法（或 graph_check=True 时图非法）→ ValueError（退出码 2）。"""
    from runtime import dependency, work_unit
    try:
        with open(path, "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except OSError as exc:
        raise ValueError(
            messages.CLI_BLOCKS_FILE_READ_ERROR % (path, exc)) from exc
    except ValueError as exc:  # json.JSONDecodeError 是 ValueError 子类
        raise ValueError(
            messages.CLI_BLOCKS_FILE_PARSE_ERROR % (path, exc)) from exc
    if isinstance(document, list):
        nodes = document
    elif isinstance(document, dict):
        nodes = document.get("nodes")
    else:
        nodes = None
    if not isinstance(nodes, list):
        raise ValueError(
            messages.CLI_BLOCKS_FILE_SHAPE_INVALID
            % (path, type(document).__name__))
    errors = []
    for node in nodes:
        errors.extend(work_unit.validate_node(node))
    if graph_check:
        errors.extend(dependency.graph_errors(nodes))
    if errors:
        raise ValueError(
            messages.CLI_BLOCKS_FILE_INVALID % "; ".join(errors))
    return nodes


def _parse_max_resumes(raw):
    """--max-resumes 解析：缺省 None（不覆盖）；给出时必须为 >= 0 的
    整数字面量（否则 ValueError，退出码 2）；范围 [0, 20] 与交叉约
    束由 merge_options 的 validate_config 收口。"""
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(
            messages.CLI_USAGE_START_MAX_RESUMES_INVALID % (raw,))
    if value < 0:
        raise ValueError(
            messages.CLI_USAGE_START_MAX_RESUMES_INVALID % (raw,))
    return value


def _gate_commands(nodes, dedup=False):
    """块的门命令全文列表：仅声明了 gate 的块，" ".join(gate) 全文，
    按块 id 升序；dedup=True 时去重（start 的任务面口径，R1 §5）。
    没有门 → 空列表。"""
    entries = []
    for node in sorted(
            (item for item in nodes if isinstance(item, dict)),
            key=lambda item: str(item.get("id") or "")):
        gate = node.get("gate")
        if isinstance(gate, list) and gate:
            entries.append(" ".join(str(item) for item in gate))
    if dedup:
        entries = list(dict.fromkeys(entries))
    return entries


def _task_card(task_id, goal, merged, nodes, wake, resume_block, gates):
    """start 输出的 markdown 任务卡（不超过 12 行；续跑行按 wake 的
    实际内容写；门命令行在 worker model 行之后，R1 §5）。"""
    if wake.get("action") == "background":
        moment = resume.parse_iso_utc(wake["wake_at"])
        first_wake = moment.astimezone().strftime("%H:%M")
        resume_line = "on (budget %d, first wake %s)" % (
            resume_block.get("max", 0), first_wake)
    else:
        resume_line = "off (%s)" % wake.get("reason", "manual")
    return "\n".join([
        "## conductor task %s" % task_id,
        "goal: %s" % goal,
        "assure: %s | final review: %s" % (
            merged["assure"], "on" if merged["final_review"] else "off"),
        "blocks: %d (%s)" % (len(nodes), ", ".join(
            node.get("id", "") for node in nodes)),
        "worker model: %s" % merged["worker_model"],
        "gates: %s" % (" | ".join(gates) if gates else "none"),
        "workflow confirmation-free: %s" % merged["auto_approve_workflow"],
        "auto resume: %s" % resume_line,
    ])


# ============================================================
# —— start ——
# ============================================================

def _cmd_start(args):
    """start <task_id> <goal> --blocks <blocks.json> [...]：创建任务并
    输出启动面（结果对象 + task_card）。"""
    positions, flags, _multi = _parse_args(
        "start", args,
        value_flags=("--blocks", "--assure", "--model", "--models",
                     "--max-resumes", "--repo"),
        boolean_flags=("--no-review", "--no-resume"),
        usage=messages.CLI_USAGE_START)
    if len(positions) != 2:
        raise _UsageError(messages.CLI_USAGE_START)
    task_id, goal = positions
    blocks_path = flags.get("--blocks")
    if blocks_path is None:
        raise _UsageError(messages.CLI_USAGE_START_BLOCKS_REQUIRED)
    repo = _resolve_repo(flags.get("--repo"))

    # 1) 配置面：DEFAULTS ← 用户配置 ← project config，再应用命令行覆盖
    cfg = config.load_config(repo)
    overrides = {
        "assure": flags.get("--assure"),
        "final_review": (False if flags.get("--no-review") else None),
        "worker_model": flags.get("--model"),
        "max_resumes": _parse_max_resumes(flags.get("--max-resumes")),
        "auto_resume": (False if flags.get("--no-resume") else None),
    }
    merged = config.merge_options(cfg, overrides)

    # 2) --models 清单对账（给出时）：worker 模型基础 id 必须在清单内
    if flags.get("--models"):
        manifest_ids = _load_model_manifest(flags["--models"])
        base_ids = sorted({raw.split("$", 1)[0] for raw in manifest_ids})
        worker_base = merged["worker_model"].split("$", 1)[0]
        if worker_base not in base_ids:
            raise ValueError(
                messages.CLI_START_WORKER_MODEL_NOT_IN_MANIFEST
                % (merged["worker_model"], worker_base,
                   ", ".join(base_ids)))

    # 3) 块文件：读取 + 校验，空列表拒绝
    nodes = _load_block_nodes(blocks_path)
    if not nodes:
        raise ValueError(messages.CLI_USAGE_START_BLOCKS_EMPTY)

    # 4) 任务启动（start_task 的 options 恒四键）
    from runtime import task
    options = {
        "assure": merged["assure"],
        "final_review": merged["final_review"],
        "worker_model": merged["worker_model"],
        "resume": {
            "mode": "auto" if merged["auto_resume"] else "manual",
            "max": merged["max_resumes"] if merged["auto_resume"] else 0,
        },
    }
    st = task.start_task(repo, task_id, goal, nodes, options)

    # 5) 续跑武装指令（auto 模式才规划唤醒；peak 配置随之生效——
    #    唤醒落在高峰窗口内即推迟到窗口结束 + 宽限分钟）
    if merged["auto_resume"]:
        from runtime.quota import resolver
        now = datetime.now(timezone.utc)
        reset_at = resolver.resolve_window(repo)["reset_at"]
        wake = resume.arm_instruction(
            task_id, goal, st["status"], st["resume"],
            _carrier_posix(_repo_absolute(repo)),
            _carrier_posix(pathlib.Path(__file__).resolve()),
            now=now, reset_at=reset_at,
            grace_minutes=merged["wake_grace_minutes"],
            peak=merged)
    else:
        wake = {"action": "none", "reason": "manual"}

    card = _task_card(task_id, goal, merged, nodes, wake, st["resume"],
                      _gate_commands(nodes, dedup=True))
    _emit({
        "task_id": task_id,
        "gates": _gate_commands(nodes, dedup=True),
        "goal": goal,
        "assure": merged["assure"],
        "final_review": merged["final_review"],
        "worker_model": merged["worker_model"],
        "auto_approve_workflow": merged["auto_approve_workflow"],
        "blocks": len(nodes),
        "resume": st["resume"],
        "wake": wake,
        "task_card": card,
    })
    return 0


# ============================================================
# —— compile ——
# ============================================================

def _cmd_compile(args):
    """compile <blocks.json> --task <task_id> [--out <path>]：把块文件
    的块（仅本批）编译为确定性 TS 源（只生成源码，绝不自动执行）。
    先在内存里校验合并与编译，全部成功才先写出脚本文件、再提交合并
    落盘（写文件失败 → 退出码 1、任务零改动；校验 / 编译失败 → 退
    出码 2、零落盘，R1 §4）。缺省输出路径带批次号（.glm-conductor/
    workflow-<task_id>-<k>.ts，k = 任务 workflow_runs 长度 + 1）——
    上一批还在跑的脚本文件不会被新一批覆盖。"""
    positions, flags, _multi = _parse_args(
        "compile", args,
        value_flags=("--task", "--out", "--repo"),
        usage=messages.CLI_USAGE_COMPILE)
    if len(positions) != 1:
        raise _UsageError(messages.CLI_USAGE_COMPILE)
    blocks_path = positions[0]
    task_id = flags.get("--task")
    if task_id is None:
        raise _UsageError(messages.CLI_USAGE_COMPILE_TASK_REQUIRED)
    repo = _resolve_repo(flags.get("--repo"))

    # 1) 读取块文件（逐节点形状校验；文件级整图校验不做——增量合并
    #    允许 depends_on 任务中已有的块 id，整图校验归合并后候选状态
    #    的 state.validate_state；空批拒绝）
    batch = _load_block_nodes(blocks_path, graph_check=False)
    if not batch:
        raise ValueError(messages.CLI_COMPILE_BLOCKS_EMPTY)

    # 2) 任务必须存在
    st = state.load_state(repo, task_id)
    if st is None:
        raise ValueError(messages.CLI_TASK_MISSING % (task_id, repo))

    # 3) 内存里合并（同 id 替换、新 id 追加）并构造候选状态做全量
    #    校验：有错误 → 退出码 2，不写任何东西（R1 §4 步骤 2-3）
    merged = _merge_blocks(st.get("blocks") or [], batch)
    candidate = dict(st)
    candidate["blocks"] = merged
    errors = state.validate_state(candidate)
    if errors:
        raise ValueError(
            messages.CLI_COMPILE_REJECTED % "; ".join(errors))

    # 4) 编译子图：本批的深拷贝，depends_on 剪掉不在本批的 id——
    #    这些依赖由任务里已有的块满足；既不在本批也不在任务里的依
    #    赖已被第 3 步整图校验拒绝（R1 §4 步骤 4）
    batch_ids = set()
    for node in batch:
        node_id = node.get("id") if isinstance(node, dict) else None
        if isinstance(node_id, str) and node_id != "":
            batch_ids.add(node_id)
    subgraph = copy.deepcopy(batch)
    for node in subgraph:
        if isinstance(node, dict):
            node["depends_on"] = [
                dep for dep in (node.get("depends_on") or [])
                if dep in batch_ids]

    # 5) 子图上的编译期校验（形状 / 门命令名 / ownership 冲突 →
    #    退出码 2，不写任何东西；task_context 由任务事实构成）
    from runtime import ownership
    from runtime.workflow import compiler
    task_context = {
        "task_ref": task_id,
        "goal": st.get("goal"),
        "repository": _repo_absolute(repo),
    }
    try:
        stages = ownership.plan_stages(subgraph)
        source = compiler.compile_workflow(subgraph, task_context)
    except (compiler.WorkflowCompileError, ownership.OwnershipConflictError,
            ownership.OwnershipError) as exc:
        raise ValueError(messages.CLI_COMPILE_REJECTED % exc) from exc

    # 6) 全部成功才写盘：先写出脚本文件（写失败 → 退出码 1，任务
    #    零改动），再提交合并（锁内对新鲜盘面重放同一合并）——S1 §6
    if flags.get("--out"):
        raw_out = flags["--out"]
    else:
        # 缺省输出路径带批次号 k = 任务 workflow_runs 长度 + 1（第几
        # 批）：上一批还在跑的脚本文件不会被新一批覆盖
        batch_number = len(st.get("workflow_runs") or []) + 1
        raw_out = str(pathlib.Path(repo) / ".glm-conductor"
                      / ("workflow-%s-%d.ts" % (task_id, batch_number)))
    out_path = pathlib.Path(os.path.abspath(raw_out)).resolve()
    out_path.write_bytes(source.encode("utf-8"))

    def _mutate(current):
        current["blocks"] = _merge_blocks(current.get("blocks") or [],
                                          batch)
        return current

    state.update_task_state(repo, task_id, _mutate)

    # 7) 输出摘要（out 恒为绝对路径、正斜杠形式——与续跑载体里的
    #    路径同一做法，R1 §4）
    _emit({
        "ok": True,
        "task_id": task_id,
        "blocks": sorted(batch_ids),
        "stages": len(stages),
        "nodes": len(subgraph),
        "gates": _gate_commands(batch),
        "out": out_path.as_posix(),
    })
    return 0


def _merge_blocks(existing, batch):
    """按 id 把 batch 合并进 existing（同 id 替换、新 id 追加），返回
    新 list（不改动入参）。"""
    merged = list(existing)
    index_by_id = {}
    for index, node in enumerate(merged):
        node_id = node.get("id") if isinstance(node, dict) else None
        if isinstance(node_id, str) and node_id != "":
            index_by_id[node_id] = index
    for node in batch:
        node_id = node.get("id") if isinstance(node, dict) else None
        if node_id in index_by_id:
            merged[index_by_id[node_id]] = node
        else:
            index_by_id[node_id] = len(merged)
            merged.append(node)
    return merged


# ============================================================
# —— launch / validate / review / finish ——
# ============================================================

def _cmd_launch(args):
    """launch <task_id> <run_id> [--kind implement|fix]
    [--resumed-from <run_id>]：实施 run 记账（含写者守卫 acquire）。"""
    positions, flags, _multi = _parse_args(
        "launch", args,
        value_flags=("--kind", "--resumed-from", "--repo"),
        usage=messages.CLI_USAGE_LAUNCH)
    if len(positions) != 2:
        raise _UsageError(messages.CLI_USAGE_LAUNCH)
    task_id, run_id = positions
    repo = _resolve_repo(flags.get("--repo"))
    kind = flags.get("--kind") or "implement"
    resumed_from = flags.get("--resumed-from")
    from runtime import task
    st = task.record_launch(repo, task_id, run_id, kind=kind,
                            resumed_from=resumed_from)
    _emit({
        "task_id": task_id,
        "run_id": run_id,
        "kind": kind,
        "resumed_from": resumed_from,
        "workflow_runs": len(st.get("workflow_runs") or []),
    })
    return 0


def _cmd_validate(args):
    """validate <task_id> <passed|failed> [--summary <s>]
    [--commands <c>]...：任务级验证记录（--commands 可重复）。"""
    positions, flags, multi = _parse_args(
        "validate", args,
        value_flags=("--summary", "--commands", "--repo"),
        repeatable=("--commands",),
        usage=messages.CLI_USAGE_VALIDATE)
    if len(positions) != 2:
        raise _UsageError(messages.CLI_USAGE_VALIDATE)
    task_id, raw_status = positions
    repo = _resolve_repo(flags.get("--repo"))
    from runtime import task
    st = task.record_validation(
        repo, task_id, raw_status,
        summary=flags.get("--summary"),
        commands=multi.get("--commands"))
    _emit({"task_id": task_id, "validation": st.get("validation")})
    return 0


def _cmd_review(args):
    """review <task_id> <reviewer> <verdict> [--findings <s>]：任务级
    终审记录（max_fix_rounds 取自仓库配置）。

    verdict "pending"（终审进行中登记）不允许 --findings；修复轮上
    限停泊把 active 任务迁入 waiting_user——停泊且计时中的载体在挂
    时错误输出附带停计时器的 stop 指令（S1 §4）。"""
    positions, flags, _multi = _parse_args(
        "review", args,
        value_flags=("--findings", "--repo"),
        usage=messages.CLI_USAGE_REVIEW)
    if len(positions) != 3:
        raise _UsageError(messages.CLI_USAGE_REVIEW)
    task_id, reviewer, verdict = positions
    repo = _resolve_repo(flags.get("--repo"))
    # verdict "pending"（终审进行中登记）不允许 --findings（发现归最
    # 终裁决；S1 §4）
    if verdict == "pending" and flags.get("--findings") is not None:
        raise ValueError(messages.CLI_REVIEW_PENDING_FINDINGS)
    cfg = config.load_config(repo)
    from runtime import task
    # 上限停泊前的载体快照：wake_state == "armed" 时读取 carrier_id。
    # record_review 的上限停泊把 active 任务迁入 waiting_user——停泊
    # 发生且计时中的载体在挂时，错误输出附带停计时器的 stop 指令
    carrier_id = None
    was_active = False
    st_pre = state.load_state(repo, task_id)
    if isinstance(st_pre, dict):
        was_active = st_pre.get("status") == "active"
        block_pre = st_pre.get("resume")
        if isinstance(block_pre, dict) \
                and block_pre.get("wake_state") == "armed":
            carrier_id = block_pre.get("carrier_id")
    try:
        st = task.record_review(repo, task_id, reviewer, verdict,
                                findings=flags.get("--findings"),
                                max_fix_rounds=cfg["max_fix_rounds"])
    except ValueError as exc:
        # 停泊命中（active → waiting_user）且计时中的载体在挂 →
        # 错误输出附带 stop 指令（无计时中的载体不带 wake 键）
        st_post = state.load_state(repo, task_id)
        if (carrier_id is not None and was_active
                and isinstance(st_post, dict)
                and st_post.get("status") == "waiting_user"):
            _emit({"error": str(exc),
                   "wake": {"action": "stop", "carrier_id": carrier_id}})
            return 2
        raise
    _emit({"task_id": task_id, "review": st.get("review"),
           "fix_rounds": st.get("fix_rounds")})
    return 0


def _cmd_finish(args):
    """finish <task_id> <complete|fail|cancel> [--note <s>]：终态收尾
    （任务 resume.wake_state == "armed" 时输出 stop 指令）。

    complete 经 runtime.completion.evaluate 完成判定：只在完成检查全
    部通过时成功（allow → 就地完成任务；pass / block → 退出码 2、任
    务状态不变）；fail / cancel 不变。

    --note 为规格签名中的可选旗标；规格未定义其领域消费点（task 层
    的 complete / fail / cancel 不收 note），故接受但不再转发。"""
    positions, flags, _multi = _parse_args(
        "finish", args,
        value_flags=("--note", "--repo"),
        usage=messages.CLI_USAGE_FINISH)
    if len(positions) != 2:
        raise _UsageError(messages.CLI_USAGE_FINISH)
    task_id, raw_outcome = positions
    repo = _resolve_repo(flags.get("--repo"))
    from runtime import task

    def _wake_of(st):
        block = st.get("resume") if isinstance(st.get("resume"), dict) \
            else {}
        if block.get("wake_state") == "armed":
            return {"action": "stop", "carrier_id": block.get("carrier_id")}
        return {"action": "none"}

    if raw_outcome == "complete":
        # 完成判定（S1 §5）：allow = 任务已被判定模块就地完成；
        # pass / block → 退出码 2，任务状态不变
        from runtime import completion
        record = completion.evaluate(repo, task_id)
        if record.get("decision") != completion.DECISION_ALLOW:
            reason = record.get("reason")
            if not isinstance(reason, str) or reason == "":
                # pass 放行（实施中 / 终审进行中）没有 block 理由——
                # 从 detail 推导一条可操作的英文说明
                detail = record.get("detail") if isinstance(
                    record.get("detail"), dict) else {}
                if detail.get("review_pending"):
                    reason = (
                        "the final review is in flight (verdict"
                        " pending); wait for its result and record it"
                        " with `review %s <reviewer> <verdict>`"
                        % task_id)
                else:
                    reason = (
                        "the implementation run is in flight; wait for"
                        " it to report, then validate")
            raise ValueError(messages.CLI_FINISH_NOT_READY % reason)
        st = state.load_state(repo, task_id)
        _emit({"task_id": task_id, "status": st.get("status"),
               "wake": _wake_of(st)})
        return 0
    finishers = {
        "fail": task.fail,
        "cancel": task.cancel,
    }
    finisher = finishers.get(raw_outcome)
    if finisher is None:
        raise ValueError(messages.CLI_FINISH_OUTCOME_INVALID % (raw_outcome,))
    st = finisher(repo, task_id)
    _emit({"task_id": task_id, "status": st.get("status"),
           "wake": _wake_of(st)})
    return 0


# ============================================================
# —— status ——
# ============================================================

def _cmd_status(args):
    """status [<task_id>]：单任务详情或全量总览（全量总览直接取
    recovery.build_recovery_summary 的任务条目——含运行次数 / 验收
    与终审状态 / 续跑预算 / next_action，R1 §6——加 corrupt 清单 +
    写者守卫 + 合并配置）。"""
    positions, flags, _multi = _parse_args(
        "status", args, value_flags=("--repo",),
        usage=messages.CLI_USAGE_STATUS)
    if len(positions) > 1:
        raise _UsageError(messages.CLI_USAGE_STATUS)
    repo = _resolve_repo(flags.get("--repo"))
    from runtime import writer_guard
    if positions:
        task_id = positions[0]
        st = state.load_state(repo, task_id)
        if st is None:
            raise ValueError(messages.CLI_TASK_MISSING % (task_id, repo))
        effective_root = state.resolve_repository_root(st, repo)
        validation = st.get("validation") if isinstance(
            st.get("validation"), dict) else {}
        review = st.get("review") if isinstance(
            st.get("review"), dict) else {}
        _emit({
            "task_id": st.get("task_id"),
            "status": st.get("status"),
            "goal": st.get("goal"),
            "assure": st.get("assure"),
            "final_review": st.get("final_review"),
            "fix_rounds": st.get("fix_rounds"),
            "blocks": [node.get("id") for node in
                       (st.get("blocks") or [])
                       if isinstance(node, dict)],
            "workflow_runs": st.get("workflow_runs") or [],
            "validation": {"status": validation.get("status"),
                           "recorded_at": validation.get("recorded_at")},
            "review": {"verdict": review.get("verdict"),
                       "round": review.get("round")},
            "resume": st.get("resume"),
            "writer_guard": writer_guard.inspect(effective_root),
        })
        return 0
    # 全量总览：直接取 recovery.build_recovery_summary 的条目（含
    # runs / validation_status / review_verdict / resume / next_action
    # 等，R1 §6）；corrupt 取同一调用的 corrupt（只读，不再二次扫描）
    from runtime import recovery
    summary = recovery.build_recovery_summary(repo)
    try:
        cfg = config.load_config(repo)
    except config.ConfigError as exc:
        cfg = {"error": str(exc)}
    _emit({
        "tasks": summary["tasks"],
        "corrupt": summary["corrupt"],
        "writer_guard": writer_guard.inspect(repo),
        "config": cfg,
    })
    return 0


# ============================================================
# —— wake（四种互斥形态） ——
# ============================================================

def _cmd_wake(args):
    """wake <task_id> [--resume | --wait | --armed <id> --wake-at <iso>]：
    四种互斥形态——只读判定（无标志；不改动任务状态，但会刷新额度
    窗口缓存——resolve_window 写 .glm-conductor/quota-cache.json；
    已终结任务 rearm 为 none / terminal）/
    置 waiting_user（--wait；计时中的载体一并清理并输出 stop 指令，
    R1 §3）/ 统一继续入口（--resume；waiting_user 的「继续」不消耗
    自动预算、配置先于一切写盘，active 的 auto 任务预算用完时停泊进
    waiting_user 并给出停计时器的 stop 指令，R1 §1 / S1 §3）/ 武装
    回执登记（--armed + --wake-at）。"""
    positions, flags, _multi = _parse_args(
        "wake", args,
        value_flags=("--armed", "--wake-at", "--repo"),
        boolean_flags=("--resume", "--wait"),
        usage=messages.CLI_USAGE_WAKE)
    if len(positions) != 1:
        raise _UsageError(messages.CLI_USAGE_WAKE)
    task_id = positions[0]
    repo = _resolve_repo(flags.get("--repo"))
    from runtime import task

    armed = flags.get("--armed")
    wake_at = flags.get("--wake-at")
    if wake_at is not None and armed is None:
        raise ValueError(messages.CLI_WAKE_AT_REQUIRES_ARMED)
    if armed is not None and wake_at is None:
        raise ValueError(messages.CLI_WAKE_ARMED_REQUIRES_WAKE_AT)
    given = [name for name in ("--resume", "--wait") if flags.get(name)]
    if armed is not None:
        given.append("--armed")
    if len(given) > 1:
        raise ValueError(messages.CLI_WAKE_FLAGS_EXCLUSIVE)

    # 形态 4：--armed <carrier_id> --wake-at <iso>（武装回执登记）
    if armed is not None:
        st = task.arm_wake(repo, task_id, armed, wake_at)
        _emit({"task_id": task_id, "resume": st.get("resume")})
        return 0

    # 形态 2：--wait（置 waiting_user；已是 waiting_user 幂等成功）。
    # 调用前读取计时中的载体 id（wake_state == "armed" 时）：输出 stop
    # 指令；盘上清理由 task.set_status 的事务内完成（R1 §3）
    if flags.get("--wait"):
        st = state.load_state(repo, task_id)
        block = st.get("resume") if isinstance(st, dict) else {}
        carrier_id = None
        if block.get("wake_state") == "armed":
            carrier_id = block.get("carrier_id")
        st = task.set_status(repo, task_id, "waiting_user")
        if carrier_id is not None:
            wake = {"action": "stop", "carrier_id": carrier_id}
        else:
            wake = {"action": "none"}
        _emit({"task_id": task_id, "status": st.get("status"),
               "wake": wake})
        return 0

    # 形态 3：--resume（「继续」的统一入口；R1 §1）
    if flags.get("--resume"):
        st = state.load_state(repo, task_id)
        if st is None:
            raise ValueError(messages.CLI_TASK_MISSING % (task_id, repo))
        status = st.get("status")
        if status in state.TERMINAL_STATUSES:
            raise ValueError(
                messages.CLI_WAKE_RESUME_TERMINAL % (task_id, status))
        # 1) 配置先于一切写盘（ConfigError → 退出码 2 且零落盘）
        cfg = config.load_config(repo)
        block = st.get("resume") if isinstance(
            st.get("resume"), dict) else {}
        mode = block.get("mode")
        count = block.get("count", 0)
        mx = block.get("max", 0)
        if status == "waiting_user":
            # 2) 用户的「继续」不消耗自动预算：只转回 active，不计数
            st = task.set_status(repo, task_id, "active")
        elif mode == "auto" and count >= mx:
            # 3) active 的 auto 任务预算用完 ≠ 已停下等用户：停泊进
            #    waiting_user（task.set_status 事务内清掉计时中的载
            #    体）；停泊前 wake_state == "armed" → 附带停计时器的
            #    stop 指令；本分支不调用 arm_instruction（S1 §3）
            carrier_id = None
            if block.get("wake_state") == "armed":
                carrier_id = block.get("carrier_id")
            st = task.set_status(repo, task_id, "waiting_user")
            payload = {
                "task_id": task_id,
                "action": "budget_exhausted",
                "status": st.get("status"),
                "count": count,
                "max": mx,
                "rearm": {"action": "none", "reason": "budget_exhausted"},
            }
            if carrier_id is not None:
                payload["wake"] = {
                    "action": "stop", "carrier_id": carrier_id}
            _emit(payload)
            return 0
        elif mode == "auto" and count < mx:
            # 3) 唤醒回合里的自动续跑才计数
            st = task.record_wake_resumed(repo, task_id)
            block = st.get("resume") if isinstance(
                st.get("resume"), dict) else {}
        # 再武装决策（auto 且预算有剩 → 下一条后台睡眠指令；否则
        # none / manual 或 none / budget_exhausted，R1 §1 目标 2/3）
        from runtime.quota import resolver
        now = datetime.now(timezone.utc)
        reset_at = resolver.resolve_window(repo)["reset_at"]
        rearm = resume.arm_instruction(
            task_id, st.get("goal"), st.get("status"), block,
            _carrier_posix(_repo_absolute(repo)),
            _carrier_posix(pathlib.Path(__file__).resolve()),
            now=now, reset_at=reset_at,
            grace_minutes=cfg["wake_grace_minutes"],
            peak=cfg)
        _emit({
            "task_id": task_id,
            "action": "resume",
            "count": block.get("count"),
            "max": block.get("max"),
            "status": st.get("status"),
            "rearm": rearm,
        })
        return 0

    # 形态 1：无标志（只读判定：不改动任务状态；会刷新额度窗口缓存
    # ——它调用 resolve_window，后者会写 .glm-conductor/quota-cache.
    # json）。rearm 键供应用重启后丢失后台睡眠的新会话重新武装载体：
    # decide 判为 resume_candidate 时是 arm_instruction 的结果
    # （reset_at 经 resolve_window 获取，其余参数同 --resume）；
    # waiting_user 任务不给计时器（v3.1 q1 §2），已终结任务给
    # none / terminal，其余情况输出 none / manual 或
    # none / budget_exhausted。
    st = state.load_state(repo, task_id)
    if st is None:
        raise ValueError(messages.CLI_TASK_MISSING % (task_id, repo))
    action = resume.decide(st.get("status"), st.get("resume"))
    block = st.get("resume") if isinstance(st.get("resume"), dict) else {}
    mode = block.get("mode")
    if action == resume.ACTION_RESUME_CANDIDATE:
        cfg = config.load_config(repo)
        from runtime.quota import resolver
        now = datetime.now(timezone.utc)
        reset_at = resolver.resolve_window(repo)["reset_at"]
        rearm = resume.arm_instruction(
            task_id, st.get("goal"), st.get("status"), block,
            _carrier_posix(_repo_absolute(repo)),
            _carrier_posix(pathlib.Path(__file__).resolve()),
            now=now, reset_at=reset_at,
            grace_minutes=cfg["wake_grace_minutes"],
            peak=cfg)
    else:
        rearm = {"action": "none",
                 "reason": ("waiting_user"
                            if action == resume.ACTION_WAITING_USER
                            else ("terminal"
                                  if action == resume.ACTION_NOOP
                                  and st.get("status")
                                  in state.TERMINAL_STATUSES
                                  else ("manual" if mode != "auto"
                                        else "budget_exhausted")))}
    _emit({
        "task_id": task_id,
        "action": action,
        "status": st.get("status"),
        "resume": st.get("resume"),
        "rearm": rearm,
    })
    return 0


# ============================================================
# —— config ——
# ============================================================

def _read_config_file_object(path):
    """读取目标配置文件现有内容 → dict | None（不存在 / 空文件 →
    None）。JSON 损坏 / 顶层非 JSON 对象 → ValueError（退出码 2，
    绝不覆盖损坏文件）。"""
    try:
        with open(str(path), "r", encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(
            messages.CLI_CONFIG_FILE_CORRUPT % (path, exc)) from exc
    if not text.strip():
        return None
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ValueError(
            messages.CLI_CONFIG_FILE_CORRUPT % (path, exc)) from exc
    if not isinstance(data, dict):
        raise ValueError(
            messages.CLI_CONFIG_FILE_CORRUPT
            % (path, "top level must be a JSON object"))
    return data


def _write_config_file(path, payload):
    """以 2 空格缩进、ensure_ascii=False、末尾换行写入配置文件（目录
    不存在则创建；先写临时文件再 os.replace）。"""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp = path.with_name("%s.tmp-%d" % (path.name, os.getpid()))
    with open(str(tmp), "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(str(tmp), str(path))


def _cmd_config(args):
    """config <get|set|list> [参数] [--user]：读写配置文件，让主会话
    能用一条命令按用户的话改默认值。--user 作用于用户级配置文件，
    否则作用于项目级 <repo>/.glm-conductor/config.json。"""
    positions, flags, _multi = _parse_args(
        "config", args, value_flags=("--repo",),
        boolean_flags=("--user",),
        usage=messages.CLI_USAGE_CONFIG)
    if not positions:
        raise _UsageError(messages.CLI_USAGE_CONFIG)
    subcommand = positions[0]
    repo = _resolve_repo(flags.get("--repo"))
    if flags.get("--user"):
        path = config.user_config_path()
        scope = "user"
    else:
        path = config.project_config_path(repo)
        scope = "project"

    if subcommand == "list":
        if len(positions) != 1:
            raise _UsageError(messages.CLI_USAGE_CONFIG)
        cfg = config.load_config(repo)
        _emit({
            "scope": scope,
            "path": str(path),
            "config": cfg,
            "file": _read_config_file_object(path),
        })
        return 0

    if subcommand == "get":
        if len(positions) != 2:
            raise _UsageError(messages.CLI_USAGE_CONFIG_GET)
        key = positions[1]
        if key not in config.EDITABLE_KEYS:
            raise ValueError(
                messages.CLI_CONFIG_KEY_NOT_EDITABLE
                % (key, ", ".join(config.EDITABLE_KEYS)))
        cfg = config.load_config(repo)
        _emit({"scope": scope, "path": str(path), "key": key,
               "value": cfg.get(key)})
        return 0

    if subcommand == "set":
        if len(positions) != 3:
            raise _UsageError(messages.CLI_USAGE_CONFIG_SET)
        key, raw_value = positions[1], positions[2]
        if key not in config.EDITABLE_KEYS:
            raise ValueError(
                messages.CLI_CONFIG_KEY_NOT_EDITABLE
                % (key, ", ".join(config.EDITABLE_KEYS)))
        # value 先按 JSON 解析（3 / true / "all" 得到对应类型），
        # 不是合法 JSON 时按原始字符串处理
        try:
            value = json.loads(raw_value)
        except ValueError:
            value = raw_value
        content = _read_config_file_object(path)
        file_payload = dict(content) if content is not None else {}
        merged = dict(config.DEFAULTS)
        merged.update(file_payload)
        merged[key] = value
        problems = config.validate_config(merged)
        if problems:
            raise ValueError(
                messages.CLI_CONFIG_SET_INVALID % "; ".join(problems))
        file_payload[key] = value
        _write_config_file(path, file_payload)
        cfg = config.load_config(repo)
        _emit({"scope": scope, "path": str(path), "key": key,
               "value": value, "config": cfg})
        return 0

    raise _UsageError(messages.CLI_USAGE_CONFIG)


# ============================================================
# —— doctor ——
# ============================================================

def _collect_agent_overrides():
    """读取宿主 agent 状态文件的模型覆盖条目（doctor 的 agent_overrides）。

    路径取环境变量 AGENTS_STATE_ENV（ZCODE_AGENTS_STATE），缺省
    ~/.zcode/v2/agents-state.json；文件不存在 / 不可解析 / 形状不符 →
    空列表（fail-open）。取 pluginAgentModelSelectionOverrides 中键含
    glm-conductor 的条目：agent 名（键的最后一段）、model
    （providerId/modelId）、reasoning_level、stale（agents/ 目录下
    不存在同名 .md 时为 true）。"""
    raw = os.environ.get(AGENTS_STATE_ENV)
    if raw:
        path = pathlib.Path(raw)
    else:
        path = pathlib.Path("~/.zcode/v2/agents-state.json").expanduser()
    if not path.is_file():
        return []
    try:
        with open(str(path), "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError):
        return []
    overrides = document.get("pluginAgentModelSelectionOverrides")
    if not isinstance(overrides, dict):
        return []
    agents_dir = PLUGIN_ROOT / "agents"
    entries = []
    for key, selection in overrides.items():
        if "glm-conductor" not in key or not isinstance(selection, dict):
            continue
        agent = str(key).split(":")[-1]
        options = selection.get("options")
        options = options if isinstance(options, dict) else {}
        provider = selection.get("providerId")
        model_id = selection.get("modelId")
        model = ("%s/%s" % (provider, model_id)
                 if isinstance(provider, str) and provider != ""
                 and isinstance(model_id, str) and model_id != ""
                 else None)
        entries.append({
            "agent": agent,
            "model": model,
            "reasoning_level": options.get("reasoningLevel"),
            "stale": not (agents_dir / ("%s.md" % agent)).is_file(),
        })
    return entries


def _cmd_doctor(args):
    """doctor：不改动任务状态；会刷新额度窗口缓存
    （.glm-conductor/quota-cache.json）（自身成功时恒退出 0；任一检
    查 fail → 顶层 "ok": false）。"""
    positions, flags, _multi = _parse_args(
        "doctor", args, value_flags=("--repo",),
        usage=messages.CLI_USAGE_DOCTOR)
    if positions:
        raise _UsageError(messages.CLI_USAGE_DOCTOR)
    repo = _resolve_repo(flags.get("--repo"))
    from runtime import writer_guard
    checks = []

    def _check(name, status, detail):
        checks.append({"name": name, "status": status, "detail": detail})

    # python：sys.version_info 的主次版本（仓库下限 3.7）
    major = sys.version_info.major
    minor = sys.version_info.minor
    if (major, minor) >= (3, 7):
        _check("python", "ok", "Python %d.%d" % (major, minor))
    else:
        _check("python", "fail",
               "Python %d.%d (this plugin requires Python 3.7+)"
               % (major, minor))

    # plugin_root：路径存在且含 runtime/cli.py
    cli_file = PLUGIN_ROOT / "runtime" / "cli.py"
    if PLUGIN_ROOT.is_dir() and cli_file.is_file():
        _check("plugin_root", "ok", str(PLUGIN_ROOT))
    else:
        _check("plugin_root", "fail",
               "%s does not exist or has no runtime/cli.py"
               % PLUGIN_ROOT)

    # hooks_manifest：恰有三事件，每个 process 钩子的脚本文件存在
    manifest_path = PLUGIN_ROOT / "hooks" / "hooks.json"
    manifest = None
    try:
        with open(str(manifest_path), "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, ValueError) as exc:
        _check("hooks_manifest", "fail",
               "cannot read %s: %s" % (manifest_path, exc))
    if manifest is not None:
        problems = []
        hooks_section = (manifest.get("hooks")
                         if isinstance(manifest, dict) else None)
        if (not isinstance(hooks_section, dict)
                or sorted(hooks_section)
                != ["PermissionRequest", "SessionStart", "Stop"]):
            problems.append(
                "expected exactly the events (PermissionRequest,"
                " SessionStart, Stop)")
        else:
            for event_name in sorted(hooks_section):
                entries = hooks_section[event_name]
                if not isinstance(entries, list):
                    problems.append(
                        "%s: entries must be an array" % event_name)
                    continue
                for entry in entries:
                    if not isinstance(entry, dict):
                        problems.append(
                            "%s: entry must be a JSON object"
                            % event_name)
                        continue
                    for hook in (entry.get("hooks") or []):
                        if (not isinstance(hook, dict)
                                or hook.get("type") != "process"):
                            continue
                        script_args = [
                            arg for arg in (hook.get("args") or [])
                            if isinstance(arg, str)
                            and arg.endswith(".py")]
                        if len(script_args) != 1:
                            problems.append(
                                "%s: cannot identify the process"
                                " script file" % event_name)
                            continue
                        script = script_args[0].replace(
                            "${ZCODE_PLUGIN_ROOT}", str(PLUGIN_ROOT))
                        if not pathlib.Path(script).is_file():
                            problems.append(
                                "%s: process script missing: %s"
                                % (event_name, script))
        if problems:
            _check("hooks_manifest", "fail", "; ".join(problems))
        else:
            _check("hooks_manifest", "ok",
                   "SessionStart, Stop, PermissionRequest"
                   " (all process scripts present)")

    # config + auto_approve（config 失败时 auto_approve 降级为 warn）
    try:
        cfg = config.load_config(repo)
    except config.ConfigError as exc:
        _check("config", "fail", str(exc))
        _check("auto_approve", "warn", "unavailable: %s" % exc)
        cfg = None
    else:
        _check("config", "ok",
               "merged config loaded (user + project layers)")
        _check("auto_approve", "ok",
               str(cfg.get("auto_approve_workflow")))

    # ledger：非终态任务数与 corrupt 数（corrupt 非 0 → warn）
    discovery = state.discover_tasks(repo)
    corrupt = len(discovery["corrupt"])
    _check("ledger", "warn" if corrupt else "ok",
           "%d non-terminal task(s); %d corrupt ledger(s)"
           % (len(discovery["active"]), corrupt))

    # writer_guard：当前持有者或 null（信息性检查）
    holder = writer_guard.inspect(repo)
    if holder is None:
        _check("writer_guard", "ok", "no writer guard held")
    else:
        _check("writer_guard", "ok",
               "held by task %s (workflow_run_id %r)"
               % (holder.get("task_id"),
                  holder.get("workflow_run_id")))

    # quota：resolve_window 结果原样放入顶层 "quota"（信息性检查）；
    # skip_peak_hours 为真且当前时刻落在高峰窗口内时，detail 末尾追
    # 加高峰提示（v3.1 q1 §1.3；结束时刻按 UTC+8 显示）
    from runtime.quota import resolver
    window = resolver.resolve_window(repo)
    if window.get("status") in (None, "UNKNOWN"):
        quota_status = "warn"
        quota_detail = ("quota window status %r (source %r)"
                        % (window.get("status"), window.get("source")))
    else:
        quota_status = "ok"
        quota_detail = ("quota window status %r (remaining_percent %r)"
                        % (window.get("status"),
                           window.get("remaining_percent")))
    if cfg is not None and cfg.get("skip_peak_hours"):
        peak_end = resume.peak_end(
            _utc_now(), cfg.get("peak_days"), cfg.get("peak_windows"))
        if peak_end is not None:
            quota_detail += ("; peak hours until %s (UTC+8), automatic"
                             " resumes wait" % peak_end.strftime("%H:%M"))
    _check("quota", quota_status, quota_detail)

    # agent_overrides + 条件性 reviewer_override warn
    overrides = _collect_agent_overrides()
    _check("agent_overrides", "ok",
           "%d override(s) read from the host agents state file"
           % len(overrides))
    if any(entry.get("agent") == "glm-reviewer" for entry in overrides):
        _check("reviewer_override", "warn",
               "glm-reviewer has a host model override; it should"
               " follow the main session's model")

    ok = all(entry["status"] != "fail" for entry in checks)
    _emit({"ok": ok, "checks": checks, "quota": window,
           "agent_overrides": overrides})
    return 0


# ============================================================
# —— 分发与入口 ——
# ============================================================

_HANDLERS = {
    "compile": _cmd_compile,
    "config": _cmd_config,
    "doctor": _cmd_doctor,
    "finish": _cmd_finish,
    "launch": _cmd_launch,
    "review": _cmd_review,
    "start": _cmd_start,
    "status": _cmd_status,
    "validate": _cmd_validate,
    "wake": _cmd_wake,
}


def _dispatch(args):
    """按 COMMANDS 分发（未知命令 / 无参数：stderr 打印用法文本，
    stdout 仍为单行 JSON 错误对象，退出码 2）。"""
    if not args:
        sys.stderr.write(messages.CLI_USAGE + "\n")
        raise _UsageError(messages.CLI_USAGE_MISSING_COMMAND)
    command = args[0]
    if command not in COMMANDS:
        sys.stderr.write(messages.CLI_USAGE + "\n")
        raise _UsageError(messages.CLI_USAGE_UNKNOWN_COMMAND % command)
    return _HANDLERS[command](args[1:])


def main(argv=None) -> int:
    """CLI 入口：返回退出码（0 成功 / 2 请求被拒绝 / 1 意外错误）。

    argv 缺省取 sys.argv[1:]；测试可直接传列表调用。异常映射：
      - ValueError（用法错误 / 参数取值非法 / 任务不存在 / 领域层
        ValueError，含 ConfigError）→ 2，stdout
        {"error": "<英文消息>"}；
      - 其余意外异常（I/O 故障 / 缺陷）→ 1，stdout
        {"error": "<异常类型>: <消息>"}。
    """
    args = list(sys.argv[1:]) if argv is None else list(argv)
    try:
        return _dispatch(args)
    except ValueError as exc:  # 用法 / 参数值 / 领域层拒绝（含 ConfigError）
        _emit({"error": str(exc)})
        return 2
    except Exception as exc:  # 意外兜底（I/O 故障 / 缺陷）
        _emit({"error": messages.CLI_UNEXPECTED_ERROR
               % (type(exc).__name__, exc)})
        return 1


if __name__ == "__main__":
    sys.exit(main())
