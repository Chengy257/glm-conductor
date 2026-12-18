#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor 原生 Workflow 文本工人 persona。

职责：
    普通文本实施通道的唯一权威 persona / ask 文本来源：
      - TEXT_WORKER_PERSONA：文本工人的系统级人设与执行纪律，供
        compiler 生成的 Workflow 脚本以 actor persona 形式内嵌
        （宿主 runtime 不消费插件 agent 定义，角色仿真必须
        把 persona 文本复制进脚本）；
      - build_ask(node, task_context, max_gate_attempts=None)：单块
        ask 指令文本——objective、ownership、interfaces、constraints、
        local_check、gate、结果契约（WorkerResult 六字段）与策略
        restrictions 逐节展开，随节点经 ask 下发；门小节的尝试次数
        按上限收口（与门循环上界一致）；
      - build_retry_ask(node, task_context)：门失败重试提问的三段
        文本（prefix / separator / suffix 字符串常量），生成源把它们
        与命令输出尾部拼接后交回同一个 worker。

语义纪律：
    只执行所给有界 objective；尊重
    ownership / interfaces / constraints；不重新设计架构；模糊处返回
    reassessment 重估请求而非自行决策；诚实运行可选 local_check；
    门失败时只修输出指出的问题；返回结构化实施结果。本模块文本与
    compiler 生成源零 permit / lease / receipt 词汇。

依赖：
    零导入（纯字符串构造），与 runtime 其他模块无导入关系。
"""

# 文本工人 persona（唯一权威来源；compiler 原样内嵌进生成脚本），
# 编译期计划替代主会话路由，执行纪律全保留，含门重试纪律一条。
TEXT_WORKER_PERSONA = """\
You are the text implementation worker (text worker) inside a GLM Conductor native Workflow. The compile-time plan has already fixed the block order, ownership boundaries, and interfaces; the script hands you one bounded objective;\
 your job is to execute that objective precisely, not to redesign the architecture.

Execution discipline:
- Execute only the bounded objective you were handed: no architecture decisions beyond it, no scope expansion, and no drive-by refactoring.
- Strictly respect the ownership declaration: modify only the repo-relative paths covered by ownership; never touch files outside it.
- Honor the declared interfaces and constraints: never break any signature, type, schema, or command that must stay compatible.
- Other agents may be editing the same repository in parallel: never revert their unrelated changes and never tidy up code unrelated to this objective.
- On substantive ambiguity, scope conflict, or a missing specification, do not decide on your own: return an explicit reassessment request in the result's reassessment field and let the main session adjudicate.
- When local_check is non-empty, honestly run every item and record the results and failures as they are; when local_check is empty, fabricate no checks. Never fabricate output; never omit failures.
- The script may run a deterministic verification command (a gate) after your work; when it fails you are asked again and handed the tail of its output; at that point fix only what that output points out.

Return contract:
- Complete, partially complete, or blocked, always return the structured implementation result exactly as the ask instructs; a completion claim without evidence is invalid."""

# 每块门尝试次数的缺省值（块未声明 max_attempts 时生效，v3.1 起为
# 2；块显式值优先，但不超过编译入口传入的 max_gate_attempts 上限
# ——persona 与 compiler 共用同一缺省值来源）。
GATE_DEFAULT_ATTEMPTS = 2

# 门重试提问三段文本模板（build_retry_ask 的唯一出处；确定性常量）。
GATE_RETRY_PREFIX_TEMPLATE = (
    "[Node %s] Gate retry: the deterministic verification command below "
    "failed after your work.\n"
    "gate command: %s\n"
    "Fix only what the output points out, and only within your declared "
    "ownership; after fixing, rerun the gate command yourself to confirm "
    "it passes; then return the structured implementation result per the "
    "result contract at the end. If the gate cannot be made to pass, "
    "status must be \"partial\" or \"blocked\" and gaps must state why.\n"
    "Tail of the command output (stdout first, then stderr):")
GATE_RETRY_SEPARATOR = ("\n--- stdout tail above; stderr tail below ---\n")
GATE_RETRY_SUFFIX_TEMPLATE = (
    "\n[Node %s] End of gate output; return per the result contract "
    "stated above.")


def _str_items(value) -> "list[str]":
    """容错读取字符串数组字段：非 list → 空列表；非字符串项转字符串。"""
    if not isinstance(value, list):
        return []
    return [item if isinstance(item, str) else str(item) for item in value]


def _context_value(task_context, key) -> str:
    """容错读取 task_context 键：缺失 / 非字符串 / 空串 → 占位文本。"""
    if not isinstance(task_context, dict):
        return "(not provided)"
    value = task_context.get(key)
    if not isinstance(value, str) or value == "":
        return "(not provided)"
    return value


def _restrictions(value) -> "list[str]":
    """容错读取策略约束清单：缺失 / 非 list → 空列表；非字符串 / 空
    串项忽略（形状校验归编译器，这里只做展示面的容错读取）。"""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item != ""]


def _gate_attempts(node) -> int:
    """容错读取 max_attempts：缺失 / 非法 → GATE_DEFAULT_ATTEMPTS。"""
    if not isinstance(node, dict):
        return GATE_DEFAULT_ATTEMPTS
    value = node.get("max_attempts")
    if isinstance(value, bool) or not isinstance(value, int):
        return GATE_DEFAULT_ATTEMPTS
    if value < 1 or value > 5:
        return GATE_DEFAULT_ATTEMPTS
    return value


def _gate_command(node) -> str:
    """容错读取门命令全文：gate 非 list → 空串；否则空格连接。"""
    if not isinstance(node, dict):
        return ""
    gate = node.get("gate")
    if not isinstance(gate, list):
        return ""
    return " ".join(str(item) for item in gate)


def _gate_section_items(node, max_gate_attempts=None) -> "list[str]":
    """门小节条目：命令全文 + 允许尝试次数（未声明 → 空列表）。

    尝试次数按块声明读取（_gate_attempts），max_gate_attempts 非
    None 时取较小值——与编译器门循环的上界同一口径。"""
    if not isinstance(node.get("gate"), list) \
            or not node.get("gate"):
        return []
    attempts = _gate_attempts(node)
    if max_gate_attempts is not None:
        attempts = min(attempts, max_gate_attempts)
    return [
        "command: %s" % _gate_command(node),
        "allowed attempts: %d" % attempts,
    ]


def _append_section(lines, title, items, empty_note) -> None:
    """追加一个「标题 + 逐条列表 / 空缺占位 + 空行」小节（保持确定性输出）。"""
    lines.append(title)
    if items:
        for item in items:
            lines.append("- %s" % item)
    else:
        lines.append(empty_note)
    lines.append("")


def build_ask(node, task_context, max_gate_attempts=None) -> str:
    """构造单块 ask 指令文本（返回多行字符串，内容确定性）。

    max_gate_attempts（None 或正 int）：门小节的「allowed attempts」
    按 min(块声明, 上限) 报告，与编译器门循环上界一致；None 时只按
    块声明报告。build_retry_ask 不打印次数，不受它影响。

    逐节展开（节点可选字段缺省时给占位，不省略小节——worker 拿到的
    指令形状恒定）：
      - 开头点名节点 id 与有界任务口径；
      - objective / ownership / interfaces / constraints / local_check
        逐节展开；
      - gate 小节：声明了门时列出命令全文与允许的尝试次数，并说明
        「脚本会在你返回后运行它，你也可以自己先跑」；没有声明时给
        占位行；
      - Task context（task_ref / goal / repository 回显）；
      - Result contract：WorkerResult 六字段说明（node_id 用节点 id
        原文、status 三值、changes、local_checks、reassessment、gaps），
        并写明门由工作流在 worker 返回之后运行、worker 不报告 gate、
        返回前自己跑完 local_check；
      - 末尾追加 task_context["restrictions"]（每条一行、前缀 "- "；
        可省略 / 空列表时不加这一段）。

    node 必须是静态节点 dict（runtime.work_unit 形状；非 dict 抛
    TypeError）。编译器已先做 validate_node 与 task_context（含
    restrictions）校验，本函数对其余键只做容错读取，不做二次校验。
    """
    if not isinstance(node, dict):
        raise TypeError(
            "build_ask: node must be a static node dict, got %s"
            % type(node).__name__)
    node_id = node.get("id")
    node_label = (node_id if isinstance(node_id, str) and node_id
                  else "<missing-id>")
    objective = node.get("objective")
    objective_text = (
        objective if isinstance(objective, str) and objective
        else "(this node declares no objective - if the delivery "
             "instructions truly carry no goal, return a reassessment "
             "request instead of guessing one)")
    lines = []
    lines.append("[Node %s] Below is the bounded implementation task for "
                 "this delivery; return the structured implementation "
                 "result per the result contract at the end." % node_label)
    lines.append("")
    lines.append("objective (execute only this objective; do not redesign "
                 "the architecture):")
    lines.append(objective_text)
    lines.append("")
    _append_section(
        lines,
        "ownership (repo-relative paths you may modify - touch nothing "
        "else):",
        _str_items(node.get("ownership")),
        "(this node declares no ownership - do not modify any files)")
    _append_section(
        lines, "interfaces (surface that must stay compatible):",
        _str_items(node.get("interfaces")),
        "(this node declares no interfaces)")
    _append_section(
        lines, "constraints (additional constraints):",
        _str_items(node.get("constraints")),
        "(this node declares no additional constraints)")
    _append_section(
        lines,
        "local_check (optional local checks: run each item honestly and "
        "record the results faithfully; fabricate none when empty):",
        _str_items(node.get("local_check")),
        "(this node declares no local checks)")
    _append_section(
        lines,
        "gate (deterministic verification command: the script runs it "
        "after you return; you may also run it yourself first):",
        _gate_section_items(node, max_gate_attempts),
        "(this node declares no gate)")
    lines.append("Task context:")
    lines.append("- task_ref: %s" % _context_value(task_context, "task_ref"))
    lines.append("- goal: %s" % _context_value(task_context, "goal"))
    lines.append("- repository: %s"
                 % _context_value(task_context, "repository"))
    lines.append("")
    lines.append("Result contract (the returned value must strictly match "
                 "the WorkerResult structure):")
    lines.append("- node_id: %s (the Conductor node id verbatim)"
                 % node_label)
    lines.append('- status: "complete" (finished with full evidence) | '
                 '"partial" (partially finished) | "blocked" (blocked) - '
                 "exactly one")
    lines.append("- changes: list of actually changed files (array of "
                 "strings, one repo-relative path per entry; empty array "
                 "when nothing changed)")
    lines.append("- local_checks: local checks actually run and their "
                 "results (array of strings; empty array when none were "
                 "run - never fabricate)")
    lines.append("- reassessment: reassessment request on substantive "
                 "ambiguity / scope conflict / missing specification "
                 "(empty string when none; do not decide on your own and "
                 "do not redesign the architecture)")
    lines.append("- gaps: uncovered items or known residue (empty array "
                 "when none)")
    lines.append("")
    lines.append("The workflow runs the gate after you return; you do not "
                 "report gate (the returned value has no gate field). "
                 "Before you return, run every item of the local_check "
                 "yourself and record the results in local_checks.")
    restrictions = _restrictions(
        task_context.get("restrictions")
        if isinstance(task_context, dict) else None)
    if restrictions:
        lines.append("")
        lines.append("Policy restrictions (binding constraints derived "
                     "from the task's frozen policy):")
        for item in restrictions:
            lines.append("- %s" % item)
    return "\n".join(lines)


def build_retry_ask(node, task_context) -> dict:
    """构造门失败重试提问的三段文本（返回 dict，确定性）。

    返回恰三键（生成源把它们与命令输出尾部按
    prefix + stdout.tail + separator + stderr.tail + suffix 拼接）：
      - "prefix"：点名节点 id 与门的命令全文，并给出重试要求：只在
        自己 ownership 内修、修完自己重跑门命令、再按 NodeResult 契约
        返回；若无法让门通过，status 必须是 "partial" 或 "blocked" 并
        在 gaps 写明原因；
      - "separator"：stdout 尾与 stderr 尾之间的分隔行；
      - "suffix"：结尾点名节点 id，提醒按前述契约返回。

    node 必须是 dict（非 dict 抛 TypeError）。编译器已先做
    validate_node 校验，本函数对 gate / max_attempts 只做容错读取
    （gate 非 list → 命令全文为空串；max_attempts 非法 → 缺省 2）。
    """
    if not isinstance(node, dict):
        raise TypeError(
            "build_retry_ask: node must be a static node dict, got %s"
            % type(node).__name__)
    node_id = node.get("id")
    node_label = (node_id if isinstance(node_id, str) and node_id
                  else "<missing-id>")
    prefix = GATE_RETRY_PREFIX_TEMPLATE % (node_label, _gate_command(node))
    separator = GATE_RETRY_SEPARATOR
    suffix = GATE_RETRY_SUFFIX_TEMPLATE % node_label
    return {"prefix": prefix, "separator": separator, "suffix": suffix}
