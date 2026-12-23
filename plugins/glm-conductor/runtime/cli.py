#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3.2 运行层 CLI（合同 2.5：13 个动词命令的薄壳操作面）。

职责：
    以单行 JSON stdout 的手写参数解析薄壳提供 13 个动词命令：
    start / compile / reserve / launch / result / validate / review /
    finish / status / wake / config / doctor / handoff。校验与变换全
    部在领域层（runtime.config / runtime.resume / runtime.state /
    runtime.task / runtime.workflow.compiler / runtime.writer_guard /
    runtime.completion / runtime.recovery / runtime.delivery /
    runtime.roles / runtime.worktree / runtime.handoff /
    runtime.quota.resolver），本模块只做参数解析、调用领域层、输出单
    行 JSON、退出码映射；任务要冻结的 policy 在这里从
    config.load_config_with_sources 的结果构造（effective_policy），
    roles 由 runtime.roles.resolve_roles 构造（工作区级 agent 文件 /
    宿主覆盖 / 插件 frontmatter 三处观察），handoff 的构建与渲染在
    runtime.handoff（本模块只读状态、现场观测、journal 规格引用后
    调用），status / handoff 的总览呈现仍在本模块。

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
    仅 Python 3 标准库（copy / datetime / json / os / pathlib / re /
    subprocess / sys / uuid）
    + runtime.config / runtime.messages / runtime.resume / runtime.state
    + 各命令函数体内按需 runtime.task / runtime.delivery /
      runtime.recovery / runtime.writer_guard / runtime.completion /
      runtime.continuity / runtime.timer_probe /
      runtime.workflow.compiler / runtime.ownership /
      runtime.quota.resolver；零第三方依赖，3.7 兼容语法。
"""

import copy
import json
import os
import pathlib
import re
import subprocess
import sys
import uuid
from datetime import datetime, timezone

# 接线插件根以复用 runtime（CLI 脚本与 runtime/ 同插件）
PLUGIN_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from runtime import config, messages, resume, state  # noqa: E402

# v3.2 十三个动词命令（按字母序；分发逻辑以本常量为准）
COMMANDS = ("compile", "config", "doctor", "finish", "handoff", "launch",
            "reserve", "result", "review", "start", "status", "validate",
            "wake")

# doctor / start 读取宿主 agent 状态文件与工作区级 agent 目录的环境变量名
AGENTS_STATE_ENV = "ZCODE_AGENTS_STATE"
WORKSPACE_AGENTS_ENV = "ZCODE_WORKSPACE_AGENTS"

# 验收未通过的块结果词汇（blockers 的失败块口径；state.BLOCK_RESULT_
# STATUSES 里的 complete 与 not_applicable 不算失败）
_BLOCKING_BLOCK_STATUSES = ("failed", "partial", "blocked",
                            "skipped_dependency")


class _UsageError(ValueError):
    """用法 / 命令 / 参数取值错误——请求拒绝类，退出码 2。"""


# 接受任务 id 的命令 → 该命令的用法文本（_require_task_id 拒绝坏任
# 务 id 时把用法文本拼在错误消息后）。十一个键：十个命令（finish /
# handoff / launch / reserve / result / review / start / status /
# validate / wake）以位置参数带任务 id；compile 的任务 id 走 --task
# 旗标，也在 _cmd_compile 入口用 _require_task_id 闸
_TASK_ID_COMMAND_USAGE = {
    "compile": messages.CLI_USAGE_COMPILE,
    "finish": messages.CLI_USAGE_FINISH,
    "handoff": messages.CLI_USAGE_HANDOFF,
    "launch": messages.CLI_USAGE_LAUNCH,
    "reserve": messages.CLI_USAGE_RESERVE,
    "result": messages.CLI_USAGE_RESULT,
    "review": messages.CLI_USAGE_REVIEW,
    "start": messages.CLI_USAGE_START,
    "status": messages.CLI_USAGE_STATUS,
    "validate": messages.CLI_USAGE_VALIDATE,
    "wake": messages.CLI_USAGE_WAKE,
}


def _require_task_id(command, task_id):
    """命令入口的 task_id 闸（M8 的 CLI 半边）：task_id 必须是字母 /
    数字 / 连字符（state._TASK_ID_RE 同款口径，经
    state.is_valid_task_id 判定）——`../x`、`a/b`、空串、`a b` 这类
    会构造出穿越 / 拆裂账本路径的值，在该命令触碰账本之前按用法错误
    拒绝（退出码 2）。错误消息点名命令与原值（截断 80 字符），后拼
    该命令的用法文本；合法任务 id 不受任何影响。"""
    if not state.is_valid_task_id(task_id):
        raise _UsageError(
            messages.CLI_TASK_ID_INVALID % (command, task_id)
            + _TASK_ID_COMMAND_USAGE.get(command, ""))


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
    """当前 UTC 时刻（doctor / start / wake 的可注入时钟锚点；测试
    monkeypatch 本函数即可固定 CLI 看到的当前时刻）。"""
    return datetime.now(timezone.utc)


def _parse_args(command, args, value_flags=(), boolean_flags=(),
                repeatable=(), usage=""):
    """手写旗标解析（v3 薄壳统一入口；沿用现有手写风格，不引入 argparse）。

    返回 (positions, flags, multi) 三元组：
      - positions：按出现顺序收集的裸位置参数；
      - flags：值旗标 → 字符串值（重复给值 → 最后一次生效）；
      - multi：repeatable 值旗标 → 全部取值的 list（按出现顺序）。
    非 repeatable 旗标出现超过一次 → 用法错误；未知旗标 → 用法错误；
    值旗标缺取值 → 用法错误。旗标可出现在任意位置；单独的 -- 终结
    旗标区（其后所有词法一律按位置参数收集，-- 本身绝不返回）；作
    为值旗标取值的 -- 先被该旗标消费，到不了终结分支。
    """
    positions = []
    flags = {}
    multi = {}
    seen = {}
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            positions.extend(args[index + 1:])
            break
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


def _parse_batch(raw, command):
    """--batch <k> 解析：正整数字面量 → int；否则用法错误（退出码 2）。"""
    try:
        number = int(raw)
    except (TypeError, ValueError):
        raise _UsageError(
            messages.CLI_USAGE_BATCH_INVALID % (command, raw))
    if number < 1:
        raise _UsageError(
            messages.CLI_USAGE_BATCH_INVALID % (command, raw))
    return number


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
    自包含（文件级整图校验保持不变），而 compile 的增量合并不做
    文件级缺失引用检查（整图校验归合并后任务的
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


# 规格引用闸：节点 objective 里 .glm-conductor/specs/...
# 引用的识别正则——空白与引号 / 逗号 / 分号 / 括号等定界符不算路径
# 的一部分
_SPEC_REFERENCE_RE = re.compile(r"\.glm-conductor/specs/[^\s\"'`,;)\]]+")


def _ensure_spec_references(nodes, repo):
    """规格引用闸（start / compile 共用）：节点 objective 里的每个
    .glm-conductor/specs/... 引用必须指向真实存在的文件。

    逐节点用 _SPEC_REFERENCE_RE 找出全部引用；绝对路径原样，相对路径
    相对 repo 解析（正斜杠形式）。任一路径不存在 →
    ValueError(messages.CLI_SPEC_REFERENCE_MISSING % (node_id, path))
    （请求被拒绝，退出码 2），消息点名节点 id 与路径，并提示先写规格
    文件或把 objective 里的路径改成与实际文件一致。objective 不含这
    类引用的节点不受影响。"""
    for node in nodes:
        if not isinstance(node, dict):
            continue
        objective = node.get("objective")
        if not isinstance(objective, str):
            continue
        for match in _SPEC_REFERENCE_RE.finditer(objective):
            raw = match.group(0)
            if os.path.isabs(raw):
                resolved = raw
            else:
                resolved = str(pathlib.Path(repo) / raw)
            if not os.path.isfile(resolved):
                raise ValueError(
                    messages.CLI_SPEC_REFERENCE_MISSING
                    % (node.get("id"), pathlib.Path(resolved).as_posix()))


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
    按块 id 升序；dedup=True 时去重（start 的任务面口径）。没有门 →
    空列表。"""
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


# ============================================================
# —— 冻结 policy / roles 构造（start 的启动面助手） ——
# ============================================================

def effective_policy(config_result, overrides):
    """从 load_config_with_sources 的结果构造任务要冻结的 policy。

    恰为 state.POLICY_KEYS 的十四键加 sources；overrides（start 的
    命令行覆盖）经 config.merge_options 生效后，非 None 覆盖对应的
    键来源记 "task"，其余取配置层的来源表。
    """
    merged = config.merge_options(config_result["config"], overrides)
    sources = {}
    for key in state.POLICY_KEYS:
        if key in overrides and overrides[key] is not None:
            sources[key] = "task"
        else:
            sources[key] = config_result["sources"][key]
    policy = {}
    for key in state.POLICY_KEYS:
        policy[key] = merged[key]
    policy["sources"] = sources
    return policy


def _agents_state_path():
    """宿主 agent 状态文件路径（env ZCODE_AGENTS_STATE 覆盖 → 默认路径）；
    doctor 与 start 的角色观察共用同一解析。"""
    raw = os.environ.get(AGENTS_STATE_ENV)
    if raw:
        return raw
    return str(pathlib.Path("~/.zcode/v2/agents-state.json").expanduser())


def _workspace_agents_dir(effective_root):
    """工作区级 agent 文件目录（env ZCODE_WORKSPACE_AGENTS 覆盖 →
    <仓库根>/.zcode/agents）；start 的角色观察用它。"""
    raw = os.environ.get(WORKSPACE_AGENTS_ENV)
    if raw:
        return raw
    return str(pathlib.Path(effective_root) / ".zcode" / "agents")


def _plugin_agents_dir():
    """插件自身 agents 目录（start 角色观察的 frontmatter 来源）。"""
    return str(PLUGIN_ROOT / "agents")


def _role_conflict_paths(observation_root):
    """role_conflicts 的三个观察路径——start / status / doctor / handoff
    共用同一套（插件 agents 目录、宿主 agent 状态文件、工作区级 agent
    目录）；M15：四处传参不一是缺陷，观察路径必须一致。"""
    return {"agents_dir": _plugin_agents_dir(),
            "host_state_path": _agents_state_path(),
            "workspace_agents_dir": _workspace_agents_dir(observation_root)}


def _role_observation_root(repo):
    """start 观察角色定义所在的仓库根：账本所在仓库的规范根（与
    _cmd_start 的 effective_root 同一解析）。status / doctor / handoff
    重新观察时用同一个根——绑定到 worktree 的任务，其 repository.root
    是 worktree，而 start 是从账本仓库的 .zcode/agents 观察的。"""
    from runtime import writer_guard
    return writer_guard.canonical_root(repo)


# validate 的 --commands 退出码前缀：可选一个前导负号的 ASCII 十进
# 制整数（isdigit 接受 Unicode 上标数字且 int("²") 会炸；负号原来
# 不被识别——两者都是 L14 的缺陷）
_EXIT_CODE_RE = re.compile(r"-?[0-9]+")


def _parse_checks(values):
    """validate 的 --commands 解析：每个值形如 "<exit_code> <command>"
    （开头的整数与一个空格之后是命令本身；整数必须写成 ASCII 数字、
    可带一个前导负号——`-?[0-9]+` 之外的任何前缀词法就是命令本身，
    不再接受 Unicode 数字）。没有开头整数时 exit_code 为 None、整段
    都是命令。空命令 → ValueError（退出码 2）。返回的每项恰含
    command / exit_code / note（note 恒 None）。"""
    checks = []
    for raw in values or []:
        if not isinstance(raw, str) or raw.strip() == "":
            raise ValueError(messages.CLI_VALIDATE_EMPTY_COMMAND)
        first, sep, rest = raw.partition(" ")
        if sep and _EXIT_CODE_RE.fullmatch(first):
            exit_code = int(first)
            command = rest
        else:
            exit_code = None
            command = raw
        if not command.strip():
            raise ValueError(messages.CLI_VALIDATE_EMPTY_COMMAND)
        checks.append({"command": command, "exit_code": exit_code,
                       "note": None})
    return checks


def _compact_delivery(delivery):
    """交付身份的 CLI 呈现形态：{"head", "branch", "observed_at",
    "facts": <条数>}（输出里不展开 Git 事实清单）；非 dict 原样
    （None）返回。"""
    if not isinstance(delivery, dict):
        return None
    return {
        "head": delivery.get("head"),
        "branch": delivery.get("branch"),
        "observed_at": delivery.get("observed_at"),
        "facts": len(delivery.get("facts") or []),
    }


def _compact_validation(block):
    """验收块的 CLI 呈现形态：原键保留，delivery 换成紧凑形态；
    None 原样返回。"""
    if not isinstance(block, dict):
        return None
    view = dict(block)
    view["delivery"] = _compact_delivery(view.get("delivery"))
    return view


def _compact_review(block):
    """终审块的 CLI 呈现形态：原键保留，delivery 换成紧凑形态；
    None 原样返回。"""
    if not isinstance(block, dict):
        return None
    view = dict(block)
    view["delivery"] = _compact_delivery(view.get("delivery"))
    return view


def _compact_repository(repository):
    """repository 的 CLI 呈现形态：去掉 dirty_at_start 清单，另加
    dirty_at_start_count。"""
    view = dict(repository) if isinstance(repository, dict) else {}
    dirty = view.pop("dirty_at_start", None)
    if not isinstance(dirty, list):
        dirty = []
    view["dirty_at_start_count"] = len(dirty)
    return view


def _ledger_needs_migration(st):
    """盘上可载入 dict 是否为 pre-3.2 旧账本（schema 键缺失或 != 3；
    bool 不算整数）。"""
    if not isinstance(st, dict):
        return False
    schema = st.get("schema")
    if isinstance(schema, bool) or not isinstance(schema, int):
        return True
    return schema != state.SCHEMA_VERSION


def task_block_results(st):
    """task.block_results 的取值入口（块结果的单一出处在任务层；函数
    体 import 接线 runtime.task，与 recovery_next_action 同款风格）。"""
    from runtime import task
    return task.block_results(st)


def blockers(st):
    """当前阻塞的英文短语清单（来源限于状态里的事实；没有则为空）。

    覆盖：在途批次（run 未终结，unknown 也算在途）、提交结果未知、
    已预约未提交、失败的块（failed / partial / blocked /
    skipped_dependency，点名块 id）、验收未通过或未覆盖新批次、终审
    fix-first / rethink / 被中断、取消待确认。
    """
    if not isinstance(st, dict):
        return []
    phrases = []
    batches = []
    raw_batches = st.get("batches")
    if isinstance(raw_batches, list):
        batches = [item for item in raw_batches if isinstance(item, dict)]
    for batch in batches:
        run = batch.get("run")
        run = run if isinstance(run, dict) else None
        number = batch.get("batch")
        if run is not None and run.get("state") \
                not in state.TERMINAL_RUN_STATES:
            phrases.append("batch %s has a run in flight (state %s)"
                           % (number, run.get("state")))
        if batch.get("submit") == "unknown":
            phrases.append("batch %s submission outcome is unknown"
                           % number)
        if batch.get("reservation") == "reserved" and run is None:
            phrases.append("batch %s is reserved but not submitted"
                           % number)
    for item in task_block_results(st):
        if item["status"] in _BLOCKING_BLOCK_STATUSES:
            phrases.append("block %s reported %s"
                           % (item["id"], item["status"]))
    validation = st.get("validation")
    validation = validation if isinstance(validation, dict) else None
    if validation is None or validation.get("status") != "passed":
        phrases.append("validation has not passed")
    else:
        recorded = validation.get("batches")
        validated = set()
        if isinstance(recorded, list):
            for item in recorded:
                if isinstance(item, int) and not isinstance(item, bool):
                    validated.add(item)
        uncovered = []
        for batch in batches:
            if batch.get("run") is not None \
                    and batch.get("batch") not in validated \
                    and batch.get("batch") not in uncovered:
                uncovered.append(batch.get("batch"))
        if uncovered:
            phrases.append("validation does not cover batch(es) %s"
                           % ", ".join(str(n) for n in uncovered))
    review = st.get("review")
    review = review if isinstance(review, dict) else None
    if review is not None:
        verdict = review.get("verdict")
        dispatch = review.get("dispatch")
        dispatch = dispatch if isinstance(dispatch, dict) else {}
        if verdict == "fix-first":
            phrases.append("final review returned fix-first")
        elif verdict == "rethink":
            phrases.append("final review returned rethink")
        elif verdict == "pending" \
                and dispatch.get("state") == "interrupted":
            phrases.append("final review dispatch was interrupted")
    cancel = st.get("cancel")
    if isinstance(cancel, dict) \
            and cancel.get("requested_at") is not None \
            and cancel.get("confirmed_at") is None:
        phrases.append("cancellation requested but not confirmed")
    return phrases


# ============================================================
# —— status / handoff 的 report 呈现 ——
# ============================================================

def _show(value):
    """report 的占位呈现：缺失数据写 unknown，不猜测。"""
    if value is None or value == "":
        return "unknown"
    return str(value)


def _worktree_text(worktree):
    """status report / 任务卡共用的 worktree 行（none 或 path (branch)）。"""
    if not isinstance(worktree, dict):
        return "none"
    branch = worktree.get("branch")
    if branch:
        return "%s (%s)" % (worktree.get("path"), branch)
    return "%s (unknown)" % worktree.get("path")


def _batch_report_line(batch):
    """status report 的单批次行（号 / 类型 / 预约 / 提交 / run 事实）。

    stop 段只在 run 终止于 stopped 时出现（此时 stop_reason 缺失才
    渲染成 unknown）；其余状态打印 stop 段对一次正常完成的运行是
    误导，一概不输出。"""
    run = batch.get("run")
    run = run if isinstance(run, dict) else None
    if run is not None:
        run_text = ("run %s state %s"
                    % (_show(run.get("run_id")), _show(run.get("state"))))
        if run.get("state") == "stopped":
            run_text += " stop %s" % _show(run.get("stop_reason"))
    else:
        run_text = "run none"
    return ("  #%s %s reservation %s submit %s %s"
            % (_show(batch.get("batch")), _show(batch.get("kind")),
               _show(batch.get("reservation")), _show(batch.get("submit")),
               run_text))


def _render_status_report(payload):
    """status 单任务的 report 文本（简洁英文：任务、状态、下一步、
    阻塞、批次一行一批、验收与终审结论、预约与续跑）。"""
    blockers_value = payload.get("blockers") or []
    lines = [
        "task %s: status %s, next %s" % (
            _show(payload.get("task_id")), _show(payload.get("status")),
            _show(payload.get("next_action"))),
        "goal: %s" % _show(payload.get("goal")),
        "batches:",
    ]
    batches = payload.get("batches") or []
    if batches:
        for batch in batches:
            if isinstance(batch, dict):
                lines.append(_batch_report_line(batch))
    else:
        lines[-1] = "batches: none"
    validation = payload.get("validation")
    if isinstance(validation, dict):
        lines.append("validation: %s (evidence %s)" % (
            _show(validation.get("status")),
            _show(validation.get("evidence"))))
    else:
        lines.append("validation: none")
    review = payload.get("review")
    if isinstance(review, dict):
        lines.append("review: %s (round %s)" % (
            _show(review.get("verdict")), _show(review.get("round"))))
    else:
        lines.append("review: none")
    cancel = payload.get("cancel")
    if isinstance(cancel, dict) \
            and cancel.get("confirmed_at") is None:
        cancel_text = "cancellation requested (unconfirmed)"
    else:
        cancel_text = "none"
    resume_block = payload.get("resume")
    if isinstance(resume_block, dict):
        lines.append(
            "resume: mode %s count %s/%s wake_state %s | cancel: %s"
            % (_show(resume_block.get("mode")),
               _show(resume_block.get("count")),
               _show(resume_block.get("max")),
               _show(resume_block.get("wake_state")), cancel_text))
    else:
        lines.append("resume: unknown | cancel: %s" % cancel_text)
    lines.append("blockers: %s"
                 % ("; ".join(str(item) for item in blockers_value)
                    if blockers_value else "none"))
    commits = payload.get("commits") or []
    lines.append("commits: %d" % len(commits))
    conflicts = payload.get("roles_conflicts") or []
    lines.append("roles conflicts: %s"
                 % ("; ".join(str(item) for item in conflicts)
                    if conflicts else "none"))
    lines.append("worktree: %s" % _worktree_text(payload.get("worktree")))
    return "\n".join(lines)


def _render_overview_report(payload):
    """status 总览的 report 文本（每任务一行 + 三个异常桶 + 写者守卫）。"""
    tasks = payload.get("tasks") or []
    lines = ["tasks: %d" % len(tasks)]
    for entry in tasks:
        if not isinstance(entry, dict):
            continue
        lines.append(
            "  %s: status %s, next %s, batches %d, validation %s,"
            " review %s" % (
                _show(entry.get("task_id")), _show(entry.get("status")),
                _show(entry.get("next_action")),
                len(entry.get("batches") or []),
                _show(entry.get("validation_status")),
                _show(entry.get("review_verdict"))))
    lines.append(
        "corrupt: %d; needs migration: %d; orphaned: %d"
        % (len(payload.get("corrupt") or []),
           len(payload.get("needs_migration") or []),
           len(payload.get("orphaned") or [])))
    guard = payload.get("writer_guard")
    if isinstance(guard, dict):
        lines.append("writer guard: held by task %s"
                     % _show(guard.get("task_id")))
    else:
        lines.append("writer guard: none")
    return "\n".join(lines)


# ============================================================
# —— handoff（只读导出） ——
# ============================================================

def recovery_next_action(st):
    """next_action 的取值入口（recovery.next_action 薄转；命令函数体
    内 import 的 monkeypatch 风格在纯助手面不可行，故本助手在函数体
    内接线 runtime.recovery）。"""
    from runtime import recovery
    return recovery.next_action(st)


def _render_handoff_overview(summary):
    """无位置参数的 handoff Markdown 总览（任务条目 + 四个桶计数）。"""
    tasks = summary.get("tasks") or []
    lines = ["# Conductor handoff", "", "Tasks: %d" % len(tasks)]
    for entry in tasks:
        if not isinstance(entry, dict):
            continue
        lines.append(
            "- %s: status %s, next %s" % (
                entry.get("task_id"), _show(entry.get("status")),
                _show(entry.get("next_action"))))
    lines.append("")
    lines.append("Corrupt: %d" % len(summary.get("corrupt") or []))
    lines.append("Needs migration: %d"
                 % len(summary.get("needs_migration") or []))
    lines.append("Orphaned: %d" % len(summary.get("orphaned") or []))
    return "\n".join(lines)


# ============================================================
# —— start ——
# ============================================================

def _cmd_start(args):
    """start <task_id> <goal> --blocks <blocks.json> [--spec <path>]
    [--worktree] [...]：冻结配置为 policy / roles 创建任务并输出启动
    面（结果对象 + task_card）。

    流程：配置 → 角色观察（工作区级 agent 文件 / 宿主覆盖 / 插件
    frontmatter）→ --models 清单对账 → 读块文件 → 规格引用闸（任何
    写盘之前）→ 规格闸与对象号 → 可选 worktree → 建任务 → 规划唤醒 →
    任务卡。"""
    positions, flags, _multi = _parse_args(
        "start", args,
        value_flags=("--blocks", "--assure", "--model", "--models",
                     "--max-resumes", "--spec", "--repo"),
        boolean_flags=("--no-review", "--no-resume", "--worktree"),
        usage=messages.CLI_USAGE_START)
    if len(positions) != 2:
        raise _UsageError(messages.CLI_USAGE_START)
    task_id, goal = positions
    _require_task_id("start", task_id)
    blocks_path = flags.get("--blocks")
    if blocks_path is None:
        raise _UsageError(messages.CLI_USAGE_START_BLOCKS_REQUIRED)
    repo = _resolve_repo(flags.get("--repo"))

    # 1) 配置面：DEFAULTS ← 用户配置 ← 项目配置（含来源表），再应用
    #    命令行覆盖（覆盖生效的键来源记 "task"）
    config_result = config.load_config_with_sources(repo)
    overrides = {
        "assure": flags.get("--assure"),
        "final_review": (False if flags.get("--no-review") else None),
        "worker_model": flags.get("--model"),
        "max_resumes": _parse_max_resumes(flags.get("--max-resumes")),
        "auto_resume": (False if flags.get("--no-resume") else None),
    }
    policy = effective_policy(config_result, overrides)
    merged = config.merge_options(config_result["config"], overrides)

    # 2) 角色观察（resolve_roles）：工作区级 agent 文件 / 宿主覆盖 /
    #    插件 frontmatter 三处依次解析 scout / reviewer 的生效定义
    from runtime import roles as roles_mod, writer_guard
    effective_root = writer_guard.canonical_root(repo)
    roles = roles_mod.resolve_roles(
        config_result, flags.get("--model"),
        agents_dir=_plugin_agents_dir(),
        host_state_path=_agents_state_path(),
        workspace_agents_dir=_workspace_agents_dir(effective_root))

    # 3) --models 清单对账（给出时）：worker 模型基础 id 必须在清单内
    if flags.get("--models"):
        manifest_ids = _load_model_manifest(flags["--models"])
        base_ids = sorted({raw.split("$", 1)[0] for raw in manifest_ids})
        worker_base = roles["worker_model"].split("$", 1)[0]
        if worker_base not in base_ids:
            raise ValueError(
                messages.CLI_START_WORKER_MODEL_NOT_IN_MANIFEST
                % (roles["worker_model"], worker_base,
                   ", ".join(base_ids)))

    # 4) 块文件：读取 + 校验，空列表拒绝
    nodes = _load_block_nodes(blocks_path)
    if not nodes:
        raise ValueError(messages.CLI_USAGE_START_BLOCKS_EMPTY)

    # 4a) 规格引用闸（任何写盘之前）：objective 里的
    #     .glm-conductor/specs/... 引用必须指向真实存在的文件——
    #     真实运行里主会话把路径写错时入口就拒绝，worker 不再自己去找
    _ensure_spec_references(nodes, repo)

    # 5) 规格闸：spec_required 为真必须给 --spec；给了则文件必须可读
    #    且对象号用 git hash-object（不带 -w，只读）记录
    spec_raw = flags.get("--spec")
    spec_path_value = None
    spec_blob = None
    if policy.get("spec_required") and spec_raw is None:
        raise ValueError(messages.CLI_START_SPEC_REQUIRED)
    if spec_raw is not None:
        spec_path_value, spec_blob = _resolve_spec(
            repo, spec_raw, effective_root)

    # 6) 可选 worktree：用户显式 --worktree 才建立（create-only）；
    #    创建成功而任务启动失败时如实报告残留，不自动删除
    worktree_info = None
    if flags.get("--worktree"):
        from runtime import worktree as worktree_mod
        worktree_info = worktree_mod.create(repo, task_id)

    # 7) 任务启动（start_task 的 options 恒三键；resume 构造不变）
    from runtime import task
    resume_block = {
        "mode": "auto" if merged["auto_resume"] else "manual",
        "max": merged["max_resumes"] if merged["auto_resume"] else 0,
    }
    try:
        st = task.start_task(
            repo, task_id, goal, nodes,
            {"policy": policy, "roles": roles, "resume": resume_block},
            worktree=worktree_info, spec_path=spec_path_value,
            spec_blob=spec_blob)
    except ValueError as exc:
        if worktree_info is not None:
            # 创建成功而启动失败：如实报告残留的 worktree（给出
            # git worktree list 与手动清理办法），绝不自动删除
            raise ValueError(
                messages.CLI_START_WORKTREE_LEAK
                % (worktree_info["path"], worktree_info["branch"],
                   exc)) from exc
        raise

    # 8) 续跑武装指令（auto 模式才规划唤醒；peak 配置随之生效——
    #    唤醒落在高峰窗口内即推迟到窗口结束 + 宽限分钟）。先看盘上有
    #    没有任务前计时器（wake --pre-task 登记的那条）：有且可用 →
    #    start 收编它（arm_wake 落任务账，记录随之摘除），不再新规划；
    #    无 / 已到点 / 载体已死 → 照旧规划新计时器
    adopted = None
    if merged["auto_resume"]:
        from runtime import continuity
        adopted = continuity.take_pre_task(
            repo, now=_utc_now(),
            verify=bool(merged.get("verify_carrier")))
    if adopted is not None:
        st = task.arm_wake(repo, task_id, adopted["carrier_id"],
                           adopted["wake_at"])
        wake = {"action": "adopted", "carrier_id": adopted["carrier_id"],
                "wake_at": adopted["wake_at"]}
    elif merged["auto_resume"]:
        from runtime.quota import resolver
        reset_at = resolver.resolve_window(repo)["reset_at"]
        wake = resume.arm_instruction(
            task_id, goal, st["status"], st["resume"],
            _carrier_posix(_repo_absolute(repo)),
            _carrier_posix(pathlib.Path(__file__).resolve()),
            now=_utc_now(), reset_at=reset_at,
            grace_minutes=merged["wake_grace_minutes"],
            peak=merged)
    else:
        wake = {"action": "none", "reason": "manual"}

    # 9) 任务卡：工作流免确认的有效档 / 来源 / 信任状态一起给；冲突
    #    说明按同一套观察源派生（与冻结 roles 一致）
    from runtime import roles as roles_mod
    conflicts = roles_mod.role_conflicts(
        roles, **_role_conflict_paths(effective_root))
    # 信任的锚点是权限钩子比对的工作区目录（ZCODE_PROJECT_DIR，缺失
    # 回退 --repo 解析值）；账本的锚点是 Git 根（effective_root）——
    # 打开的工作区不是 Git 根时两者不同，卡片按钩子口径报告信任
    workspace = os.environ.get("ZCODE_PROJECT_DIR") or repo
    trust = {
        "mode": merged["auto_approve_workflow"],
        "source": config_result["sources"]["auto_approve_workflow"],
        "trusted": config.is_trusted(config_result["config"],
                                     workspace),
    }
    card = _task_card(task_id, goal, policy, roles, nodes, wake, trust,
                      conflicts=conflicts, spec=spec_path_value,
                      worktree=worktree_info)
    _emit({
        "task_id": task_id,
        "goal": goal,
        "task_card": card,
        "policy": policy,
        "roles": roles,
        "blocks": len(nodes),
        "gates": _gate_commands(nodes, dedup=True),
        "resume": st["resume"],
        "wake": wake,
    })
    return 0


def _resolve_spec(repo, spec_raw, effective_root):
    """--spec 的读取与对象号（读取在入口边界，全部只读）。

    文件不可读 → ValueError（CLI_START_SPEC_UNREADABLE，退出码 2）；
    对象号 = `git hash-object -- <path>`（不带 -w，只读），失败 →
    ValueError（CLI_START_SPEC_BLOB_FAILED）。返回 (spec_path,
    spec_blob)：spec_path 在仓库内时为仓库相对路径的正斜杠形式，在仓
    库外时为绝对路径的正斜杠形式。"""
    from runtime import delivery
    try:
        with open(spec_raw, "rb") as handle:
            handle.read(1)
    except OSError as exc:
        raise ValueError(
            messages.CLI_START_SPEC_UNREADABLE % (spec_raw, exc)) from exc
    code, stdout, stderr = delivery.spawn_git(
        repo, ["hash-object", "--", spec_raw],
        "spec object id (git hash-object)")
    if code != 0:
        stderr_summary = stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(
            messages.CLI_START_SPEC_BLOB_FAILED
            % (spec_raw, repo, stderr_summary[:200]))
    spec_blob = stdout.decode("utf-8", errors="replace").strip()
    spec_abs = os.path.abspath(spec_raw)
    try:
        rel = os.path.relpath(spec_abs, effective_root)
    except ValueError:
        rel = None
    outside = (rel is None or rel.startswith("..")
               or os.path.isabs(rel))
    if outside:
        return pathlib.Path(spec_abs).as_posix(), spec_blob
    return pathlib.Path(rel).as_posix(), spec_blob


def _effective_model_text(value):
    """生效模型值的呈现形态：恰为 "unknown"（或缺失）时读作「继承会
    话模型、未钉」，其它值原样；JSON 里的 roles.effective 不变。"""
    shown = value if value else "unknown"
    if shown == "unknown":
        return "inherits the session model (not pinned)"
    return shown


def _task_card(task_id, goal, policy, roles, nodes, wake, trust,
               conflicts=(), spec=None, worktree=None):
    """start 输出的 markdown 任务卡：目标、范围（块数与块 id）、验证
    命令（全部 gate 去重，没有则 none）、角色模型逐行（requested ->
    effective 与来源，冲突说明紧随其后）、规格与 worktree 行、策略、
    工作流免确认档与信任状态、自动续跑、当前开启的高风险授权。

    trust 恰三键 {"mode", "source", "trusted"}：工作流免确认的有效档、
    其配置来源与规范仓库根的信任状态。"""
    if wake.get("action") == "background":
        moment = resume.parse_iso_utc(wake["wake_at"])
        first_wake = moment.astimezone().strftime("%H:%M")
        resume_line = "on (budget %s, first wake %s)" % (
            policy.get("max_resumes"), first_wake)
    elif wake.get("action") == "adopted":
        # 收编的任务前计时器（start 之前 wake --pre-task 登记的那条）
        moment = resume.parse_iso_utc(wake["wake_at"])
        first_wake = moment.astimezone().strftime("%H:%M")
        resume_line = ("on (budget %s, first wake %s,"
                       " pre-task timer taken over)"
                       % (policy.get("max_resumes"), first_wake))
    else:
        resume_line = "off (%s)" % wake.get("reason", "manual")
    if isinstance(trust, dict) and trust.get("trusted"):
        trust_clause = "workspace trusted"
    else:
        trust_clause = ("not trusted yet: the first submit prompts once"
                        " for confirmation, then this workspace is not"
                        " asked again")
    mode = trust.get("mode") if isinstance(trust, dict) else None
    source = trust.get("source") if isinstance(trust, dict) else None
    effective = roles.get("effective") \
        if isinstance(roles.get("effective"), dict) else {}
    role_sources = roles.get("sources") \
        if isinstance(roles.get("sources"), dict) else {}
    lines = [
        "## conductor task %s" % task_id,
        "goal: %s" % goal,
        "blocks: %d (%s)" % (len(nodes), ", ".join(
            str(node.get("id") or "") for node in nodes
            if isinstance(node, dict))),
    ]
    for slot in ("worker", "scout", "reviewer"):
        requested = roles.get("%s_model" % slot)
        lines.append("models: %s requested %s -> effective %s (%s)" % (
            slot,
            requested if requested is not None else "default",
            _effective_model_text(effective.get(slot)),
            role_sources.get(slot) or "unknown"))
    for note in conflicts or ():
        lines.append("conflict: %s" % note)
    if spec:
        lines.append("spec: %s" % spec)
    if isinstance(worktree, dict):
        lines.append("worktree: %s (%s)" % (worktree.get("path"),
                                            worktree.get("branch")))
    lines.extend([
        "gates: %s" % (" | ".join(_gate_commands(nodes, dedup=True))
                       if _gate_commands(nodes, dedup=True) else "none"),
        "assure: %s | final review: %s | fix rounds: %s" % (
            policy.get("assure"),
            "on" if policy.get("final_review") else "off",
            policy.get("max_fix_rounds")),
        "workflow confirmation-free: %s (source %s, %s)" % (
            mode or "unknown", source or "unknown", trust_clause),
        "auto resume: %s" % resume_line,
        "enabled authorizations: %s" % ", ".join(authorizations_of(
            policy)),
    ])
    return "\n".join(lines)


def authorizations_of(policy):
    """任务卡的开启授权清单（五个布尔键按固定顺序；没有则 ["none"]）。"""
    labels = []
    for key, label in (
            ("allow_real_execution", "real execution"),
            ("allow_downloads", "external downloads"),
            ("allow_hpc_submit", "HPC submit"),
            ("git_push", "git push"),
            ("git_merge", "git merge")):
        if policy.get(key) is True:
            labels.append(label)
    if not labels:
        labels.append("none")
    return labels


# ============================================================
# —— compile ——
# ============================================================

def _policy_restrictions(policy):
    """从任务冻结的 policy 派生 worker 约束清单（只列禁止项）：五个
    布尔策略键按固定顺序逐键检查，值为 False 才列条目；键缺失或为
    True 不列。返回 list[str]（可能为空；顺序固定，输出确定性）。

    这些条目经 task_context["restrictions"] 下发编译器，逐条出现在每
    块 ask 文本末尾——项目策略对 worker 的约束。"""
    restrictions = []
    for key, text in (
            ("allow_real_execution",
             "Do not run commands or tests: real execution is not "
             "authorized by the project policy."),
            ("allow_downloads", "Do not download anything."),
            ("allow_hpc_submit", "Do not submit HPC jobs."),
            ("git_push", "Do not push."),
            ("git_merge", "Do not merge branches.")):
        if policy.get(key) is False:
            restrictions.append(text)
    return restrictions


def _success_delivery_batches(st):
    """每块最近一次成功交付所在批号（status == complete 且 gate ∈
    (passed, not_applicable)；批次按号升序回放，后到覆盖先到）。

    compile 的跨批依赖剪枝用它给 depends_on_batches 记录来源批次
    （「最近一次成功交付所在的批次号」）；非 dict / 缺键容错跳过。
    """
    numbers = {}
    batches = [
        item for item in (st.get("batches") or [])
        if isinstance(item, dict)
        and isinstance(item.get("batch"), int)
        and not isinstance(item.get("batch"), bool)]
    batches.sort(key=lambda item: item["batch"])
    for batch in batches:
        run = batch.get("run")
        blocks = run.get("blocks") if isinstance(run, dict) else None
        if not isinstance(blocks, dict):
            continue
        for block_id, entry in blocks.items():
            if isinstance(entry, dict) \
                    and entry.get("status") == "complete" \
                    and entry.get("gate") in ("passed", "not_applicable"):
                numbers[block_id] = batch["batch"]
    return numbers


def _cmd_compile(args):
    """compile <blocks.json> --task <task_id> [--out <path>]
    [--kind implement|fix]：把块文件的块（仅本批）编译为确定性 TS 源
    并登记批次（只生成源码，绝不自动执行）。

    策略面（compile 专属）：restrictions 从任务冻结的 policy 派生（只
    列禁止项）并下发编译器；allow_real_execution 为假而本批有块声明
    gate → 直接拒绝（没有授权就不能编译出会真的执行命令的脚本）；
    max_gate_attempts 取冻结 policy 的同名键传给编译器（每块门尝试次
    数上限，块显式值优先但不超过它）。

    顺序沿用：--kind 先于一切读写（不在 state.BATCH_KINDS 内 → 用法
    错误退出码 2，零写盘零登记——不再留孤儿脚本）；读批次 → 候选状态
    校验 → 跨批依赖闸 → 策略拒绝 → 子图编译 → 全部成功才落盘（--out
    的父目录不存在则先建，再写脚本文件，再经 task.record_batch 登记批
    次，depends_on_batches 传被剪依赖的最近成功交付批号升序列表）。登记
    失败时脚本文件已经写出——如实报告（退出码 2 / 1），不回删。输出对象
    带 stale_downstream（编译后状态的重验边提示，不拒绝）。缺省输出路径
    的批次号 k = 任务现有最大批次号 + 1（没有批次即 1）。"""
    positions, flags, _multi = _parse_args(
        "compile", args,
        value_flags=("--task", "--out", "--kind", "--repo"),
        usage=messages.CLI_USAGE_COMPILE)
    if len(positions) != 1:
        raise _UsageError(messages.CLI_USAGE_COMPILE)
    blocks_path = positions[0]
    task_id = flags.get("--task")
    if task_id is None:
        raise _UsageError(messages.CLI_USAGE_COMPILE_TASK_REQUIRED)
    kind = flags.get("--kind") or "implement"
    if kind not in state.BATCH_KINDS:
        raise _UsageError(messages.CLI_USAGE_COMPILE)
    _require_task_id("compile", task_id)
    repo = _resolve_repo(flags.get("--repo"))

    # 1) 读取块文件（逐节点形状校验；文件级整图校验不做——增量合并
    #    允许 depends_on 任务中已有的块 id，整图校验归合并后候选状态
    #    的 state.validate_state；空批拒绝）
    batch = _load_block_nodes(blocks_path, graph_check=False)
    if not batch:
        raise ValueError(messages.CLI_COMPILE_BLOCKS_EMPTY)

    # 1a) 规格引用闸（record_batch 之前，核对的是本批文件里的节点）：
    #     objective 里的 .glm-conductor/specs/... 引用必须指向真实
    #     存在的文件
    _ensure_spec_references(batch, repo)

    # 2) 任务必须存在
    st = state.load_state(repo, task_id)
    if st is None:
        raise ValueError(messages.CLI_TASK_MISSING % (task_id, repo))

    # 3) 内存里合并（task.merge_blocks：同 id 替换、新 id 追加）并构
    #    造候选状态做全量校验：有错误 → 退出码 2，不写任何东西
    from runtime import task
    merged = task.merge_blocks(st.get("blocks") or [], batch)
    candidate = dict(st)
    candidate["blocks"] = merged
    errors = state.validate_state(candidate)
    if errors:
        raise ValueError(
            messages.CLI_COMPILE_REJECTED % "; ".join(errors))

    # 4) 编译子图：本批的深拷贝；批外依赖剪掉——但被剪依赖必须有既
    #    有成功事实（最新块结果 status == complete 且 gate ∈ (passed,
    #    not_applicable)），否则拒绝（点名本块、依赖块与其当前结果，
    #    并说明两条出路）；被剪依赖的最近成功交付批号随批次登记
    batch_ids = set()
    for node in batch:
        node_id = node.get("id") if isinstance(node, dict) else None
        if isinstance(node_id, str) and node_id != "":
            batch_ids.add(node_id)
    results_by_id = {item.get("id"): item
                     for item in task.block_results(st)}
    success_batches = _success_delivery_batches(st)
    pruned_batches = []
    subgraph = copy.deepcopy(batch)
    for node in subgraph:
        if not isinstance(node, dict):
            continue
        node_id = node.get("id")
        kept = []
        for dep in (node.get("depends_on") or []):
            if dep in batch_ids:
                kept.append(dep)
                continue
            entry = results_by_id.get(dep)
            ok = (isinstance(entry, dict)
                  and entry.get("status") == "complete"
                  and entry.get("gate") in ("passed", "not_applicable"))
            if not ok:
                current = ("status=%s gate=%s"
                           % (entry.get("status") if entry else None,
                              entry.get("gate") if entry else None))
                raise ValueError(
                    messages.CLI_COMPILE_DEPENDENCY_UNSATISFIED
                    % (node_id, dep, current, dep))
            pruned_batches.append(success_batches[dep])
        node["depends_on"] = kept

    # 5) 策略面：restrictions 从冻结 policy 派生（只列禁止项）；
    #    allow_real_execution 为假而本批有块声明 gate → 直接拒绝
    #    （点名块）；max_gate_attempts 取冻结 policy 的同名键
    policy = st.get("policy") if isinstance(st.get("policy"), dict) else {}
    restrictions = _policy_restrictions(policy)
    max_gate_attempts = policy.get("max_gate_attempts")
    gated_ids = sorted(
        str(node.get("id") or "") for node in subgraph
        if isinstance(node, dict)
        and isinstance(node.get("gate"), list) and node.get("gate"))
    if policy.get("allow_real_execution") is False and gated_ids:
        raise ValueError(
            messages.CLI_COMPILE_REAL_EXECUTION_OFF % ", ".join(gated_ids))

    # 6) 子图上的编译期校验（形状 / 门命令名 / ownership 冲突 →
    #    退出码 2，不写任何东西；task_context 由任务事实 + 策略约束
    #    构成）
    from runtime import ownership
    from runtime.workflow import compiler
    # task_context 的 repository 取任务冻结的 repository.root（worktree
    # 任务即独立工作区自己；账本根回退到 --repo 的规范绝对路径）
    repository_block = st.get("repository") \
        if isinstance(st.get("repository"), dict) else {}
    task_context = {
        "task_ref": task_id,
        "goal": st.get("goal"),
        "repository": (repository_block.get("root")
                       or _repo_absolute(repo)),
        "restrictions": restrictions,
    }
    try:
        stages = ownership.plan_stages(subgraph)
        source = compiler.compile_workflow(
            subgraph, task_context, max_gate_attempts=max_gate_attempts)
    except (compiler.WorkflowCompileError, ownership.OwnershipConflictError,
            ownership.OwnershipError) as exc:
        raise ValueError(messages.CLI_COMPILE_REJECTED % exc) from exc

    # 6) 全部成功才写盘：先拒绝复用既有脚本路径（task.assert_script_
    #    unused——显式 --out 撞上本任务既有批次的 script 时在写盘之前
    #    拒绝，盘上旧脚本不被覆盖），再写出脚本文件（写失败 → 退出码
    #    1，任务零改动），再经 task.record_batch 登记批次（第三个参数
    #    是节点而不是 id；depends_on_batches 见第 7 步）
    if flags.get("--out"):
        raw_out = flags["--out"]
    else:
        # 缺省输出路径的批次号 k = 任务现有最大批次号 + 1（没有批次
        # 即 1）：上一批还在跑的脚本文件不会被新一批覆盖
        numbers = [
            item.get("batch") for item in (st.get("batches") or [])
            if isinstance(item, dict)
            and isinstance(item.get("batch"), int)
            and not isinstance(item.get("batch"), bool)]
        batch_number = (max(numbers) + 1) if numbers else 1
        raw_out = str(pathlib.Path(repo) / ".glm-conductor"
                      / ("workflow-%s-%d.ts" % (task_id, batch_number)))
    out_path = pathlib.Path(os.path.abspath(raw_out)).resolve()
    # 写盘之前先拒绝复用既有脚本路径：显式 --out 撞上本任务既有批次
    # 的 script 时在这里拒绝，盘上旧脚本不被覆盖；record_batch 锁内
    # 经同一助手复核（行为不变）
    task.assert_script_unused(st, out_path.as_posix())
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(source.encode("utf-8"))

    # 7) 登记批次（失败 → ValueError 退出码 2；脚本文件如实保留，不
    #    回删）；depends_on_batches 传「被剪依赖的最近成功交付批号」
    #    的升序列表（status / handoff 的来源记录）。复用脚本路径的
    #    拒绝已在上面写盘之前发生
    pruned_list = sorted(set(pruned_batches))
    new_state = task.record_batch(
        repo, task_id, list(batch), out_path.as_posix(), kind=kind,
        depends_on_batches=pruned_list)
    numbers = [
        item.get("batch") for item in (new_state.get("batches") or [])
        if isinstance(item, dict)
        and isinstance(item.get("batch"), int)
        and not isinstance(item.get("batch"), bool)]
    registered = max(numbers) if numbers else 0
    _emit({
        "ok": True,
        "task_id": task_id,
        "batch": registered,
        "kind": kind,
        "blocks": sorted(batch_ids),
        "stages": len(stages),
        "nodes": len(subgraph),
        "gates": _gate_commands(batch),
        "out": out_path.as_posix(),
        "depends_on_batches": pruned_list,
        "stale_downstream": [
            "%s -> %s" % edge
            for edge in task.stale_downstream(new_state)],
        "restrictions": restrictions,
        "max_gate_attempts": max_gate_attempts,
    })
    return 0


# ============================================================
# —— reserve / launch / result ——
# ============================================================

# ============================================================
# —— 延续性闸的 CLI 面（reserve / wake 共用的两个助手） ——
# ============================================================

def _verify_carrier(repo, carrier_id) -> "str | None":
    """wake --armed / 任务前计时器登记前的载体核实 → 探针三态或 None。

    verify_carrier 为假 → 不发起探针，恒返回 None（配置声明了不核
    实——一律按「无法核实」放行）；否则 timer_probe.running(carrier_
    id, retry_seconds=0.5) 现探一次：state 为 absent → ValueError
    （英文，点名载体 id 与进程表 method——先照 wake 计划的 command
    把后台命令跑起来，再回来登记）；running / unknown → 原样返回该
    state。timer_probe 在函数体内 import（模块级补丁
    runtime.timer_probe.running 在调用时生效）。
    """
    from runtime import timer_probe
    cfg = config.load_config(repo)
    if not cfg.get("verify_carrier"):
        return None
    result = timer_probe.running(carrier_id, retry_seconds=0.5)
    if result.get("state") == timer_probe.ABSENT:
        raise ValueError(
            messages.TASK_ARM_CARRIER_NOT_RUNNING
            % (carrier_id, result.get("method")))
    return result.get("state")


def _continuity_summary(verdict) -> "dict | None":
    """reserve 输出的判定摘要（恰四键 {"state", "reason", "carrier_id",
    "liveness"}，取自 verdict 对应键；verdict 非 dict → None）。"""
    if not isinstance(verdict, dict):
        return None
    return {
        "state": verdict.get("state"),
        "reason": verdict.get("reason"),
        "carrier_id": verdict.get("carrier_id"),
        "liveness": verdict.get("liveness"),
    }


def _cmd_reserve(args):
    """reserve <task_id> --batch <k> [--release | --unknown | --rejected]
    ：批次预约的四个动作——取得（无旗标）；明确从未提交（--release
    ）；宿主或用户明确拒绝、确认没有 run（--rejected）；提交结果未知
    待核实（--unknown）。延续性判定先只读本地额度缓存（零网络）：
    已武装 / 手动档 / 不适用直接采信；只有需要规划计时器（unarmed /
    waived）时才解析额度窗口（可能联网）；等用户 / 终态的任务由任务
    层在延续性闸之前拒绝，这里不判定。"""
    positions, flags, _multi = _parse_args(
        "reserve", args,
        value_flags=("--batch", "--repo"),
        boolean_flags=("--release", "--unknown", "--rejected"),
        usage=messages.CLI_USAGE_RESERVE)
    if len(positions) != 1:
        raise _UsageError(messages.CLI_USAGE_RESERVE)
    task_id = positions[0]
    _require_task_id("reserve", task_id)
    batch = _parse_batch(flags.get("--batch"), "reserve")
    repo = _resolve_repo(flags.get("--repo"))
    release = bool(flags.get("--release"))
    unknown = bool(flags.get("--unknown"))
    rejected = bool(flags.get("--rejected"))
    if release + unknown + rejected > 1:
        raise _UsageError(messages.CLI_USAGE_RESERVE)
    from runtime import task, writer_guard
    if release:
        task.release_reservation(repo, task_id, batch)
        _emit({"task_id": task_id, "batch": batch,
               "reservation": "released"})
        return 0
    if unknown:
        task.mark_submit(repo, task_id, batch, "unknown")
        _emit({"task_id": task_id, "batch": batch, "submit": "unknown",
               "reservation": "reserved"})
        return 0
    if rejected:
        task.mark_submit(repo, task_id, batch, "rejected")
        _emit({"task_id": task_id, "batch": batch, "submit": "rejected",
               "reservation": "released"})
        return 0
    # 延续性判定先于预约（release / unknown / rejected 三分支已在上面
    # 各自 return，不判）：盘上有可载入的 3.2 账本才判——缺任务（None）
    # 与 pre-3.2 旧账本判定缺席（verdict None），照旧由任务层拒绝。判
    # 定先只读本地额度缓存（零网络）；只有需要规划计时器（unarmed /
    # waived）时才解析额度窗口（可能联网）；等用户 / 终态的任务由任
    # 务层在延续性闸之前拒绝，这里不判定
    st_pre = state.load_state(repo, task_id)
    verdict = None
    if (st_pre is not None and not _ledger_needs_migration(st_pre)
            and st_pre.get("status") != "waiting_user"
            and st_pre.get("status") not in state.TERMINAL_STATUSES):
        from runtime import continuity
        # 先只读本地额度缓存判定（零网络）：已武装 / 手动档 / 不适用直接
        # 采信；只有需要规划计时器（unarmed / waived）时才解析额度窗口
        # （可能联网），now 取联网之后的时刻。等用户 / 终态的任务由任务
        # 层在延续性闸之前拒绝，这里不判定
        verdict = continuity.evaluate_task(repo, st_pre, now=_utc_now())
        if verdict.get("state") in (continuity.STATE_UNARMED,
                                    continuity.STATE_WAIVED):
            from runtime.quota import resolver
            reset_at = resolver.resolve_window(repo)["reset_at"]
            verdict = continuity.evaluate_task(
                repo, st_pre, now=_utc_now(), reset_at=reset_at)
    try:
        st = task.reserve(repo, task_id, batch, continuity=verdict)
    except task.ContinuityRefused as exc:
        # 延续性拒绝：单行 JSON 带判定与现成的计时器计划（wake 键），
        # 退出码 2；盘面零变更（任务层闸先于任何写盘抛出）
        refused = exc.verdict if isinstance(exc.verdict, dict) else {}
        _emit({
            "task_id": task_id,
            "batch": batch,
            "error": str(exc),
            "reservation": "none",
            "continuity": refused,
            "wake": refused.get("wake"),
        })
        return 2
    record = None
    for item in st.get("batches") or []:
        if isinstance(item, dict) and item.get("batch") == batch:
            record = item
            break
    root = state.resolve_repository_root(st, repo)
    _emit({
        "task_id": task_id,
        "batch": batch,
        "reservation": "reserved",
        "submit": record.get("submit") if record else None,
        "continuity": _continuity_summary(verdict),
        "writer_guard": writer_guard.inspect(root),
    })
    return 0


def _cmd_launch(args):
    """launch <task_id> <run_id> --batch <k>：把宿主 run 绑定到已预约
    的批次（没有预约不得提交；--kind / --resumed-from 已退役，按未知
    旗标拒绝）。"""
    positions, flags, _multi = _parse_args(
        "launch", args,
        value_flags=("--batch", "--repo"),
        usage=messages.CLI_USAGE_LAUNCH)
    if len(positions) != 2:
        raise _UsageError(messages.CLI_USAGE_LAUNCH)
    task_id, run_id = positions
    _require_task_id("launch", task_id)
    batch = _parse_batch(flags.get("--batch"), "launch")
    repo = _resolve_repo(flags.get("--repo"))
    from runtime import task
    st = task.bind_run(repo, task_id, batch, run_id)
    record = None
    for item in st.get("batches") or []:
        if isinstance(item, dict) and item.get("batch") == batch:
            record = item
            break
    _emit({
        "task_id": task_id,
        "batch": batch,
        "run_id": run_id,
        "run": record.get("run") if record else None,
    })
    return 0


def _cmd_result(args):
    """result <task_id> --batch <k> --run <run_id> --state <s>
    [--stop-reason <r>] --source <src> [--blocks <blocks.json>]：登记
    批次 run 的事实。--source 必填；--blocks 文件是 JSON 对象
    {<块 id>: {"status": ..., "gate": ...}}。"""
    positions, flags, _multi = _parse_args(
        "result", args,
        value_flags=("--batch", "--run", "--state", "--stop-reason",
                     "--source", "--blocks", "--repo"),
        usage=messages.CLI_USAGE_RESULT)
    if len(positions) != 1:
        raise _UsageError(messages.CLI_USAGE_RESULT)
    task_id = positions[0]
    _require_task_id("result", task_id)
    batch = _parse_batch(flags.get("--batch"), "result")
    run_id = flags.get("--run")
    run_state = flags.get("--state")
    source = flags.get("--source")
    if run_id is None or run_state is None or source is None:
        raise _UsageError(messages.CLI_USAGE_RESULT)
    repo = _resolve_repo(flags.get("--repo"))
    blocks = None
    if flags.get("--blocks"):
        blocks = _load_result_blocks(flags["--blocks"])
    from runtime import task
    task.record_result(repo, task_id, batch, run_id, run_state,
                       stop_reason=flags.get("--stop-reason"),
                       source=source, blocks=blocks)
    st = state.load_state(repo, task_id)
    record = None
    for item in (st.get("batches") or []) if st else []:
        if isinstance(item, dict) and item.get("batch") == batch:
            record = item
            break
    _emit({
        "task_id": task_id,
        "batch": batch,
        "run": record.get("run") if record else None,
    })
    return 0


def _load_result_blocks(path):
    """读取 result 的 --blocks 文件：JSON 对象 {<块 id>: {"status",
    "gate"}}。读不出 / 不是对象 → ValueError（消息点名路径）。"""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except OSError as exc:
        raise ValueError(
            messages.CLI_RESULT_BLOCKS_READ_ERROR % (path, exc)) from exc
    except ValueError as exc:  # json.JSONDecodeError 是 ValueError 子类
        raise ValueError(
            messages.CLI_RESULT_BLOCKS_PARSE_ERROR % (path, exc)) from exc
    if not isinstance(document, dict):
        raise ValueError(
            messages.CLI_RESULT_BLOCKS_SHAPE_INVALID
            % (path, type(document).__name__))
    return document


# ============================================================
# —— validate / review / finish ——
# ============================================================

def _cmd_validate(args):
    """validate <task_id> <passed|failed> [--summary <s>]
    [--commands "<exit_code> <command>"]... [--evidence ...]：任务级验
    收记录。evidence 缺省 "run"；checks 每项恰 command / exit_code /
    note（note 恒 None）。"""
    positions, flags, multi = _parse_args(
        "validate", args,
        value_flags=("--summary", "--commands", "--evidence", "--repo"),
        repeatable=("--commands",),
        usage=messages.CLI_USAGE_VALIDATE)
    if len(positions) != 2:
        raise _UsageError(messages.CLI_USAGE_VALIDATE)
    task_id, raw_status = positions
    _require_task_id("validate", task_id)
    repo = _resolve_repo(flags.get("--repo"))
    checks = _parse_checks(multi.get("--commands"))
    evidence = flags.get("--evidence") or "run"
    from runtime import task
    st = task.record_validation(
        repo, task_id, raw_status,
        summary=flags.get("--summary"),
        checks=checks,
        evidence=evidence)
    _emit({"task_id": task_id,
           "validation": _compact_validation(st.get("validation"))})
    return 0


def _cmd_review(args):
    """review <task_id> <reviewer> <pending|ship|fix-first|rethink>
    [--findings <s>] [--dispatch <agent id>] [--extra-round]
    [--interrupted]：任务级终审记录（修复轮上限取任务冻结的
    policy.max_fix_rounds，不再读当前配置）。

    --dispatch 只在 pending 时转交；--extra-round / --interrupted
    原样转交 task.record_review 的关键字参数（--extra-round 是用户
    明确授权追加一轮修复，对 fix-first / rethink 有效；--interrupted
    只与 pending 搭配，把进行中的终审改记为被中断）。修复轮上限停泊
    与转回 active 都发生在 record_review 内——CLI 只读停泊前后的状态
    来决定是否输出停计时器的 stop 指令。"""
    positions, flags, _multi = _parse_args(
        "review", args,
        value_flags=("--findings", "--dispatch", "--repo"),
        boolean_flags=("--extra-round", "--interrupted"),
        usage=messages.CLI_USAGE_REVIEW)
    if len(positions) != 3:
        raise _UsageError(messages.CLI_USAGE_REVIEW)
    task_id, reviewer, verdict = positions
    _require_task_id("review", task_id)
    repo = _resolve_repo(flags.get("--repo"))
    findings = flags.get("--findings")
    dispatch_agent = flags.get("--dispatch")
    extra_round = bool(flags.get("--extra-round"))
    interrupted = bool(flags.get("--interrupted"))
    # verdict "pending"（终审进行中登记）不允许 --findings（发现归最
    # 终裁决）；--dispatch 只在 pending 允许；--extra-round 只对
    # fix-first / rethink 有效；--interrupted 只与 pending 搭配
    if verdict == "pending" and findings is not None:
        raise ValueError(messages.CLI_REVIEW_PENDING_FINDINGS)
    if dispatch_agent is not None and verdict != "pending":
        raise ValueError(
            messages.CLI_REVIEW_DISPATCH_ONLY_PENDING % verdict)
    if extra_round and verdict not in ("fix-first", "rethink"):
        raise ValueError(
            messages.CLI_REVIEW_EXTRA_ROUND_NOT_ALLOWED % verdict)
    if interrupted and verdict != "pending":
        raise ValueError(
            messages.CLI_REVIEW_INTERRUPTED_ONLY_PENDING % verdict)

    # 修复轮上限取任务冻结的 policy.max_fix_rounds（--extra-round 不
    # 再改上限：授权语义在 record_review 内收口）
    st_pre = state.load_state(repo, task_id)
    policy = (st_pre.get("policy") if isinstance(st_pre, dict)
              and isinstance(st_pre.get("policy"), dict) else {})
    max_fix_rounds = policy.get("max_fix_rounds")

    # 上限停泊前的载体快照：wake_state == "armed" 时读取 carrier_id。
    # record_review 的上限停泊把 active 任务迁入 waiting_user——停泊
    # 发生且计时中的载体在挂时，错误输出附带停计时器的 stop 指令
    carrier_id = None
    was_active = False
    if isinstance(st_pre, dict):
        was_active = st_pre.get("status") == "active"
        block_pre = st_pre.get("resume")
        if isinstance(block_pre, dict) \
                and block_pre.get("wake_state") == "armed":
            carrier_id = block_pre.get("carrier_id")
    from runtime import task
    try:
        st = task.record_review(repo, task_id, reviewer, verdict,
                                findings=findings,
                                max_fix_rounds=max_fix_rounds,
                                dispatch_agent=dispatch_agent,
                                extra_round=extra_round,
                                interrupted=interrupted)
    except ValueError as exc:
        # 停泊命中（active → waiting_user）且计时中的载体在挂 →
        # 错误输出附带 stop 指令（无计时中的载体不带 wake 键）；补
        # 充载入失败绝不顶替原始拒绝——原异常与 traceback 原样上抛
        try:
            st_post = state.load_state(repo, task_id)
        except Exception:
            st_post = None   # the reload must never replace the refusal
        if (carrier_id is not None and was_active
                and isinstance(st_post, dict)
                and st_post.get("status") == "waiting_user"):
            _emit({"error": str(exc),
                   "wake": {"action": "stop", "carrier_id": carrier_id}})
            return 2
        raise
    _emit({"task_id": task_id,
           "review": _compact_review(st.get("review")),
           "fix_rounds": st.get("fix_rounds")})
    return 0


def _cmd_finish(args):
    """finish <task_id> <complete|fail|cancel>：终态收尾。

    wake 指令取自收尾之前的状态快照：resume.wake_state == "armed" →
    {"action": "stop", "carrier_id": <carrier_id>}（提示主会话停掉后
    台计时器），否则 {"action": "none"}；task_id / status 照旧取收尾
    之后的状态。快照读失败（任务缺失 → None、JSON 损坏 → ValueError）
    不抢先抛错——继续走到任务层调用，让它照常抛那条错误。

    complete 经 runtime.completion.evaluate 完成判定：只在完成检查全
    部通过时成功（allow → 就地完成任务；pass / block → 退出码 2、任
    务状态不变）。cancel 被在途拒绝时：先经 task.request_cancel 登记
    「取消待确认」（已登记则幂等），再以退出码 2 输出 {"error": <那条
    消息>, "cancel": "requested", "in_flight": [批次号...]}——消息本
    身写明下一步（停掉 run、result 登记到终态、再 finish cancel）。"""
    positions, flags, _multi = _parse_args(
        "finish", args,
        value_flags=("--repo",),
        usage=messages.CLI_USAGE_FINISH)
    if len(positions) != 2:
        raise _UsageError(messages.CLI_USAGE_FINISH)
    task_id, raw_outcome = positions
    _require_task_id("finish", task_id)
    repo = _resolve_repo(flags.get("--repo"))
    from runtime import task

    def _resume_snapshot():
        # 收尾之前读一次 resume 快照（wake 指令的依据）：读失败（任
        # 务缺失 → None、JSON 损坏 → ValueError）不抢先抛错——返回
        # 空 resume 块（wake 恒 none），继续走到下面的任务层调用，
        # 让它照常抛任务层错误
        try:
            pre = state.load_state(repo, task_id)
        except ValueError:
            pre = None
        if not isinstance(pre, dict):
            return {}
        resume_block = pre.get("resume")
        return resume_block if isinstance(resume_block, dict) else {}

    def _wake_of(snapshot):
        # armed → stop + 载体 id（主会话须先停后台计时器）；否则 none
        if snapshot.get("wake_state") == "armed":
            return {"action": "stop",
                    "carrier_id": snapshot.get("carrier_id")}
        return {"action": "none"}

    if raw_outcome == "complete":
        # 完成判定：allow = 任务已被判定模块就地完成；pass / block →
        # 退出码 2，任务状态不变（快照在 evaluate 之前取，不放行时
        # 沿用现有报错路径，不输出 wake）
        snapshot = _resume_snapshot()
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
               "wake": _wake_of(snapshot)})
        return 0
    if raw_outcome == "cancel":
        snapshot = _resume_snapshot()
        try:
            st = task.cancel(repo, task_id)
        except ValueError as exc:
            # 在途拒绝：登记「取消待确认」（幂等），再按退出码 2 输出
            # 那条消息 + cancel requested + 在途批次号（消息本身写明
            # 下一步：停掉 run、result 登记到终态、再 finish cancel）
            fresh = None
            try:
                fresh = state.load_state(repo, task_id)
            except ValueError:
                fresh = None
            if isinstance(fresh, dict) and task.in_flight_batches(fresh):
                recorded = task.request_cancel(repo, task_id)
                in_flight = [
                    batch.get("batch") for batch in recorded["in_flight"]]
                _emit({"error": str(exc), "cancel": "requested",
                       "in_flight": in_flight})
                return 2
            raise
        _emit({"task_id": task_id, "status": st.get("status"),
               "wake": _wake_of(snapshot)})
        return 0
    if raw_outcome == "fail":
        snapshot = _resume_snapshot()
        st = task.fail(repo, task_id)
        _emit({"task_id": task_id, "status": st.get("status"),
               "wake": _wake_of(snapshot)})
        return 0
    raise ValueError(messages.CLI_FINISH_OUTCOME_INVALID % (raw_outcome,))


# ============================================================
# —— status ——
# ============================================================

def _cmd_status(args):
    """status [<task_id>] [--json]：单任务详情或全量总览（总览直接取
    recovery.build_recovery_summary 的任务条目 + 三个异常桶；单任务
    缺省带 report 简洁文本，--json 只给对象；pre-3.2 旧账本只读呈现）。"""
    positions, flags, _multi = _parse_args(
        "status", args,
        value_flags=("--repo",),
        boolean_flags=("--json",),
        usage=messages.CLI_USAGE_STATUS)
    if len(positions) > 1:
        raise _UsageError(messages.CLI_USAGE_STATUS)
    repo = _resolve_repo(flags.get("--repo"))
    from runtime import recovery, writer_guard
    json_mode = bool(flags.get("--json"))
    if positions:
        task_id = positions[0]
        _require_task_id("status", task_id)
        st = state.load_state(repo, task_id)
        if st is None:
            raise ValueError(messages.CLI_TASK_MISSING % (task_id, repo))
        if _ledger_needs_migration(st):
            # pre-3.2 旧账本：退出码 0 的只读呈现，任何写入口拒绝
            _emit({
                "task_id": st.get("task_id"),
                "needs_migration": True,
                "status": st.get("status"),
                "report": messages.CLI_STATUS_MIGRATION_NOTE
                % (task_id, state.SCHEMA_VERSION),
            })
            return 0
        effective_root = state.resolve_repository_root(st, repo)
        repository = st.get("repository") \
            if isinstance(st.get("repository"), dict) else {}
        from runtime import delivery, roles as roles_mod
        try:
            observed = delivery.observe(
                effective_root, base_head=repository.get("start_head"))
            delivery_now = _compact_delivery(observed)
        except delivery.DeliveryError as exc:
            delivery_now = {"error": str(exc)}
        try:
            commits = delivery.commit_summary(
                effective_root, repository.get("start_head"))
        except delivery.DeliveryError:
            # 观测预算耗尽 / git 故障时不阻塞整个 status：如实给空清单
            commits = []
        # M15：role_conflicts 的观察路径与 start / doctor / handoff 同
        # 一套，且穿过 start 观察的同一根——账本仓库的规范根（绑定
        # worktree 的任务其 repository.root 是 worktree，而 start 是从
        # 账本仓库的 .zcode/agents 观察的）；effective_root（绑定根）
        # 只喂交付观测与守卫检查
        roles_conflicts = roles_mod.role_conflicts(
            st.get("roles"),
            **_role_conflict_paths(_role_observation_root(repo)))
        payload = {
            "task_id": st.get("task_id"),
            "status": st.get("status"),
            "next_action": recovery_next_action(st),
            "goal": st.get("goal"),
            "policy": st.get("policy"),
            "roles": st.get("roles"),
            "repository": _compact_repository(repository),
            "blocks": task_block_results(st),
            "batches": st.get("batches") if isinstance(
                st.get("batches"), list) else [],
            "validation": _compact_validation(st.get("validation")),
            "review": _compact_review(st.get("review")),
            "cancel": st.get("cancel"),
            "resume": st.get("resume"),
            "delivery": _compact_delivery(st.get("delivery")),
            "delivery_now": delivery_now,
            "commits": commits,
            "roles_conflicts": roles_conflicts,
            "worktree": repository.get("worktree"),
            "writer_guard": writer_guard.inspect(effective_root),
            "blockers": blockers(st),
        }
        if not json_mode:
            payload["report"] = _render_status_report(payload)
        _emit(payload)
        return 0
    summary = recovery.build_recovery_summary(repo)
    payload = {
        "tasks": summary["tasks"],
        "corrupt": summary["corrupt"],
        "needs_migration": summary["needs_migration"],
        "orphaned": summary["orphaned"],
        "writer_guard": writer_guard.inspect(repo),
    }
    try:
        config_result = config.load_config_with_sources(repo)
    except config.ConfigError as exc:
        payload["config"] = {"error": str(exc)}
    else:
        payload["config"] = config_result["config"]
        payload["config_sources"] = config_result["sources"]
    if not json_mode:
        payload["report"] = _render_overview_report(payload)
    _emit(payload)
    return 0


# ============================================================
# —— wake（四种互斥形态 + 任务前计时器三形态） ——
# ============================================================

def _cmd_wake(args):
    """wake <task_id> [--resume [--carrier <id>] | --wait |
    --armed <id> --wake-at <iso>]：四种互斥形态——只读判定（无标志）/
    置 waiting_user（--wait；计时中的载体一并清理并输出 stop 指令）/
    统一继续入口（--resume；带 --carrier 时按唤醒到点时任务的下一步
    动作计数：WORK_ACTIONS 派活 → resume 计数，否则 patrol 零消耗；
    不带载体同口径——只有给主会话派活时才计数，否则 patrol 不记账；
    waiting_user 的「继续」不消耗自动预算；active 的 auto 任务预算用
    完时停泊进 waiting_user 并给出停计时器的 stop 指令）/
    武装回执登记（--armed + --wake-at；auto 模式、且不在等用户也未终
    结的任务登记前核实载体进程）。另有任务前计时器三形态（wake
    --pre-task，无 <task_id>）：
    plan（单独给出）/ register（--armed + --wake-at）/ fired（
    --carrier；载体已被某未完成任务收编时按该任务的 wake <task_id>
    --resume --carrier <id> 应答，输出多带 line: "pre_task" 键）。
    --resume 与只读形态的输出增加 next_action（recovery.next_action）。
    resume 预算字段损坏（resume.count / resume.max 非普通 int）在任何
    写盘之前拒绝：退出码 2，error 点名坏键与任务，零落盘。"""
    positions, flags, _multi = _parse_args(
        "wake", args,
        value_flags=("--armed", "--wake-at", "--carrier", "--repo"),
        boolean_flags=("--pre-task", "--resume", "--wait"),
        usage=messages.CLI_USAGE_WAKE)
    repo = _resolve_repo(flags.get("--repo"))
    from runtime import continuity, recovery, task

    armed = flags.get("--armed")
    wake_at = flags.get("--wake-at")
    carrier = flags.get("--carrier")
    # 任务前唤醒行是否按收编任务的 wake 应答（--pre-task --carrier 且
    # 载体被某未完成任务收编时为真；其余形态恒假，输出不带 line 键）
    pre_task_line = False
    if flags.get("--pre-task"):
        # —— 任务前计时器（无 <task_id>；计时器先于任何任务存在） ——
        if positions:
            raise _UsageError(messages.CLI_WAKE_PRE_TASK_WITH_TASK_ID)
        # 互斥面：--resume / --wait 一律拒绝；--carrier 与 --armed 同
        # 给拒绝（同一消息）；--wake-at 无 --armed 沿用既有用法拒绝
        if flags.get("--resume") or flags.get("--wait"):
            raise ValueError(messages.CLI_WAKE_PRE_TASK_FLAGS_EXCLUSIVE)
        if carrier is not None and armed is not None:
            raise ValueError(messages.CLI_WAKE_PRE_TASK_FLAGS_EXCLUSIVE)
        if wake_at is not None and armed is None:
            raise ValueError(messages.CLI_WAKE_AT_REQUIRES_ARMED)
        if armed is not None and wake_at is None:
            raise ValueError(messages.CLI_WAKE_ARMED_REQUIRES_WAKE_AT)
        # 形态 2：--armed <carrier_id> --wake-at <iso>（登记任务前计
        # 时器：先核实载体进程真的在跑，再原子写恰三键记录）
        if armed is not None:
            liveness = _verify_carrier(repo, armed)
            continuity.record_pre_task(repo, armed, wake_at)
            _emit({"scope": "pre_task", "action": "armed",
                   "carrier_id": armed, "wake_at": wake_at,
                   "liveness": liveness})
            return 0
        # 形态 3：--carrier <id>（任务前计时器到点应答）：记录与给定
        # id 一致才摘除（计时器完成了它的职责）；stale 的到点不动盘
        # 面。任务清单照读恢复摘要——有任务 → 按任务提示干活；没任
        # 务 → 单行回复 + 重新武装任务前计时器。记录缺失但载体被某
        # 未完成任务收编（start 接管了任务前计时器）→ 改答为该任务的
        # wake <task_id> --resume --carrier <id>（主流程下方）
        if carrier is not None:
            record = continuity.load_pre_task(repo)
            if isinstance(record, dict) \
                    and record.get("carrier_id") == carrier:
                continuity.clear_pre_task(repo)
            else:
                owner = continuity.task_owning_carrier(repo, carrier)
                if owner is not None:
                    # 这条任务前唤醒行属于一个已被 start 收编的计时器：后台
                    # 命令里的唤醒行在收编时已定死，到点按该任务的
                    # `wake <task_id> --resume --carrier <id>` 应答（记账 +
                    # rearm），输出带 line: "pre_task" 说明来源
                    positions = [owner]
                    flags["--resume"] = True
                    pre_task_line = True
                else:
                    tasks = recovery.build_recovery_summary(repo)["tasks"]
                    hint = (messages.CLI_WAKE_PRE_TASK_HINT_TASKS
                            if tasks
                            else messages.CLI_WAKE_PRE_TASK_HINT_NONE)
                    _emit({"scope": "pre_task", "action": "fired",
                           "carrier_id": carrier, "stale": True,
                           "tasks": tasks, "hint": hint})
                    return 0
            if not pre_task_line:
                tasks = recovery.build_recovery_summary(repo)["tasks"]
                hint = (messages.CLI_WAKE_PRE_TASK_HINT_TASKS if tasks
                        else messages.CLI_WAKE_PRE_TASK_HINT_NONE)
                _emit({"scope": "pre_task", "action": "fired",
                       "carrier_id": carrier, "stale": False,
                       "tasks": tasks, "hint": hint})
                return 0
        # 形态 1：plan（`wake --pre-task` 单独给出）：规划覆盖「任何
        # 分析开始之前」空窗的计时器（无任务可判，只剩预算与规划两关）。
        # 收编路径（pre_task_line 为真）不落回 plan——改道主流程按该
        # 任务的 --resume --carrier 应答
        if not pre_task_line:
            cfg = config.load_config(repo)
            from runtime.quota import resolver
            reset_at = resolver.resolve_window(repo)["reset_at"]
            plan = continuity.pre_task_plan(repo, cfg, reset_at,
                                            now=_utc_now())
            _emit(dict(plan, scope="pre_task"))
            return 0

    if len(positions) != 1:
        raise _UsageError(messages.CLI_USAGE_WAKE)
    task_id = positions[0]
    _require_task_id("wake", task_id)

    if carrier is not None and not flags.get("--resume"):
        raise ValueError(messages.CLI_WAKE_CARRIER_REQUIRES_RESUME)
    if wake_at is not None and armed is None:
        raise ValueError(messages.CLI_WAKE_AT_REQUIRES_ARMED)
    if armed is not None and wake_at is None:
        raise ValueError(messages.CLI_WAKE_ARMED_REQUIRES_WAKE_AT)
    given = [name for name in ("--resume", "--wait") if flags.get(name)]
    if armed is not None:
        given.append("--armed")
    if len(given) > 1:
        raise ValueError(messages.CLI_WAKE_FLAGS_EXCLUSIVE)

    # 形态 4：--armed <carrier_id> --wake-at <iso>（武装回执登记）：
    # 先看任务（缺任务 / 手动模式 / 等用户 / 终态报自己的错，探针先不
    # 发起），auto 模式、且不在等用户也未终结的任务才核实载体进程真的
    # 在跑（verify_carrier 开启时；absent → 拒绝登记，先照 wake 计划的
    # command 把后台命令跑起来）
    if armed is not None:
        st = state.load_state(repo, task_id)
        if st is None:
            raise ValueError(messages.CLI_TASK_MISSING % (task_id, repo))
        block_pre = st.get("resume") if isinstance(st.get("resume"), dict) \
            else {}
        # 只有 auto 模式、且不在等用户也未终结的任务登记计时器：手动模式 /
        # 等用户 / 终态的任务直接交给 task.arm_wake 报它自己的原因，不先发
        # 起进程探针（等用户期间计时器已被 --wait 清掉；终态不再登记）
        status_pre = st.get("status")
        liveness = (_verify_carrier(repo, armed)
                    if block_pre.get("mode") == "auto"
                    and status_pre != "waiting_user"
                    and status_pre not in state.TERMINAL_STATUSES
                    else None)
        st = task.arm_wake(repo, task_id, armed, wake_at)
        _emit({"task_id": task_id, "resume": st.get("resume"),
               "liveness": liveness})
        return 0

    # 形态 2：--wait（置 waiting_user；已是 waiting_user 幂等成功）。
    # 调用前读取计时中的载体 id（wake_state == "armed" 时）：输出 stop
    # 指令；盘上清理由 task.set_status 的事务内完成
    if flags.get("--wait"):
        st = state.load_state(repo, task_id)
        # M15：resume 块不是 dict（盘面损坏）时按「无计时中载体」处
        # 理—— AttributeError 退出码 1 的崩溃是缺陷；随后的领域层
        # 写入按它自己的口径拒绝损坏账本
        raw = st.get("resume") if isinstance(st, dict) else None
        block = raw if isinstance(raw, dict) else {}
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

    # 形态 3：--resume（「继续」的统一入口；带 --carrier 时按唤醒到点
    # 时任务的下一步动作计数（WORK_ACTIONS 派活 → resume）或走巡视档
    # （patrol，零计数）——载体不一致抛 ValueError 退出码 2、零计数）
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
        bad = [name for name, value in (("resume.count", count),
                                        ("resume.max", mx))
               if isinstance(value, bool) or not isinstance(value, int)]
        if bad:
            raise ValueError(messages.CLI_WAKE_RESUME_BUDGET_DAMAGED
                             % (task_id, ", ".join(bad), task_id))
        action_word = "resume"
        if carrier is not None:
            # 带载体：唤醒到点时任务的下一步动作决定计数档（WORK_
            # ACTIONS 派活动作 → resume 计数）或巡视档（其余 → patrol
            # 零消耗）；一致性校验与计数一并落账；随后的 rearm 与输出
            # 取提交后的 resume 块。等用户的任务没有已武装的载体
            # （--wait 已清掉），带旧载体 id 到点会被判为载体过期而拒
            # 绝——record_wake_fired 不做任何状态迁移
            counted = recovery.next_action(st) in continuity.WORK_ACTIONS
            st = task.record_wake_fired(repo, task_id, carrier,
                                        counted=counted)
            block = st.get("resume") if isinstance(
                st.get("resume"), dict) else {}
            action_word = "resume" if counted else "patrol"
        elif status == "waiting_user":
            # 2) 用户的「继续」不消耗自动预算：只转回 active，不计数
            st = task.set_status(repo, task_id, "active")
        elif mode == "auto" and count >= mx:
            # 3) active 的 auto 任务预算用完 ≠ 已停下等用户：停泊进
            #    waiting_user（task.set_status 事务内清掉计时中的载
            #    体）；停泊前 wake_state == "armed" → 附带停计时器的
            #    stop 指令；本分支不调用 arm_instruction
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
                "next_action": recovery.next_action(st),
            }
            if carrier_id is not None:
                payload["wake"] = {
                    "action": "stop", "carrier_id": carrier_id}
            _emit(payload)
            return 0
        elif mode == "auto" and count < mx:
            # 3) 不带载体的续跑：只有给主会话派活时才计数——在途 / 终审
            #    进行中 / 收尾在即 → patrol（不记账、不计数）
            if recovery.next_action(st) in continuity.WORK_ACTIONS:
                st = task.record_wake_resumed(repo, task_id)
                block = st.get("resume") if isinstance(
                    st.get("resume"), dict) else {}
            else:
                action_word = "patrol"
        # 再武装决策（auto 且预算有剩 → 下一条后台睡眠指令；否则
        # none / manual 或 none / budget_exhausted）。例外：任务已到
        # ready_to_finish / terminal（收尾在即）时后台计划作废——
        # 快完成的任务不需要下一条计时器
        from runtime.quota import resolver
        reset_at = resolver.resolve_window(repo)["reset_at"]
        rearm = resume.arm_instruction(
            task_id, st.get("goal"), st.get("status"), block,
            _carrier_posix(_repo_absolute(repo)),
            _carrier_posix(pathlib.Path(__file__).resolve()),
            now=_utc_now(), reset_at=reset_at,
            grace_minutes=cfg["wake_grace_minutes"],
            peak=cfg)
        if rearm.get("action") == "background" \
                and recovery.next_action(st) in (
                    recovery.NEXT_ACTION_READY_TO_FINISH,
                    recovery.NEXT_ACTION_TERMINAL):
            rearm = {"action": "none", "reason": "task_finishing"}
        payload = {
            "task_id": task_id,
            "action": action_word,
            "count": block.get("count"),
            "max": block.get("max"),
            "status": st.get("status"),
            "rearm": rearm,
            "next_action": recovery.next_action(st),
        }
        if pre_task_line:
            # 收编的任务前唤醒行：输出多带 line 键说明来源（其余形态
            # 的输出键保持原样）
            payload["line"] = "pre_task"
        _emit(payload)
        return 0

    # 形态 1：无标志（只读判定：不改动任务状态；会刷新额度窗口缓存
    # ——它调用 resolve_window，后者会写 .glm-conductor/quota-cache.
    # json）。rearm 键供应用重启后丢失后台睡眠的新会话重新武装载体：
    # decide 判为 resume_candidate 时是 arm_instruction 的结果
    # （reset_at 经 resolve_window 获取，其余参数同 --resume）；
    # waiting_user 任务不给计时器，已终结任务给 none / terminal，其
    # 余情况输出 none / manual 或 none / budget_exhausted。
    st = state.load_state(repo, task_id)
    if st is None:
        raise ValueError(messages.CLI_TASK_MISSING % (task_id, repo))
    action = resume.decide(st.get("status"), st.get("resume"))
    block = st.get("resume") if isinstance(st.get("resume"), dict) else {}
    mode = block.get("mode")
    if action == resume.ACTION_RESUME_CANDIDATE:
        cfg = config.load_config(repo)
        from runtime.quota import resolver
        reset_at = resolver.resolve_window(repo)["reset_at"]
        rearm = resume.arm_instruction(
            task_id, st.get("goal"), st.get("status"), block,
            _carrier_posix(_repo_absolute(repo)),
            _carrier_posix(pathlib.Path(__file__).resolve()),
            now=_utc_now(), reset_at=reset_at,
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
        "next_action": recovery.next_action(st),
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


def _trusted_entries_of(path):
    """用户级文件里的 trusted_workspaces 原文清单（缺失 / 文件不存在
    → 空清单；键存在但非 list → None——交由合并校验拒绝）。"""
    content = _read_config_file_object(path)
    if content is None:
        return []
    entries = content.get("trusted_workspaces")
    if entries is None:
        return []
    if not isinstance(entries, list):
        return None
    return list(entries)


def _write_trusted_workspaces(path, file_payload, trusted):
    """config set 的两步写盘（读原对象 → 校验合并后的配置 → 原子写）：
    只替换 trusted_workspaces 键，其余键原样保留；文件不存在时创建
    只含该键的对象。合并后校验非空 → ValueError（退出码 2，零写盘）。"""
    merged = copy.deepcopy(config.DEFAULTS)
    merged.update(file_payload)
    merged["trusted_workspaces"] = list(trusted)
    problems = config.validate_config(merged)
    if problems:
        raise ValueError(
            messages.CLI_CONFIG_SET_INVALID % "; ".join(problems))
    payload = dict(file_payload)
    payload["trusted_workspaces"] = list(trusted)
    _write_config_file(path, payload)


def _cmd_config_trust(action, repo):
    """config trust on|off|list [--repo <path>]：信任清单只读写用户级
    配置文件（config.user_config_path()；--user 在这里没有意义）。

    - on：把 config.canonical_workspace(--repo 的值，缺省当前目录)
      加入 trusted_workspaces；已在清单里（按 is_trusted 的规范相等
      口径）→ 不写盘；
    - off：删除与该工作区规范相等的全部条目（无条目可删 → 不写盘）；
    - list：逐条给原文 / 规范形式 / 是否存在。
    """
    user_path = config.user_config_path()
    workspace = config.canonical_workspace(repo)
    current = _trusted_entries_of(user_path)
    if current is None:
        # 键存在但形状非法：先过合并校验，如实拒绝（零写盘）
        content = _read_config_file_object(user_path) or {}
        merged = copy.deepcopy(config.DEFAULTS)
        merged.update(content)
        problems = config.validate_config(merged)
        raise ValueError(
            messages.CLI_CONFIG_SET_INVALID % "; ".join(problems))
    if action == "list":
        entries = []
        for raw in current:
            entries.append({
                "path": raw,
                "canonical": config.canonical_workspace(raw),
                "exists": os.path.exists(raw),
            })
        _emit({"scope": "user", "path": str(user_path),
               "trusted_workspaces": list(current),
               "workspaces": entries})
        return 0
    if action == "on":
        already = config.is_trusted(
            {"trusted_workspaces": current}, workspace)
        if not already:
            _write_trusted_workspaces(
                user_path, _read_config_file_object(user_path) or {},
                list(current) + [workspace])
            current = list(current) + [workspace]
        _emit({"scope": "user", "path": str(user_path),
               "workspace": workspace, "trusted": True,
               "already": already,
               "trusted_workspaces": list(current)})
        return 0
    # off：删除与该工作区规范相等的全部条目（无条目可删 → 不写盘）
    kept = [entry for entry in current
            if not isinstance(entry, str)
            or config.canonical_workspace(entry) != workspace]
    removed = len(current) - len(kept)
    if removed:
        _write_trusted_workspaces(
            user_path, _read_config_file_object(user_path) or {}, kept)
        current = kept
    _emit({"scope": "user", "path": str(user_path),
           "workspace": workspace, "trusted": False,
           "removed": removed, "trusted_workspaces": list(current)})
    return 0


def _cmd_config(args):
    """config <get|set|list|trust> [参数] [--user]：读写配置文件，让主
    会话能用一条命令按用户的话改默认值。--user 作用于用户级配置文件，
    否则作用于项目级 <repo>/.glm-conductor/config.json。

    USER_ONLY_KEYS（trusted_workspaces）只认用户级文件：项目级 set
    该键 → ValueError（消息说明该键只能在用户级设置，指向 --user 与
    `config trust`）。config trust 只操作用户级文件（--user 给出即用
    法错误），on / off 经 _write_trusted_workspaces 落盘。"""
    positions, flags, _multi = _parse_args(
        "config", args,
        value_flags=("--repo",),
        boolean_flags=("--user",),
        usage=messages.CLI_USAGE_CONFIG)
    if not positions:
        raise _UsageError(messages.CLI_USAGE_CONFIG)
    subcommand = positions[0]
    repo = _resolve_repo(flags.get("--repo"))
    if subcommand == "trust":
        # 信任清单只操作用户级文件：--user 给出即用法错误；第二参数
        # 必须是 on | off | list
        if flags.get("--user"):
            raise _UsageError(messages.CLI_USAGE_CONFIG_TRUST)
        if len(positions) != 2 or positions[1] not in ("on", "off",
                                                       "list"):
            raise _UsageError(messages.CLI_USAGE_CONFIG_TRUST)
        return _cmd_config_trust(positions[1], repo)
    if flags.get("--user"):
        path = config.user_config_path()
        scope = "user"
    else:
        path = config.project_config_path(repo)
        scope = "project"

    if subcommand == "list":
        if len(positions) != 1:
            raise _UsageError(messages.CLI_USAGE_CONFIG)
        cfg_result = config.load_config_with_sources(repo)
        _emit({
            "scope": scope,
            "path": str(path),
            "config": cfg_result["config"],
            "file": _read_config_file_object(path),
            "sources": cfg_result["sources"],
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
        cfg_result = config.load_config_with_sources(repo)
        _emit({"scope": scope, "path": str(path), "key": key,
               "value": cfg_result["config"].get(key),
               "exists": os.path.isfile(str(path)),
               "source": cfg_result["sources"].get(key, "default")})
        return 0

    if subcommand == "set":
        if len(positions) != 3:
            raise _UsageError(messages.CLI_USAGE_CONFIG_SET)
        key, raw_value = positions[1], positions[2]
        if key not in config.EDITABLE_KEYS:
            raise ValueError(
                messages.CLI_CONFIG_KEY_NOT_EDITABLE
                % (key, ", ".join(config.EDITABLE_KEYS)))
        if key in config.USER_ONLY_KEYS and scope == "project":
            # 信任清单只认用户级文件：项目级 set 按请求拒绝（零写盘）
            raise ValueError(
                messages.CLI_CONFIG_USER_ONLY_KEY % (key, path))
        # value 先按 JSON 解析（3 / true / "all" 得到对应类型），
        # 不是合法 JSON 时按原始字符串处理
        try:
            value = json.loads(raw_value)
        except ValueError:
            value = raw_value
        content = _read_config_file_object(path)
        file_payload = dict(content) if content is not None else {}
        merged = copy.deepcopy(config.DEFAULTS)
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
    raw = _agents_state_path()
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
    查 fail → 顶层 "ok": false）。ledger 检查点出 needs_migration 桶
    （最多 5 个目录名，非 0 即 warn）；writer_guard 的 detail 只报持
    有者任务；项目文件想放宽而用户级是天花板时（capped 非空）config
    检查记 warn 并点名被忽略的键；auto_approve_workflow 为 path / all
    （既不查账本也不查信任清单的宽档）时 auto_approve 检查记 warn 并
    点名档位（M10）。"""
    positions, flags, _multi = _parse_args(
        "doctor", args,
        value_flags=("--repo",),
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

    # config + auto_approve（config 失败时 auto_approve 降级为 warn）；
    # 项目文件想放宽而用户级是天花板时（capped 非空）→ config 记 warn
    # 并点名被忽略的键
    try:
        cfg_result = config.load_config_with_sources(repo)
        cfg = cfg_result["config"]
        capped = cfg_result.get("capped") or []
    except config.ConfigError as exc:
        _check("config", "fail", str(exc))
        _check("auto_approve", "warn", "unavailable: %s" % exc)
        cfg = None
    else:
        if capped:
            _check("config", "warn",
                   "merged config loaded; the project file asked for a"
                   " wider setting than the user level allows for: %s; the"
                   " user level is the ceiling" % ", ".join(capped))
        else:
            _check("config", "ok",
                   "merged config loaded (user + project layers)")
        auto_mode = str(cfg.get("auto_approve_workflow"))
        if auto_mode in ("path", "all"):
            # M10：path / all 不查账本也不查信任清单（该语义只有用户级
            # 能选）——启用期间 doctor 记 warn 并点名档位；warn 不是
            # fail（顶层 ok 不变）
            if auto_mode == "path":
                detail = ("path approves any script file inside the"
                          " repository without consulting the ledger or"
                          " the user's trust list")
            else:
                detail = ("all approves every submission without"
                          " consulting the ledger or the user's trust"
                          " list")
            _check("auto_approve", "warn", detail)
        else:
            _check("auto_approve", "ok", auto_mode)

    # ledger：非终态任务数 / corrupt 数 / needs_migration 数（corrupt
    # 或 needs_migration 非 0 → warn；needs_migration 点名目录，最多
    # 5 个）
    discovery = state.discover_tasks(repo)
    corrupt = len(discovery["corrupt"])
    needs_migration = discovery["needs_migration"]
    ledger_status = "warn" if (corrupt or needs_migration) else "ok"
    ledger_detail = (
        "%d non-terminal task(s); %d corrupt ledger(s);"
        " %d needs migration"
        % (len(discovery["active"]), corrupt, len(needs_migration)))
    if needs_migration:
        shown = [name for name, _reason in needs_migration[:5]]
        suffix = ""
        if len(needs_migration) > len(shown):
            suffix = ", +%d more" % (len(needs_migration) - len(shown))
        ledger_detail += " (%s%s)" % (", ".join(shown), suffix)
    _check("ledger", ledger_status, ledger_detail)

    # writer_guard：当前持有者或 null（信息性检查；detail 只报持有者
    # 任务——run id 已随批次事实模型退役）
    holder = writer_guard.inspect(repo)
    if holder is None:
        _check("writer_guard", "ok", "no writer guard held")
    else:
        _check("writer_guard", "ok",
               "held by task %s" % holder.get("task_id"))

    # quota：resolve_window 结果原样放入顶层 "quota"（信息性检查），
    # detail 带上家族说明该窗口属于哪个账户家族；UNKNOWN 时写明无凭证
    # 或 provider 不可达、自动续跑不会武装；skip_peak_hours 为真且当
    # 前时刻落在高峰窗口内时，detail 末尾追加高峰提示（结束时刻按
    # UTC+8 显示）
    from runtime.quota import resolver
    window = resolver.resolve_window(repo)
    if window.get("status") in (None, "UNKNOWN"):
        quota_status = "warn"
        quota_detail = ("no GLM account credential found or the provider"
                        " could not be reached; automatic resumes will not"
                        " be armed")
    else:
        quota_status = "ok"
        quota_detail = ("quota window status %r (remaining_percent %r,"
                        " family %s)"
                        % (window.get("status"),
                           window.get("remaining_percent"),
                           window.get("family")))
    if cfg is not None and cfg.get("skip_peak_hours"):
        peak_end = resume.peak_end(
            _utc_now(), cfg.get("peak_days"), cfg.get("peak_windows"))
        if peak_end is not None:
            quota_detail += ("; peak hours until %s (UTC+8), automatic"
                             " resumes wait" % peak_end.strftime("%H:%M"))
    _check("quota", quota_status, quota_detail)

    # timer_probe：起一个一次性 Python 子进程（命令行带唯一 marker），
    # 经 timer_probe.running 核实进程表能否看到命令行，三档判定：
    # 看得到 → ok（计时器进程可核实）；看不到而配置声明 verify_carrier
    # 为假 → ok（宿主声明不核实，不是待办）；看不到且核实仍开启 →
    # warn + 指引（verify_carrier 置假，否则每次载体核实都把计时器报
    # 成不在跑）。子进程起不出（OSError / TypeError / ValueError，含
    # sys.executable 报不出的解释器）不炸 doctor——child 记 None、
    # 探针照跑。本检查永不 fail——顶层 ok 不受影响
    from runtime import timer_probe
    marker = "--glm-conductor-probe-" + uuid.uuid4().hex
    child = None
    try:
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)", marker],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, TypeError, ValueError):
        # 解释器报不出 sys.executable（None）或以参数原因拒起子进程：
        # child 记 None、探针照跑——doctor 不因起不出子进程而崩溃
        child = None
    try:
        answer = timer_probe.running(marker)
    finally:
        # 子进程恒清理（探针炸掉也不残留睡眠三十秒的挂件）
        if child is not None:
            try:
                child.terminate()
            except Exception:
                pass
            try:
                child.wait(timeout=5)
            except Exception:
                pass
    probe_running = (isinstance(answer, dict)
                     and answer.get("state") == timer_probe.RUNNING)
    if probe_running:
        _check("timer_probe", "ok",
               "process table shows command lines; timer processes can be"
               " verified")
    elif isinstance(cfg, dict) and cfg.get("verify_carrier") is False:
        # 配置已声明不核实：进程表看不到也无需处理，不是待办
        _check("timer_probe", "ok",
               "this host's process table does not show command lines,"
               " and verify_carrier is off - timer processes are not"
               " checked")
    else:
        _check("timer_probe", "warn",
               "this host's process table does not show command lines;"
               " set verify_carrier to false, or every timer check reports"
               " the timer as not running")

    # agent_overrides：宿主状态文件里已退役 agent（agents/ 目录下无同
    # 名 .md，stale=true）的模型覆盖条目 → warn 并给出处理办法；另对
    # glm-reviewer 覆盖保留条件性 reviewer_override warn
    overrides = _collect_agent_overrides()
    stale_agents = sorted({entry.get("agent") for entry in overrides
                           if entry.get("stale")})
    if stale_agents:
        _check("agent_overrides", "warn",
               "%d override(s) read from the host agents state file;"
               " stale overrides for %s (these agents no longer exist in"
               " the plugin; remove their model overrides in ZCode's agent"
               " settings)"
               % (len(overrides), ", ".join(stale_agents)))
    else:
        _check("agent_overrides", "ok",
               "%d override(s) read from the host agents state file"
               % len(overrides))
    if any(entry.get("agent") == "glm-reviewer" for entry in overrides):
        _check("reviewer_override", "warn",
               "glm-reviewer has a host model override; it should"
               " follow the main session's model")

    # roles：对每个有冻结角色的未完成任务列一条冲突 / 未知（detail 英文；
    # 有条目 → warn，没有 → ok；顶层 ok 只看 fail，不受 warn 影响）
    from runtime import roles as roles_mod
    role_notes = []
    if discovery["active"]:
        # M15：角色观察穿过 start 观察的同一根——账本仓库的规范根（绑定
        # worktree 的任务其 repository.root 是 worktree，而 start 是从账本
        # 仓库的 .zcode/agents 观察的）；根与任务无关，循环外解析一次；
        # 无活动任务时不再解析（省一次 git rev-parse）
        role_root = _role_observation_root(repo)
        for name, _status in discovery["active"]:
            try:
                task_state = state.load_state(repo, name)
            except (ValueError, OSError):
                continue
            roles_block = task_state.get("roles") \
                if isinstance(task_state, dict) else None
            if not isinstance(roles_block, dict):
                continue
            for note in roles_mod.role_conflicts(
                    roles_block, **_role_conflict_paths(role_root)):
                role_notes.append("task %s: %s" % (name, note))
    if role_notes:
        _check("roles", "warn", "; ".join(role_notes))
    else:
        _check("roles", "ok", "no role conflicts or unobservable roles")

    ok = all(entry["status"] != "fail" for entry in checks)
    _emit({"ok": ok, "checks": checks, "quota": window,
           "agent_overrides": overrides})
    return 0


# ============================================================
# —— handoff ——
# ============================================================

def _cmd_handoff(args):
    """handoff [<task_id>] [--out <path>] [--json]：只读导出，供另一
    个会话或另一台机器重建下一动作。无位置参数：总览（任务条目 +
    四个桶计数）；给了任务：恰含固定小节的 Markdown。只写策略键与模
    型 id，不含任何凭证或配置值以外的敏感内容。"""
    positions, flags, _multi = _parse_args(
        "handoff", args,
        value_flags=("--out", "--repo"),
        boolean_flags=("--json",),
        usage=messages.CLI_USAGE_HANDOFF)
    if len(positions) > 1:
        raise _UsageError(messages.CLI_USAGE_HANDOFF)
    repo = _resolve_repo(flags.get("--repo"))
    json_mode = bool(flags.get("--json"))
    from runtime import recovery
    if positions:
        task_id = positions[0]
        _require_task_id("handoff", task_id)
        st = state.load_state(repo, task_id)
        if st is None:
            raise ValueError(messages.CLI_TASK_MISSING % (task_id, repo))
        if _ledger_needs_migration(st):
            # 旧账本的小节（十四键 policy 等）无从构造，按消息拒绝
            raise ValueError(messages.TASK_NEEDS_MIGRATION % task_id)
        # journal 的 task_started 里读规格引用（spec_path / spec_blob，
        # 没有则 None）；journal 是只读溯源，坏行按容错读跳过
        from runtime import journal
        spec_ref = None
        for entry in journal.read_events(repo, task_id):
            if entry.get("event") == "task_started":
                path_value = entry.get("spec_path")
                if isinstance(path_value, str) and path_value:
                    spec_ref = {"path": path_value,
                                "blob": entry.get("spec_blob")
                                if isinstance(entry.get("spec_blob"), str)
                                and entry.get("spec_blob") else None}
                break
        repository = st.get("repository") \
            if isinstance(st.get("repository"), dict) else {}
        from runtime import delivery, handoff
        effective_root = state.resolve_repository_root(st, repo)
        try:
            observed = delivery.observe(
                effective_root, base_head=repository.get("start_head"))
        except delivery.DeliveryError as exc:
            observed = {"error": str(exc)}
        try:
            commits = delivery.commit_summary(
                effective_root, repository.get("start_head"))
        except delivery.DeliveryError:
            # 观测预算耗尽 / git 故障时不阻塞整个 handoff：如实给空清单
            commits = []
        # M15：handoff 的角色观察路径与 start / status / doctor 同一套
        # （role_paths 的根与 start 同一解析——worktree 任务的交付观测
        # 仍走绑定根，角色观察不走）
        data = handoff.build_handoff(
            st, observed, spec_ref, commits,
            role_paths=_role_conflict_paths(_role_observation_root(repo)))
        if json_mode:
            content = data
        else:
            content = handoff.render_handoff_markdown(data)
    else:
        summary = recovery.build_recovery_summary(repo)
        if json_mode:
            content = {
                "tasks": summary["tasks"],
                "corrupt": summary["corrupt"],
                "needs_migration": summary["needs_migration"],
                "orphaned": summary["orphaned"],
            }
        else:
            content = _render_handoff_overview(summary)
    out_raw = flags.get("--out")
    if out_raw:
        out_path = pathlib.Path(os.path.abspath(out_raw)).resolve()
        if json_mode:
            text = json.dumps(content, ensure_ascii=False, indent=2)
        else:
            text = content
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(out_path), "w", encoding="utf-8", newline="\n") \
                as handle:
            handle.write(text + "\n")
        _emit({"task_id": positions[0] if positions else None,
               "out": out_path.as_posix(),
               "format": "json" if json_mode else "markdown"})
        return 0
    if json_mode:
        _emit({"task_id": positions[0] if positions else None,
               "handoff": content})
    else:
        _emit({"task_id": positions[0] if positions else None,
               "markdown": content})
    return 0


# ============================================================
# —— 分发与入口 ——
# ============================================================

_HANDLERS = {
    "compile": _cmd_compile,
    "config": _cmd_config,
    "doctor": _cmd_doctor,
    "finish": _cmd_finish,
    "handoff": _cmd_handoff,
    "launch": _cmd_launch,
    "reserve": _cmd_reserve,
    "result": _cmd_result,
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
      - ValueError（用法错误 / 参数值 / 领域层拒绝，含 ConfigError）
        → 2，stdout {"error": "<英文消息>"}；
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
