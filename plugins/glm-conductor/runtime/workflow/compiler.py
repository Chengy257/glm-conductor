#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3.0 原生 Workflow 编译器（编译器 2.0，P2-I）。

职责：
    compile_workflow(nodes, task_context)：把静态节点 DAG（块）确定性地
    编译为面向宿主 dynamic-workflow facade 的 TypeScript Workflow 源码
    字符串。本模块只生成源码、只做静态断言——绝不启动任何 Workflow，
    也不对生成源求值（执行是主会话的事）。

v3 编排约束（P2-I）：
    1. 阶段名用用户的语言：块的 label（缺省取 objective 折叠空白后
       前 40 字符）；阶段 phase 名 = 该阶段全部块标签按块 id 升序用
       " / " 连接；两个阶段的 phase 名相同时，从第二个起依次追加
       " (2)"、" (3)"（宿主把同名 phase 视为同一个节点）；
    2. 每个块的结果一落袋即 report(result)——工作流中途失败时已完成
       块的结果不丢；
    3. 块可声明确定性门 gate：脚本用 world.run 跑它，非零退出时把输出
       尾部交回同一个 worker 做有界重试（max_attempts 缺省 2，
       1 ≤ 值 ≤ 5）；工作流内部没有任何 reviewer 角色。

编译管线（顺序固定）：
    1. 节点先过 work_unit.validate_node（逐节点形状）与
       dependency.graph_errors（全图：重复 id / 缺失依赖 / 自依赖 /
       环），再校验 task_context（至少含 task_ref / goal / repository
       三个非空字符串），再对每个声明了 gate 的块聚合检查 gate[0]
       （编译期门安全校验：不含空白 / 不含元字符 / 不是 shell 解释器
       名）；任一错误聚合抛 WorkflowCompileError；
    2. ownership.plan_stages 规划阶段（组内 scope 两两不相交）：
       ownership 歧义 / 非法模式的冲突以 ownership.OwnershipConflictError
       原样上抛（冲突即抛，绝不猜测）；scope 明确重叠的候选被确定性
       串行（排进后续组），不是错误；
    3. 逐阶段生成：phase(标签) + 逐块 const worker_<id> = agent(...)
       声明 + await Promise.all（组内并行，.then 内 allResults 写入
       与 report(result)）+ 门循环（阶段内按 id 升序顺序执行，位于
       该阶段的 Promise.all 之后）；
    4. 终段：artifact.markdown 单页报告（各块结果汇总，首个实参是
       字面量 "report"）+ return { nodes, gate_failures }（空 DAG：
       只生成头部与 return { nodes: [], gate_failures: gateFailures }）。

生成源契约（宿主 dynamic-workflow facade；P2-I §3 逐字契约）：
    - world.run 第一实参是生成源里的字符串字面量（宿主在确认时展示
      脚本命令集）；phase 实参是字符串字面量；report 直接调用；
    - 标识符助手 _ts_ident(prefix, node_id)：prefix + "_" + node_id 的
      无歧义编码——字母与数字原样保留，其它每个字符替换为 "_" 加两位
      十六进制（ord 值），例如 a-b → worker_a_2db（a-b 与 a_b 派生的
      变量名必不相同；节点 id 格式本身由 work_unit.validate_node 限定
      为 ^[A-Za-z0-9][A-Za-z0-9-]*$）；
    - NodeResult 接口恰六字段不变（NODE_RESULT_FIELDS / STATUS_UNION）；
    - 确定性：无时间戳、无随机数；同一输入两次编译字节全等；
    - Conductor 节点 id 原样出现在 actor 标签、ask 指令与结果映射中
      （进入 // 注释前经 _comment_text 折叠空白，代码位经 _ts_string
      转义保留原文，变量名经 _ts_ident 消毒）；
    - 绝不内嵌凭证或密钥；生成源绝不出现 permit / lease / receipt
      词汇（persona 与 ask 文本同受此约束）。

依赖：
    仅 Python 3 标准库（json）+ runtime.work_unit /
    runtime.dependency / runtime.ownership / runtime.workflow.persona
    （均无 v2.3 执行面遗留）。

来源：
    .local-dev/v3/p2-i.md（v3.0 编译器 2.0）
    + docs/roadmap/V2_4_PHASE_1_NATIVE_SEMANTIC_CORE_SPEC.md §5（前身）。
"""

import json

from runtime import dependency, ownership, work_unit
from runtime.workflow.persona import (
    GATE_DEFAULT_ATTEMPTS, TEXT_WORKER_PERSONA, build_ask, build_retry_ask,
)


class WorkflowCompileError(Exception):
    """Workflow 编译的结构性错误（节点形状 / 依赖图 / task_context /
    gate 命令名非法）。

    ownership 歧义冲突不在此列——那由 ownership.plan_stages 以
    OwnershipConflictError 原样上抛（冲突即抛，本模块不转译、不吞并）。
    """


# NodeResult 接口的恰六字段（顺序即生成源中的字段声明顺序）
NODE_RESULT_FIELDS = (
    "node_id", "status", "changes", "local_checks", "reassessment", "gaps",
)
# status 的三值字面量联合（生成源原样形态）
STATUS_UNION = '"complete" | "partial" | "blocked"'
# task_context 必备键（至少含这三个非空字符串）
TASK_CONTEXT_REQUIRED_KEYS = ("task_ref", "goal", "repository")

# —— 生成源注释模板（注释位全部英文；编译产物零 CJK 脚手架） ——

# 头部横幅注释块（v3.0 起横幅带版本号，见 P2-I §3.3）
BANNER_TITLE_COMMENT = (
    "// GLM Conductor v3.0 native Workflow compilation output"
    " (runtime/workflow)")
TASK_REF_COMMENT_TEMPLATE = "// task_ref: %s"
GOAL_COMMENT_TEMPLATE = "// goal: %s"
REPOSITORY_COMMENT_TEMPLATE = "// repository: %s"
STAGE_COUNT_COMMENT_TEMPLATE = (
    "// %d node(s); %d stage(s) (stage order from ownership"
    " compile-time planning: parallel within a stage, sequential"
    " barriers between stages)")
DETERMINISTIC_COMMENT = (
    "// This output is deterministically generated: no timestamps,"
    " no randomness; two compilations of the same input are"
    " byte-identical.")
NODE_ID_TRANSPARENCY_COMMENT = (
    "// Conductor node ids appear verbatim in actor labels, "
    "ask instructions, and the results map.")

# 返回契约 / persona 来源 / 头部常量说明注释
ASK_CONTRACT_COMMENT = "// Per-node ask return contract: a structured implementation result (exactly six fields)"
PERSONA_SOURCE_COMMENT = (
    "// Text worker persona (single authoritative source: "
    "runtime/workflow/persona.py)")
GOAL_CONSTANT_COMMENT = "// Goal shown in the final report"
RESULTS_MAP_COMMENT = "// Results map for all nodes (keys = Conductor node ids verbatim)"
ALL_IDS_COMMENT = "// Node ids in ascending order"
GATE_FAILURES_COMMENT = "// Gates that still failed after their last attempt"
FINAL_REPORT_COMMENT = "// == Final report =="

# 阶段注释头 / 阶段内节点 id 连接符（v3 起阶段标签来自块 label /
# objective，经 phase("<标签>") 进入生成源；注释头仍列块 id）
STAGE_HEADER_COMMENT_TEMPLATE = "// == Stage %d: %s =="
STAGE_COMMENT_ID_SEPARATOR = ", "
# 同名阶段去重后缀（宿主把同名 phase 视为同一个节点）
PHASE_NAME_SUFFIX_TEMPLATE = "%s (%d)"

# 阶段内逐节点注释（actor 标签说明；node- 前缀 ASCII 保持内联）
NODE_COMMENT_TEMPLATE = ("// Node %s (actor label node-%s; "
                         "results map key is the node id verbatim)")

# 门注释头（命令全文与允许尝试次数）
GATE_COMMENT_TEMPLATE = "// Gate for node %s: %s (at most %d attempt(s))"

# —— 门安全校验常量（P2-I §3.6） ——

# gate[0] 命令名禁用字符（参数不受此限——参数经 _ts_string 进入数组
# 字面量，不经过 shell）
GATE_FORBIDDEN_CHARS = frozenset(";&|<>$`\\(){}[]*?!~#'\"")
# gate[0] 不得是 shell 解释器（不区分大小写，按路径最后一段比较；
# 比较前剥除一个 Windows 可执行后缀——bash.exe / sh.EXE 与 bash / sh
# 同判，绝不让带后缀的解释器溜过检查）
SHELL_INTERPRETER_NAMES = frozenset((
    "sh", "bash", "dash", "zsh", "cmd", "powershell", "pwsh"))
# 解释器判定名剥除的可执行后缀（不区分大小写）
SHELL_INTERPRETER_SUFFIXES = (".exe", ".cmd", ".bat", ".com")


# —— 序列化 / 校验小助手 ——

def _ts_string(text: str) -> str:
    """把 Python 字符串确定性地序列化为 TypeScript 字符串字面量。

    json.dumps（ensure_ascii=False）的产物是合法的 TS/JS 双引号字符串
    字面量：引号 / 反斜杠 / 控制字符被转义，其余字符原样保留——多行
    persona 与 ask 文本因此以 \\n 形式内嵌，不破坏生成源结构。
    """
    return json.dumps(text, ensure_ascii=False)


def _comment_text(value) -> str:
    """头部行注释用单行文本：折叠全部空白（换行会破坏 // 行注释）。"""
    return " ".join(str(value).split())


def _ts_ident(prefix, node_id) -> str:
    """生成源变量名：prefix + "_" + node_id 的无歧义编码——字母与数字
    原样保留，其它每个字符替换为 "_" 加两位十六进制（ord 值），
    例如 a-b → worker_a_2db。编码无歧义：任意两个不同的 node_id 派生
    出的变量名必不相同（旧实现把 a-b 与 a_b 都折叠成 worker_a_b，会
    生成重复声明让宿主类型检查失败）；node_id 非 str 时按 str() 兜底。"""
    encoded = "".join(
        char if char.isascii() and char.isalnum()
        else "_%02x" % ord(char)
        for char in str(node_id))
    return "%s_%s" % (prefix, encoded)


def _task_context_errors(task_context) -> "list[str]":
    """校验 task_context：必须是 dict 且必备键均为非空字符串。"""
    if not isinstance(task_context, dict):
        return ["task_context must be a JSON object, got %s"
                % type(task_context).__name__]
    errors = []
    for key in TASK_CONTEXT_REQUIRED_KEYS:
        value = task_context.get(key)
        if not isinstance(value, str) or value == "":
            errors.append("task_context.%s must be a non-empty string" % key)
    return errors


def _interpreter_name(command) -> str:
    """shell 解释器判定名：命令名按路径最后一段小写化，并剥除一个
    Windows 可执行后缀（.exe/.cmd/.bat/.com，不区分大小写）——
    bash.exe / sh.EXE 与 bash / sh 同判。"""
    name = command.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in SHELL_INTERPRETER_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _gate_command_errors(node) -> "list[str]":
    """编译期门安全校验（P2-I §3.6）：对声明了 gate 的块聚合检查
    gate[0]。形状非法（非数组 / 空数组 / 首项非字符串）时返回空——
    那些错误已由 validate_node 聚合报告，此处只补安全维度：
      - 不得含空白字符；
      - 不得含 GATE_FORBIDDEN_CHARS 中任何一个字符；
      - 不得是 shell 解释器（不区分大小写，按路径最后一段比较，
        Windows 可执行后缀在比较前剥除，见 _interpreter_name）。
    任一违反 → 错误消息含节点 id 与该命令名。
    """
    if not isinstance(node, dict):
        return []
    gate = node.get("gate")
    if not isinstance(gate, list) or not gate:
        return []
    command = gate[0]
    if not isinstance(command, str) or command == "":
        return []
    node_id = node.get("id")
    errors = []
    if any(char.isspace() for char in command):
        errors.append("node %r gate command %r must not contain whitespace"
                      % (node_id, command))
    if any(char in GATE_FORBIDDEN_CHARS for char in command):
        errors.append("node %r gate command %r must not contain shell "
                      "metacharacters" % (node_id, command))
    interpreter = _interpreter_name(command)
    if interpreter in SHELL_INTERPRETER_NAMES:
        errors.append("node %r gate command %r must not be a shell "
                      "interpreter" % (node_id, command))
    return errors


def _validate_inputs(nodes, task_context) -> None:
    """编译前校验（节点形状 → 全图 → task_context → 门安全），错误
    聚合抛出。"""
    errors = []
    if not isinstance(nodes, list):
        errors.append("nodes must be an array, got %s"
                      % type(nodes).__name__)
    else:
        for node in nodes:
            errors.extend(work_unit.validate_node(node))
            errors.extend(_gate_command_errors(node))
        errors.extend(dependency.graph_errors(nodes))
    errors.extend(_task_context_errors(task_context))
    if errors:
        raise WorkflowCompileError(
            "compile_workflow: input validation failed (%d error(s)): %s"
            % (len(errors), "; ".join(errors)))


# —— 标签 / 阶段名 ——

def _block_label(node) -> str:
    """单块的标签（用户的语言）：有 label 用 label；否则取 objective
    折叠空白后的前 40 个字符。"""
    label = node.get("label")
    if isinstance(label, str) and label:
        return label
    return _comment_text(node.get("objective", ""))[:40]


def _stage_phase_names(stages, by_id) -> "list[str]":
    """各阶段的 phase 名：该阶段全部块标签（按块 id 升序）用 " / "
    连接；两个阶段的 phase 名相同时，从第二个起依次追加 " (2)"、
    " (3)"（宿主把同名 phase 视为同一个节点）。"""
    names = []
    counts = {}
    for node_ids in stages:
        base = " / ".join(_block_label(by_id[nid])
                          for nid in sorted(node_ids))
        count = counts.get(base, 0) + 1
        counts[base] = count
        if count == 1:
            names.append(base)
        else:
            names.append(PHASE_NAME_SUFFIX_TEMPLATE % (base, count))
    return names


# —— 代码生成 ——

def _emit_gate(node, task_context) -> "list[str]":
    """生成一个块的确定性门循环（P2-I §3.4 逐字形态）。

    world.run 跑 gate（第一实参是字符串字面量），非零退出时把输出尾部
    （stdout 尾 2000 字符 + stderr 尾 4000 字符）交回同一个 worker 有界
    重试；超过次数上限把 "<id>: exit code <n>" 记入 gateFailures。
    max_attempts 缺省为 GATE_DEFAULT_ATTEMPTS（validate_node 已保证
    1 ≤ 值 ≤ 5）。
    """
    node_id = node["id"]
    gate = node.get("gate") or []
    attempts = node.get("max_attempts")
    if isinstance(attempts, bool) or not isinstance(attempts, int) \
            or attempts < 1:
        attempts = GATE_DEFAULT_ATTEMPTS
    worker_ident = _ts_ident("worker", node_id)
    gate_ident = _ts_ident("gate", node_id)
    attempt_ident = _ts_ident("attempt", node_id)
    retry_ident = _ts_ident("retry", node_id)
    command = gate[0]
    args = list(gate[1:])
    retry_ask = build_retry_ask(node, task_context)
    lines = []
    lines.append(GATE_COMMENT_TEMPLATE
                 % (_comment_text(node_id),
                    _comment_text(" ".join(str(item) for item in gate)),
                    attempts))
    lines.append("for (let %s = 1; %s <= %d; %s++) {"
                 % (attempt_ident, attempt_ident, attempts, attempt_ident))
    lines.append("  const %s = await world.run(%s, [%s], "
                 "{ output: { tail: 16384 } });"
                 % (gate_ident, _ts_string(command),
                    ", ".join(_ts_string(item) for item in args)))
    lines.append("  if (%s.exitCode === 0) break;" % gate_ident)
    lines.append("  if (%s === %d) { gateFailures.push(%s + %s.exitCode); "
                 "break; }"
                 % (attempt_ident, attempts,
                    _ts_string("%s: exit code " % node_id), gate_ident))
    lines.append("  log(%s + %s + %s);"
                 % (_ts_string("Gate failed for node %s (attempt "
                               % node_id),
                    attempt_ident,
                    _ts_string(" of %d); handing the output back to the "
                               "same worker" % attempts)))
    lines.append("  const %s = await %s.ask<NodeResult>(%s + "
                 "%s.stdout.slice(-2000) + %s + %s.stderr.slice(-4000) + "
                 "%s);"
                 % (retry_ident, worker_ident,
                    _ts_string(retry_ask["prefix"]), gate_ident,
                    _ts_string(retry_ask["separator"]), gate_ident,
                    _ts_string(retry_ask["suffix"])))
    lines.append("  allResults[%s] = %s;"
                 % (_ts_string(node_id), retry_ident))
    lines.append("  report(%s);" % retry_ident)
    lines.append("}")
    return lines


def _emit_stage(stage_number, node_ids, by_id, task_context,
                phase_name) -> "list[str]":
    """生成一个阶段的代码（P2-I §3.4 逐字形态）：phase 标记 + 逐块
    agent 声明 + await Promise.all（组内每块恰一个 ask，.then 内写入
    结果映射并 report）+ 声明了 gate 的块的门循环（按 id 升序顺序
    执行，位于该阶段的 Promise.all 之后）。

    节点 id / actor 标签进入本函数生成的 // 注释前一律经 _comment_text
    折叠空白；代码位（actor 名 / 结果映射键 / phase 名 / ask 文本）经
    _ts_string 转义保留原文；变量名经 _ts_ident 消毒（节点 id 可含
    "-"）。"""
    ordered = sorted(node_ids)
    lines = []
    lines.append(STAGE_HEADER_COMMENT_TEMPLATE
                 % (stage_number,
                    STAGE_COMMENT_ID_SEPARATOR.join(
                        _comment_text(nid) for nid in ordered)))
    lines.append("phase(%s);" % _ts_string(phase_name))
    lines.append("")
    for node_id in ordered:
        lines.append(NODE_COMMENT_TEMPLATE
                     % (_comment_text(node_id), _comment_text(node_id)))
        lines.append("const %s = agent(%s, persona);"
                     % (_ts_ident("worker", node_id),
                        _ts_string("node-%s" % node_id)))
    lines.append("")
    lines.append("await Promise.all([")
    for node_id in ordered:
        instruction = build_ask(by_id[node_id], task_context)
        lines.append("  " + NODE_COMMENT_TEMPLATE
                     % (_comment_text(node_id), _comment_text(node_id)))
        lines.append("  %s.ask<NodeResult>(%s)"
                     ".then((result: NodeResult): void => "
                     "{ allResults[%s] = result; report(result); }),"
                     % (_ts_ident("worker", node_id),
                        _ts_string(instruction),
                        _ts_string(node_id)))
    lines.append("]);")
    for node_id in ordered:
        gate = by_id[node_id].get("gate")
        if isinstance(gate, list) and gate:
            lines.extend(_emit_gate(by_id[node_id], task_context))
    return lines


def _emit_final_report(all_ids) -> "list[str]":
    """生成终段（P2-I §3.5）：把各块结果汇总成用户可打开的单页
    artifact.markdown 报告（首个实参是字面量 "report"），随后聚合
    return { nodes, gate_failures }。"""
    lines = [FINAL_REPORT_COMMENT]
    lines.append('const reportLines: string[] = ["# " + goal, ""];')
    lines.append("for (const nodeId of allIds) {")
    lines.append("  const result: NodeResult = allResults[nodeId];")
    lines.append('  reportLines.push("## " + nodeId + " - " + '
                 "result.status);")
    lines.append('  reportLines.push("");')
    lines.append('  reportLines.push("changes: " + '
                 '(result.changes.length === 0 ? "none" : '
                 "result.changes.join(\", \")));")
    lines.append('  reportLines.push("checks: " + '
                 '(result.local_checks.length === 0 ? "none" : '
                 'result.local_checks.join(" | ")));')
    lines.append('  reportLines.push("gaps: " + '
                 '(result.gaps.length === 0 ? "none" : '
                 'result.gaps.join(" | ")));')
    lines.append('  if (result.reassessment !== "") { '
                 'reportLines.push("reassessment: " + '
                 'result.reassessment); }')
    lines.append('  reportLines.push("");')
    lines.append("}")
    lines.append('reportLines.push("gate failures: " + '
                 '(gateFailures.length === 0 ? "none" : '
                 'gateFailures.join("; ")));')
    lines.append('await artifact.markdown("report", '
                 'reportLines.join("\\n"), '
                 "{ title: goal.slice(0, 60), primary: true });")
    lines.append("")
    lines.append("return { nodes: [%s], gate_failures: gateFailures };"
                 % ", ".join("allResults[%s]" % _ts_string(node_id)
                             for node_id in all_ids))
    return lines


def compile_workflow(nodes, task_context) -> str:
    """把静态节点 DAG 编译为 TypeScript Workflow 源码（返回 str）。

    - 管线与生成源契约见模块 docstring（P2-I §3 逐字契约）；
    - nodes：静态节点 dict 的数组（runtime.work_unit 形状，含 v3.0
      可选块字段 label / gate / max_attempts）；
      task_context：至少含 task_ref / goal / repository 三个非空字符串
      的 dict（多余键忽略，向前兼容）；
    - 确定性：同一输入两次调用返回逐字节相同的字符串；
    - 错误：形状 / 图 / task_context / 门命令名非法 →
      WorkflowCompileError（聚合英文消息）；ownership 歧义 / 非法 →
      ownership.OwnershipConflictError 原样上抛；
    - 空 DAG 允许：生成零阶段脚本，return { nodes: [],
      gate_failures: gateFailures }。
    """
    _validate_inputs(nodes, task_context)
    # 冲突即抛：ownership 歧义 / 非法模式在此原样上抛 OwnershipConflictError
    stages = ownership.plan_stages(nodes)
    by_id = {}
    for node in nodes:
        by_id[node["id"]] = node  # id 唯一性已由图校验保证
    all_ids = sorted(by_id)
    phase_names = _stage_phase_names(stages, by_id)

    lines = []
    lines.append("// " + "=" * 60)
    lines.append(BANNER_TITLE_COMMENT)
    lines.append(TASK_REF_COMMENT_TEMPLATE
                 % _comment_text(task_context["task_ref"]))
    lines.append(GOAL_COMMENT_TEMPLATE
                 % _comment_text(task_context["goal"]))
    lines.append(REPOSITORY_COMMENT_TEMPLATE
                 % _comment_text(task_context["repository"]))
    lines.append(STAGE_COUNT_COMMENT_TEMPLATE
                 % (len(all_ids), len(stages)))
    lines.append(DETERMINISTIC_COMMENT)
    lines.append(NODE_ID_TRANSPARENCY_COMMENT)
    lines.append("// " + "=" * 60)
    lines.append("")
    lines.append(ASK_CONTRACT_COMMENT)
    lines.append("interface NodeResult {")
    lines.append("  node_id: string;")
    lines.append("  status: %s;" % STATUS_UNION)
    lines.append("  changes: string[];")
    lines.append("  local_checks: string[];")
    lines.append("  reassessment: string;")
    lines.append("  gaps: string[];")
    lines.append("}")
    lines.append("")
    lines.append(PERSONA_SOURCE_COMMENT)
    lines.append("const persona: string = %s;"
                 % _ts_string(TEXT_WORKER_PERSONA))
    lines.append("")
    lines.append(GOAL_CONSTANT_COMMENT)
    lines.append("const goal: string = %s;"
                 % _ts_string(task_context["goal"]))
    lines.append(RESULTS_MAP_COMMENT)
    lines.append("const allResults: { [nodeId: string]: NodeResult } = {};")
    lines.append(ALL_IDS_COMMENT)
    lines.append("const allIds: string[] = [%s];"
                 % ", ".join(_ts_string(node_id) for node_id in all_ids))
    lines.append(GATE_FAILURES_COMMENT)
    lines.append("const gateFailures: string[] = [];")
    for stage_number, node_ids in enumerate(stages, start=1):
        lines.append("")
        lines.extend(_emit_stage(stage_number, node_ids, by_id, task_context,
                                 phase_names[stage_number - 1]))
    if all_ids:
        lines.append("")
        lines.extend(_emit_final_report(all_ids))
    else:
        lines.append("")
        lines.append("return { nodes: [], gate_failures: gateFailures };")
    return "\n".join(lines) + "\n"
