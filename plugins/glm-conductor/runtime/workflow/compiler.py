#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3.2 原生 Workflow 编译器（编译器 3）。

职责：
    compile_workflow(nodes, task_context, *, max_gate_attempts=None)：
    把静态节点 DAG（块）确定性地编译为面向宿主 dynamic-workflow
    facade 的 TypeScript Workflow 源码字符串。本模块只生成源码、只做
    静态断言——绝不启动任何 Workflow，也不对生成源求值（执行是主会
    话的事）。

v3.2 编排约束：
    1. 阶段名用用户的语言：块的 label（缺省取 objective 折叠空白后的
       前 40 个字符，落在词中间时退到词边界）；阶段 phase 名 = 该阶段
       全部块标签按块 id 升序用
       " / " 连接；两个阶段的 phase 名相同时，从第二个起依次追加
       " (2)"、" (3)"（宿主把同名 phase 视为同一个节点）；
    2. 每块的结果一落袋即 report(result)——工作流中途失败时已完成
       块的结果不丢；
    3. 依赖成功门：块的全部 depends_on 必须 status == "complete" 且
       gate 为 "passed" | "not_applicable"，否则该块以 skipped_
       dependency 收场（gate 为 "not_applicable"、gate_attempts 为 0、
       gaps 逐条记每个不满足的上游），不创建 agent、不发 ask；传递
       依赖由后续阶段的同一判定自然传播；
    4. 结果契约分两层：worker 的 ask 返回 WorkerResult（恰六字段，
       worker 不报告 gate），脚本在其上补 gate / gate_attempts 与两个
       失败类状态值合成 NodeResult（worker 不知道的 gate 判定只由
       脚本做：world.run 的退出码）；
    5. 块可声明确定性门 gate：脚本用 world.run 跑它，抛出（spawn 失败
       / 超时）→ gate "error"、块 failed，不生成假成功；非零退出时把
       输出尾部（经 typeof 守卫读取，非字符串按空串）交回同一个 worker
       做有界重试，重试 ask 包在自己的 try / catch 里——重试失败只记
       gate "failed"、本次序号、一条 gap 与一条 gate 失败并 report 后
       跳出，节点已写入的结果不被抹掉；耗尽后 gate "failed"、块
       failed；通过则 gate "passed"、gate_attempts 记通过序号；门循环
       的三个终态分支（抛出 / 通过 / 耗尽）在跳出前都 report，观察者
       看到的不再是门前的旧状态；每块尝试次数 = min(块显式
       max_attempts（缺省 2），编译入口 max_gate_attempts)；工作流
       内部没有任何 reviewer 角色。

编译管线（顺序固定）：
    1. 节点先过 work_unit.validate_node（逐节点形状）与
       dependency.graph_errors（全图：重复 id / 缺失依赖 / 自依赖 /
       环），再校验 task_context（至少含 task_ref / goal / repository
       三个非空字符串；可选 restrictions 必须是非空字符串数组），再
       校验 max_gate_attempts（None 或 1–5 的 int，bool 不算），再对
       每个声明了 gate 的块聚合检查 gate[0]（编译期门安全校验：不含
       空白 / 不含元字符 / 不是 shell 解释器名）；任一错误聚合抛
       WorkflowCompileError；
    2. ownership.plan_stages 规划阶段（组内 scope 两两不相交）：
       ownership 歧义 / 非法模式的冲突以 ownership.OwnershipConflict
       Error 原样上抛（冲突即抛，绝不猜测）；scope 明确重叠的候选被
       确定性串行（排进后续组），不是错误；
    3. 逐阶段生成：phase(标签) + await Promise.all（组内每块恰一个
       异步箭头函数成员：依赖成功门 → agent 声明 → ask（try / catch）
       → 结果写入与 report → 声明了门的块的门循环；成员内部捕获一切
       异常，兄弟块不受影响）；
    4. 终段：artifact.markdown 单页报告（各块结果汇总，含每块的
       gate 行）+ return { nodes, gate_failures }（空 DAG：只生成头
       部与 return { nodes: [], gate_failures: gateFailures }）。

生成源契约（宿主 dynamic-workflow facade）：
    - world.run 第一实参是生成源里的字符串字面量（宿主在确认时展示
      脚本命令集）；phase 实参是字符串字面量；report 直接调用；
    - 标识符助手 _ts_ident(prefix, node_id)：prefix + "_" + node_id 的
      无歧义编码——字母与数字原样保留，其它每个字符替换为 "_" 加两位
      十六进制（ord 值），例如 a-b → worker_a_2db（a-b 与 a_b 派生的
      变量名必不相同；节点 id 格式本身由 work_unit.validate_node 限定
      为 ^[A-Za-z0-9][A-Za-z0-9-]*\\Z）；
    - WorkerResult（恰六字段）与 NodeResult（恰八字段）是两个普通
      interface（NODE_RESULT_FIELDS / STATUS_UNION / GATE_UNION /
      WORKER_STATUS_UNION 常量是生成源文本的单一出处）；gate 的判定
      只由脚本做（world.run 的退出码），worker 不报告 gate；
    - 确定性：无时间戳、无随机数；同一输入两次编译字节全等；
    - Conductor 节点 id 原样出现在 actor 标签、ask 指令与结果映射中
      （进入 // 注释前经 _comment_text 折叠空白，代码位经 _ts_string
      转义保留原文，变量名经 _ts_ident 消毒）；
    - 绝不内嵌凭证或密钥；生成源绝不出现 permit / lease / receipt
      词汇（persona 与 ask 文本同受此约束）。

依赖：
    仅 Python 3 标准库（json）+ runtime.work_unit /
    runtime.dependency / runtime.ownership / runtime.workflow.persona
    （全部为编译期纯函数设施）。

"""

import json

from runtime import dependency, ownership, work_unit
from runtime.workflow.persona import (
    GATE_DEFAULT_ATTEMPTS, TEXT_WORKER_PERSONA, build_ask, build_retry_ask,
)


class WorkflowCompileError(Exception):
    """Workflow 编译的结构性错误（节点形状 / 依赖图 / task_context /
    max_gate_attempts / gate 命令名非法）。

    ownership 歧义冲突不在此列——那由 ownership.plan_stages 以
    OwnershipConflictError 原样上抛（冲突即抛，本模块不转译、不吞并）。
    """


# WorkerResult 接口的恰六字段（顺序即生成源中的字段声明顺序）
WORKER_RESULT_FIELDS = (
    "node_id", "status", "changes", "local_checks", "reassessment", "gaps",
)
# NodeResult 接口的恰八字段（顺序即生成源中的字段声明顺序）
NODE_RESULT_FIELDS = (
    "node_id", "status", "gate", "gate_attempts", "changes",
    "local_checks", "reassessment", "gaps",
)
# status / gate 的 TS 字面量联合（生成源原样形态；单一出处）
STATUS_UNION = ('"complete" | "partial" | "blocked" | "failed" | '
                '"skipped_dependency"')
WORKER_STATUS_UNION = '"complete" | "partial" | "blocked"'
GATE_UNION = '"passed" | "failed" | "error" | "not_applicable"'
# task_context 必备键（至少含这三个非空字符串）
TASK_CONTEXT_REQUIRED_KEYS = ("task_ref", "goal", "repository")
# 接口字段类型表（status / gate 之外的固定类型；status / gate 用上面的
# 联合常量）
_FIELD_TYPES = {
    "node_id": "string",
    "gate_attempts": "number",
    "changes": "string[]",
    "local_checks": "string[]",
    "reassessment": "string",
    "gaps": "string[]",
}

# —— 生成源注释模板（注释位全部英文；编译产物零 CJK 脚手架） ——

# 头部横幅注释块
BANNER_TITLE_COMMENT = (
    "// GLM Conductor native Workflow compilation output"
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
ASK_CONTRACT_COMMENT = (
    "// Per-node result contract: the worker's ask returns a WorkerResult"
    " self-report (exactly six fields); the script synthesizes the"
    " workflow-facing NodeResult on top of it (adds the gate conclusion"
    " and the two failure statuses). The worker never reports gate.")
PERSONA_SOURCE_COMMENT = (
    "// Text worker persona (single authoritative source: "
    "runtime/workflow/persona.py)")
GOAL_CONSTANT_COMMENT = "// Goal shown in the final report"
RESULTS_MAP_COMMENT = "// Results map for all nodes (keys = Conductor node ids verbatim)"
ALL_IDS_COMMENT = "// Node ids in ascending order"
GATE_FAILURES_COMMENT = "// Gates that still failed after their last attempt"
FINAL_REPORT_COMMENT = "// == Final report =="

# 阶段注释头 / 阶段内节点 id 连接符（阶段标签来自块 label / objective，
# 经 phase("<标签>") 进入生成源；注释头仍列块 id）
STAGE_HEADER_COMMENT_TEMPLATE = "// == Stage %d: %s =="
STAGE_COMMENT_ID_SEPARATOR = ", "
# 同名阶段去重后缀（宿主把同名 phase 视为同一个节点）
PHASE_NAME_SUFFIX_TEMPLATE = "%s (%d)"

# 阶段内逐节点注释（actor 标签说明；node- 前缀 ASCII 保持内联）
NODE_COMMENT_TEMPLATE = ("// Node %s (actor label node-%s; "
                         "results map key is the node id verbatim)")

# 门注释头（命令全文与允许尝试次数）
GATE_COMMENT_TEMPLATE = "// Gate for node %s: %s (at most %d attempt(s))"

# 成员体的依赖成功门注释（说明阶段顺序保证 allResults[dep] 已含上游
# 的最终 status 与 gate 结论——下游块读到的就是终态）
DEPENDENCY_GATE_COMMENT = (
    "// Dependency success gate: upstream stages finish before this"
    " stage, so allResults already carries each dependency's final"
    " status and gate conclusion; the block runs only when every"
    ' in-batch dependency reported status "complete" and gate'
    ' "passed" or "not_applicable".')

# 成员体的兜底捕获注释（成员内部捕获一切异常，兄弟块不受影响）
MEMBER_CATCH_COMMENT = (
    "// Any other failure inside this member is caught here so sibling"
    " members are unaffected; the block is recorded as failed with the"
    " error message.")

# —— 门安全校验常量 ——

# gate[0] 命令名禁用字符（参数不受此限——参数经 _ts_string 进入数组
# 字面量，不经过 shell）
GATE_FORBIDDEN_CHARS = frozenset(";&|<>$`\\(){}[]*?!~#'\"")
# gate[0] 不得是 shell 解释器（不区分大小写，按路径最后一段比较；
# 比较前剥除一个 Windows 可执行后缀——bash.exe / sh.EXE 与 bash / sh
# 同判，绝不让带后缀的解释器溜过检查）。名单是护栏，不是安全边界：
# gate 由主会话编写、本就运行仓库自己的代码，解释器黑名单不可能
# 完备（awk 的程序是位置参数、"-c"..." 可写成连写、-m 与脚本文件
# 即整个程序），这里只拦明显不应经 shell 放行的解释器。
SHELL_INTERPRETER_NAMES = frozenset((
    "sh", "bash", "dash", "zsh", "cmd", "powershell", "pwsh",
    "csh", "tcsh", "ksh", "fish", "ash", "busybox"))
# 解释器判定名剥除的可执行后缀（不区分大小写）
SHELL_INTERPRETER_SUFFIXES = (".exe", ".cmd", ".bat", ".com")


# —— 序列化 / 校验小助手 ——

def _ts_string(text: str) -> str:
    """把 Python 字符串确定性地序列化为 TypeScript 字符串字面量。

    json.dumps（ensure_ascii=False）的产物是合法的 TS/JS 双引号字符串
    字面量：引号 / 反斜杠 / 控制字符被转义，其余字符原样保留——多行
    persona 与 ask 文本因此以 \\n 形式内嵌，不破坏生成源结构。
    U+2028 / U+2029 是 JSON 字符串里的合法字符，但在 ES2019 之前的
    JavaScript 字符串字面量里非法（裸出现会被解析器当成行终止符，
    字面量断成语法错误），故单独转义为 \\u2028 / \\u2029。
    """
    return (json.dumps(text, ensure_ascii=False)
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029"))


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
    """校验 task_context：必须是 dict 且必备键均为非空字符串；可选
    restrictions 必须是非空字符串数组（可省略 / 空列表）。"""
    if not isinstance(task_context, dict):
        return ["task_context must be a JSON object, got %s"
                % type(task_context).__name__]
    errors = []
    for key in TASK_CONTEXT_REQUIRED_KEYS:
        value = task_context.get(key)
        if not isinstance(value, str) or value == "":
            errors.append("task_context.%s must be a non-empty string" % key)
    restrictions = task_context.get("restrictions")
    if restrictions is not None:
        if not isinstance(restrictions, list):
            errors.append(
                "task_context.restrictions must be an array of non-empty"
                " strings, got %s" % type(restrictions).__name__)
        else:
            for index, item in enumerate(restrictions):
                if not isinstance(item, str) or item == "":
                    errors.append(
                        "task_context.restrictions[%d] must be a"
                        " non-empty string" % index)
    return errors


def _max_gate_attempts_errors(value) -> "list[str]":
    """校验 max_gate_attempts：None 或 1–5 的 int（bool 不算）。"""
    if value is None:
        return []
    if isinstance(value, bool) or not isinstance(value, int) \
            or value < 1 or value > 5:
        return ["max_gate_attempts must be None or an integer between"
                " 1 and 5, got %s" % type(value).__name__]
    return []


def _validate_inputs(nodes, task_context, max_gate_attempts=None) -> None:
    """编译前校验（节点形状 → 全图 → task_context → max_gate_attempts
    → 门安全），错误聚合抛出。"""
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
    errors.extend(_max_gate_attempts_errors(max_gate_attempts))
    if errors:
        raise WorkflowCompileError(
            "compile_workflow: input validation failed (%d error(s)): %s"
            % (len(errors), "; ".join(errors)))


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
    """编译期门安全校验：对声明了 gate 的块聚合检查 gate[0]。形状
    非法（非数组 / 空数组 / 首项非字符串）时返回空——那些错误已由
    validate_node 聚合报告，此处只补安全维度：
      - 不得含空白字符；
      - 不得含 GATE_FORBIDDEN_CHARS 中任何一个字符；
      - 不得是 shell 解释器（不区分大小写，按路径最后一段比较，
        Windows 可执行后缀在比较前剥除，见 _interpreter_name）。
        名单是护栏而非安全边界——gate 由主会话编写、本就运行仓库
        自己的代码，黑名单只拦明显不应经 shell 放行的解释器
        （SHELL_INTERPRETER_NAMES）。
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


# —— 标签 / 阶段名 ——

def _block_label(node) -> str:
    """单块的标签（用户的语言）：有 label 用 label（原样，不受缺省
    规则影响）；否则取 objective 折叠空白后的文本——长度不超过 40
    原样返回；超过 40 截前 40 个字符，截点落在词中间（第 40 与第 41
    个字符都不是空白）时退到这 40 个字符里最后一个空白之前并去除首
    尾空白，退到空（第一个词本身超过 40 个字符）则硬截前 40 个字符，
    不加省略号；第 40 或第 41 个字符是空白时同样去除首尾空白收尾。
    同样的输入永远得到同样的产物（编译逐字节可复现）。"""
    label = node.get("label")
    if isinstance(label, str) and label:
        return label
    folded = _comment_text(node.get("objective", ""))
    if len(folded) <= 40:
        return folded
    head = folded[:40]
    if not head[-1].isspace() and not folded[40].isspace():
        # 截在词中间：退到这 40 个字符里最后一个空白之前（折叠后空白
        # 只可能是单个空格）；退到空 → 第一个词本身超过 40 个字符，
        # 硬截前 40 个字符，不加省略号
        space = head.rfind(" ")
        cut = head[:space] if space >= 0 else ""
        cut = cut.strip()
        if not cut:
            return head
        return cut
    # 第 40 或第 41 个字符是空白：截点不在词中间，去除首尾空白收尾
    return head.strip()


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

def _interface_lines(name, fields, status_union) -> "list[str]":
    """TS interface 声明行：字段顺序即 fields 顺序；status / gate 用
    联合常量，其余字段查 _FIELD_TYPES。"""
    lines = ["interface %s {" % name]
    for field in fields:
        if field == "status":
            lines.append("  status: %s;" % status_union)
        elif field == "gate":
            lines.append("  gate: %s;" % GATE_UNION)
        else:
            lines.append("  %s: %s;" % (field, _FIELD_TYPES[field]))
    lines.append("}")
    return lines


def _effective_gate_attempts(node, max_gate_attempts) -> int:
    """每块的门尝试次数：块显式 max_attempts（缺失 / 非法取缺省值
    GATE_DEFAULT_ATTEMPTS）与编译入口 max_gate_attempts 上限取较小
    值——块显式值优先，但不超过这个上限。"""
    attempts = node.get("max_attempts")
    if isinstance(attempts, bool) or not isinstance(attempts, int) \
            or attempts < 1:
        attempts = GATE_DEFAULT_ATTEMPTS
    if max_gate_attempts is not None and attempts > max_gate_attempts:
        attempts = max_gate_attempts
    return attempts


def _node_deps(node) -> "list[str]":
    """块的批内依赖 id 清单（depends_on 容错读取：缺失 / 非法 → 空；
    顺序去重（与 dependency._dep_list 同一口径）——depends_on 重复
    同一 id 时依赖判定与 skipped gap 只生成一次。"""
    deps = node.get("depends_on")
    if not isinstance(deps, list):
        return []
    return list(dict.fromkeys(
        dep for dep in deps if isinstance(dep, str) and dep != ""))


def _skipped_result_line(ident, key, gaps_source) -> str:
    """skipped_dependency 结果对象字面量行（gaps 来自依赖判定清单）。"""
    return ('        const %s: NodeResult = { node_id: %s, status: '
            '"skipped_dependency", gate: "not_applicable", gate_attempts:'
            ' 0, changes: [], local_checks: [], reassessment: "", gaps:'
            ' %s };' % (ident, key, gaps_source))


def _failed_result_line(ident, key, indent) -> str:
    """worker 通道失败的结果对象字面量行（ask 抛出 / 被拒 / 成员内
    其余异常的统一兜底形状）。"""
    return ('%sconst %s: NodeResult = { node_id: %s, status: "failed", '
            'gate: "not_applicable", gate_attempts: 0, changes: [], '
            'local_checks: [], reassessment: "", gaps: ["worker failed: "'
            ' + String(error)] };' % (indent, ident, key))


def _emit_dep_gate(node) -> "list[str]":
    """生成一个块的依赖成功门（成员体内、agent 声明之前）：全部
    depends_on 必须 status == "complete" 且 gate 为 "passed" |
    "not_applicable"；任一不满足 → 写入 skipped_dependency 结果并
    report 后 return——不创建 agent、不发 ask。gaps 逐条记每个不满足
    的上游（"skipped: <dep> status=<…> gate=<…>"，运行时从 allResults
    取值）。没有 depends_on 的块不生成这段判定。"""
    node_id = node["id"]
    key = _ts_string(node_id)
    skipped_deps_ident = _ts_ident("skippedDeps", node_id)
    skipped_ident = _ts_ident("skipped", node_id)
    lines = []
    lines.append("      " + DEPENDENCY_GATE_COMMENT)
    lines.append("      const %s: string[] = [];" % skipped_deps_ident)
    for dep in _node_deps(node):
        dep_key = _ts_string(dep)
        lines.append(
            '      if (allResults[%s].status !== "complete" '
            '|| (allResults[%s].gate !== "passed" '
            '&& allResults[%s].gate !== "not_applicable")) {'
            % (dep_key, dep_key, dep_key))
        lines.append(
            "        %s.push(%s + allResults[%s].status + %s"
            " + allResults[%s].gate);"
            % (skipped_deps_ident,
               _ts_string("skipped: %s status=" % dep), dep_key,
               _ts_string(" gate="), dep_key))
        lines.append("      }")
    lines.append("      if (%s.length > 0) {" % skipped_deps_ident)
    lines.append(_skipped_result_line(skipped_ident, key,
                                      skipped_deps_ident))
    lines.append("        allResults[%s] = %s;" % (key, skipped_ident))
    lines.append("        report(%s);" % skipped_ident)
    lines.append("        return;")
    lines.append("      }")
    return lines


def _emit_gate(node, task_context, max_gate_attempts) -> "list[str]":
    """生成一个块的确定性门循环（成员体内、结果写入与 report 之后）。

    world.run 跑 gate（第一实参是字符串字面量），包在 try / catch 里，
    每个终态分支在跳出前 report，观察者不会停在门前的旧状态：
      - 抛出（spawn 失败 / 超时）→ gate "error"、块 status "failed"、
        "<id>: gate error: <消息>" 进 gateFailures、report 后跳出
        （gate_attempts 保持写入时的 0——出错的这次尝试没有产出门
        结论）；
      - 非零退出且未到上限 → 先经 typeof 守卫读输出（stdout / stderr
        任一非字符串按空串，绝不裸 slice 空值），再把输出尾部交回同一个
        worker 重试（ask 返回 WorkerResult）——重试 ask 包在自己的
        try / catch 里：抛出时块 gate "failed"、status "failed"、
        gate_attempts 记本次序号、一条 gap 与
        "<id>: gate retry error: <消息>" 进 gateFailures，report 后
        跳出（节点已写入的结果不被成员兜底 catch 抹掉）；成功时用重试
        结果覆盖 allResults 的六个自述字段（gate 两个字段等循环结束
        再定）并 report；
      - 最后一次仍非零 → gate "failed"、块 status "failed"、
        gate_attempts 记上限、"<id>: exit code <n>" 进 gateFailures、
        report 后跳出；
      - 通过 → gate "passed"、gate_attempts 记这一次的序号、report 后
        跳出；status 保持 worker 的自述。
    max_attempts 取 _effective_gate_attempts（validate_node 已保证块
    显式值 1 ≤ 值 ≤ 5）。
    """
    node_id = node["id"]
    gate = node.get("gate") or []
    attempts = _effective_gate_attempts(node, max_gate_attempts)
    key = _ts_string(node_id)
    worker_ident = _ts_ident("worker", node_id)
    gate_ident = _ts_ident("gate", node_id)
    attempt_ident = _ts_ident("attempt", node_id)
    retry_ident = _ts_ident("retry", node_id)
    command = gate[0]
    args = list(gate[1:])
    retry_ask = build_retry_ask(node, task_context)
    lines = []
    lines.append("      " + GATE_COMMENT_TEMPLATE
                 % (_comment_text(node_id),
                    _comment_text(" ".join(str(item) for item in gate)),
                    attempts))
    lines.append("      for (let %s = 1; %s <= %d; %s++) {"
                 % (attempt_ident, attempt_ident, attempts, attempt_ident))
    lines.append("        let %s;" % gate_ident)
    lines.append("        try {")
    lines.append("          %s = await world.run(%s, [%s], "
                 "{ output: { tail: 16384 } });"
                 % (gate_ident, _ts_string(command),
                    ", ".join(_ts_string(item) for item in args)))
    lines.append("        } catch (error) {")
    lines.append('          allResults[%s].gate = "error";' % key)
    lines.append('          allResults[%s].status = "failed";' % key)
    lines.append('          gateFailures.push(%s + String(error));'
                 % _ts_string("%s: gate error: " % node_id))
    lines.append("          report(allResults[%s]);" % key)
    lines.append("          break;")
    lines.append("        }")
    lines.append('        if (%s.exitCode === 0) {'
                 % gate_ident)
    lines.append('          allResults[%s].gate = "passed";' % key)
    lines.append("          allResults[%s].gate_attempts = %s;"
                 % (key, attempt_ident))
    lines.append("          report(allResults[%s]);" % key)
    lines.append("          break;")
    lines.append("        }")
    lines.append("        if (%s === %d) {" % (attempt_ident, attempts))
    lines.append('          allResults[%s].gate = "failed";' % key)
    lines.append('          allResults[%s].status = "failed";' % key)
    lines.append("          allResults[%s].gate_attempts = %d;"
                 % (key, attempts))
    lines.append('          gateFailures.push(%s + %s.exitCode);'
                 % (_ts_string("%s: exit code " % node_id), gate_ident))
    lines.append("          report(allResults[%s]);" % key)
    lines.append("          break;")
    lines.append("        }")
    lines.append("        log(%s + %s + %s);"
                 % (_ts_string("Gate failed for node %s (attempt "
                               % node_id),
                    attempt_ident,
                    _ts_string(" of %d); handing the output back to the "
                               "same worker" % attempts)))
    # H9：门输出经 typeof 守卫读取（非字符串按空串），绝不裸 slice
    out_ident = _ts_ident("gateout", node_id)
    err_ident = _ts_ident("gateerr", node_id)
    lines.append('        const %s: string = typeof %s.stdout === "string" '
                 '? %s.stdout : "";'
                 % (out_ident, gate_ident, gate_ident))
    lines.append('        const %s: string = typeof %s.stderr === "string" '
                 '? %s.stderr : "";'
                 % (err_ident, gate_ident, gate_ident))
    # H9：重试 ask 有自己的 try / catch——重试失败时保住节点已写入的
    # 结果（gate "failed"、本次序号、gap 与 gate 失败、report 后跳出），
    # 不让成员兜底 catch 用裸 failed 形状覆盖它
    lines.append("        let %s: WorkerResult;" % retry_ident)
    lines.append("        try {")
    lines.append("          %s = await %s.ask<WorkerResult>(%s + "
                 "%s.slice(-2000) + %s + %s.slice(-4000) + %s);"
                 % (retry_ident, worker_ident,
                    _ts_string(retry_ask["prefix"]), out_ident,
                    _ts_string(retry_ask["separator"]), err_ident,
                    _ts_string(retry_ask["suffix"])))
    lines.append("        } catch (retryError) {")
    lines.append('          allResults[%s].gate = "failed";' % key)
    lines.append('          allResults[%s].status = "failed";' % key)
    lines.append("          allResults[%s].gate_attempts = %s;"
                 % (key, attempt_ident))
    lines.append("          allResults[%s].gaps.push(%s + "
                 "String(retryError));"
                 % (key, _ts_string("gate retry could not run: ")))
    lines.append('          gateFailures.push(%s + String(retryError));'
                 % _ts_string("%s: gate retry error: " % node_id))
    lines.append("          report(allResults[%s]);" % key)
    lines.append("          break;")
    lines.append("        }")
    lines.append("        allResults[%s].node_id = %s.node_id;"
                 % (key, retry_ident))
    lines.append("        allResults[%s].status = %s.status;"
                 % (key, retry_ident))
    lines.append("        allResults[%s].changes = %s.changes;"
                 % (key, retry_ident))
    lines.append("        allResults[%s].local_checks = %s.local_checks;"
                 % (key, retry_ident))
    lines.append("        allResults[%s].reassessment = %s.reassessment;"
                 % (key, retry_ident))
    lines.append("        allResults[%s].gaps = %s.gaps;"
                 % (key, retry_ident))
    lines.append("        report(allResults[%s]);" % key)
    lines.append("      }")
    return lines


def _emit_node_member(node, task_context,
                      max_gate_attempts) -> "list[str]":
    """生成 Promise.all 的一个成员（异步箭头函数）：内部捕获一切异常
    （兄弟块不受影响），成员步骤固定——
      1. 依赖成功门（有 depends_on 的块）：不满足 → skipped_dependency
         收场，不创建 agent、不发 ask；
      2. agent 声明 + ask（try / catch：ask 抛出 / 被拒 → failed 结果
         兜底并跳过门）+ 结果补 gate 字段写入 allResults 并 report；
      3. 声明了门的块：门循环（world.run 的 try / catch）；
      4. 成员兜底 catch：其余一切异常 → failed 结果兜底。
    """
    node_id = node["id"]
    key = _ts_string(node_id)
    worker_ident = _ts_ident("worker", node_id)
    result_ident = _ts_ident("result", node_id)
    failed_ident = _ts_ident("failed", node_id)
    instruction = build_ask(node, task_context,
                            max_gate_attempts=max_gate_attempts)
    lines = []
    lines.append("  (async (): Promise<void> => {")
    lines.append("    try {")
    if _node_deps(node):
        lines.extend(_emit_dep_gate(node))
    lines.append("      const %s = agent(%s, persona);"
                 % (worker_ident, _ts_string("node-%s" % node_id)))
    lines.append("      let %s: WorkerResult;" % result_ident)
    lines.append("      try {")
    lines.append("        %s = await %s.ask<WorkerResult>(%s);"
                 % (result_ident, worker_ident, _ts_string(instruction)))
    lines.append("      } catch (error) {")
    lines.append(_failed_result_line(failed_ident, key, "        "))
    lines.append("        allResults[%s] = %s;" % (key, failed_ident))
    lines.append("        report(%s);" % failed_ident)
    lines.append("        return;")
    lines.append("      }")
    lines.append("      allResults[%s] = { node_id: %s.node_id, status: "
                 "%s.status, gate: \"not_applicable\", gate_attempts: 0, "
                 "changes: %s.changes, local_checks: %s.local_checks, "
                 "reassessment: %s.reassessment, gaps: %s.gaps };"
                 % ((key, result_ident, result_ident, result_ident,
                     result_ident, result_ident, result_ident)))
    lines.append("      report(allResults[%s]);" % key)
    gate = node.get("gate")
    if isinstance(gate, list) and gate:
        lines.extend(_emit_gate(node, task_context, max_gate_attempts))
    lines.append("    } catch (error) {")
    lines.append("      " + MEMBER_CATCH_COMMENT)
    lines.append(_failed_result_line(failed_ident, key, "      "))
    lines.append("      allResults[%s] = %s;" % (key, failed_ident))
    lines.append("      report(%s);" % failed_ident)
    lines.append("    }")
    lines.append("  })(),")
    return lines


def _emit_stage(stage_number, node_ids, by_id, task_context,
                phase_name, max_gate_attempts) -> "list[str]":
    """生成一个阶段的代码：phase 标记 + await Promise.all（组内每块
    恰一个异步箭头函数成员，按块 id 升序排列）。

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
    lines.append("await Promise.all([")
    for node_id in ordered:
        lines.append("  " + NODE_COMMENT_TEMPLATE
                     % (_comment_text(node_id), _comment_text(node_id)))
        lines.extend(_emit_node_member(by_id[node_id], task_context,
                                       max_gate_attempts))
    lines.append("]);")
    return lines


def _emit_final_report(all_ids) -> "list[str]":
    """生成终段（单页 artifact.markdown 报告 + 聚合 return）：每块在
    状态标题下增加一行 gate 结论（passed 记通过序号 / failed / error /
    not applicable）；skipped_dependency 的块经同一循环原样列出。"""
    lines = [FINAL_REPORT_COMMENT]
    lines.append('const reportLines: string[] = ["# " + goal, ""];')
    lines.append("for (const nodeId of allIds) {")
    lines.append("  const result: NodeResult = allResults[nodeId];")
    lines.append('  reportLines.push("## " + nodeId + " - " + '
                 "result.status);")
    lines.append('  if (result.gate === "passed") {')
    lines.append('    reportLines.push("gate: passed (attempt " + '
                 "result.gate_attempts + \")\");")
    lines.append('  } else if (result.gate === "failed") {')
    lines.append('    reportLines.push("gate: failed");')
    lines.append('  } else if (result.gate === "error") {')
    lines.append('    reportLines.push("gate: error");')
    lines.append("  } else {")
    lines.append('    reportLines.push("gate: not applicable");')
    lines.append("  }")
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


def compile_workflow(nodes, task_context, *, max_gate_attempts=None) -> str:
    """把静态节点 DAG 编译为 TypeScript Workflow 源码（返回 str）。

    - 管线与生成源契约见模块 docstring；
    - nodes：静态节点 dict 的数组（runtime.work_unit 形状，含可选块
      字段 label / gate / max_attempts）；
      task_context：至少含 task_ref / goal / repository 三个非空字符串
      的 dict；可选 restrictions 必须是非空字符串数组（项目策略对
      worker 的约束，逐条出现在每块 ask 文本末尾；多余键忽略，向前
      兼容）；
      max_gate_attempts：None 或 1–5 的 int（bool 不算）——每块门尝试
      次数的上限；每块尝试次数 = min(块显式 max_attempts 或缺省 2，
      max_gate_attempts)，块显式值优先，但不超过这个上限；
    - 确定性：同一输入两次调用返回逐字节相同的字符串；
    - 错误：形状 / 图 / task_context / max_gate_attempts / 门命令名
      非法 → WorkflowCompileError（聚合英文消息）；ownership 歧义 /
      非法 → ownership.OwnershipConflictError 原样上抛；
    - 空 DAG 允许：生成零阶段脚本，return { nodes: [],
      gate_failures: gateFailures }。
    """
    _validate_inputs(nodes, task_context, max_gate_attempts)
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
    lines.extend(_interface_lines("WorkerResult", WORKER_RESULT_FIELDS,
                                  WORKER_STATUS_UNION))
    lines.append("")
    lines.extend(_interface_lines("NodeResult", NODE_RESULT_FIELDS,
                                  STATUS_UNION))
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
        lines.extend(_emit_stage(stage_number, node_ids, by_id,
                                 task_context, phase_names[stage_number - 1],
                                 max_gate_attempts))
    if all_ids:
        lines.append("")
        lines.extend(_emit_final_report(all_ids))
    else:
        lines.append("")
        lines.append("return { nodes: [], gate_failures: gateFailures };")
    return "\n".join(lines) + "\n"
