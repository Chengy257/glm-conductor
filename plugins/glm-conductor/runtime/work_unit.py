#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor 静态节点数据层。

职责：
    Work Unit 只声明编译期事实（目标、依赖、所有权、接口面），
    不携带任何运行时状态：状态 / 转换表 / 重试记账 / 结果历史 /
    验证生命周期等运行时语义一概不存在——节点在编译期被规划进
    Workflow 拓扑，不存在运行中改状态的通道。本模块
    是纯数据层（零 I/O、零网络、零第三方依赖）：
      - 构造：new_node() 构造静态节点 dict（可选字段缺省空列表）；
      - 校验：validate_node() 返回英文错误列表（空列表 = 合法），
        错误路径前缀形如 node.<字段名>，聚合全部错误不短路。

静态节点形状：
      - 必填：id / objective / depends_on / ownership；
      - 可选数组：interfaces / constraints / local_check（字符串数组，
        缺省空列表，local_check 允许为空——静态声明无「必填非空」
        语义，是否执行归编译后的 Workflow 侧）；
      - 可选块字段：label（非空字符串，阶段名用用户的语言）、
        gate（命令数组，长度 ≥ 1，每项非空字符串；gate[0] 是命令名，
        其余是参数）、max_attempts（整数（bool 不算），1 ≤ 值 ≤ 5）。
        三者缺省不写入键（返回 dict 只含给出的键）。

不提供（运行时状态通道）：
    status / WU_TRANSITIONS / transition / attempt / record_attempt /
    result / verification 及任何改写这些字段的兼容 setter——本模块
    的 dict 里根本没有这些键，也不接受向其回填。

节点 id 格式（validate_node 强制）：
    id 必须匹配 ^[A-Za-z0-9][A-Za-z0-9-]*\\Z（与 runtime.state 的
    task_id 同一格式：字母或数字开头，只含字母、数字与 "-"）——
    编译器把它无歧义编码为生成源变量名（compiler._ts_ident），格式
    面在此处统一把关。

依赖：
    仅标准库 re（节点 id 格式校验），零 I/O、零网络；本模块不导入
    任何运行时执行面模块。

"""

import re

# —— 键清单常量（形状声明） ——

# 必填键（静态节点声明的事实四元组）
NODE_REQUIRED_KEYS = ("id", "objective", "depends_on", "ownership")
# 可选键（字符串数组缺省空列表；label / gate / max_attempts 为可选块字段）
NODE_OPTIONAL_KEYS = ("interfaces", "constraints", "local_check",
                      "label", "gate", "max_attempts")
# 可选字符串数组键（NODE_OPTIONAL_KEYS 的数组子集，validate_node
# 逐键复用字符串数组规则；label / gate / max_attempts 各有专属规则）
NODE_STRING_ARRAY_KEYS = ("interfaces", "constraints", "local_check")

# 节点 id 格式（与 runtime.state 的 task_id 同一正则与格式规则：
# 字母或数字开头，只含字母、数字与 "-"；锚点 \Z 与之同步：`$` 也匹配
# 尾换行之前）
_NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*\Z")

# validate_node 的 id 格式错误消息（与 task_id 的格式规则同一写法）
NODE_ID_FORMAT_MESSAGE_TEMPLATE = (
    "node.id %r does not match format ^[A-Za-z0-9][A-Za-z0-9-]*\\Z"
    " (must start with an alphanumeric and contain only "
    "alphanumerics and hyphens)")


# —— 内部消息助手 ——

def _str_list_errors(path, value):
    """校验「字符串数组」：值必须是 list 且每项为非空 str。"""
    if not isinstance(value, list):
        return ["%s must be an array" % path]
    errors = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or item == "":
            errors.append("%s[%d] must be a non-empty string"
                          % (path, index))
    return errors


def _repo_relative_errors(path, value):
    """校验「非空的仓库相对 scope 字符串数组」（ownership 专用）。

    在字符串数组规则之上追加四条：
      - 空数组报错（无文件范围的节点不可编译进 Workflow）；
      - 明显的仓库外路径（绝对路径：首字符 "/" 或 "\\"，或 Windows
        盘符前缀如 "C:/"）报错——ownership scope 必须是仓库相对；
      - NUL 字节报错（有些文件系统在 NUL 处截断路径，scope 绝不允许
        携带）；
      - 路径段恰为 ".." 报错（parent-directory 段可指向仓库外，scope
        必须落在仓库内；反斜杠写法先归一为 "/" 再判定，故 "..\\x"
        同判）。
    """
    if not isinstance(value, list):
        return ["%s must be an array" % path]
    if not value:
        return ["%s must not be an empty array (a node with no file "
                "scope cannot be compiled)" % path]
    errors = _str_list_errors(path, value)
    for index, item in enumerate(value):
        if isinstance(item, str) and item:
            probe = item.replace("\\", "/")
            if probe.startswith("/") or \
                    (len(probe) >= 2 and probe[1] == ":"
                     and probe[0].isalpha()):
                errors.append(
                    "%s[%d] must be a repo-relative path, got absolute "
                    "path %r"
                    % (path, index, item))
            elif "\x00" in item:
                errors.append(
                    "%s[%d] must not contain a NUL byte" % (path, index))
            elif ".." in probe.split("/"):
                errors.append(
                    "%s[%d] must be a repo-relative path, got a parent-directory"
                    " segment in %r" % (path, index, item))
    return errors


def _copy_str_list(name, value):
    """构造期形状校验：list/tuple 且各项非空 str；返回复制的新 list。

    非法抛 TypeError / ValueError（英文消息，与 new_node 前缀一致）；
    入参一律复制为新的 list，不被调用方后续可变操作波及。
    """
    if not isinstance(value, (list, tuple)):
        raise TypeError(
            "new_node: %s must be a list or tuple, got %s"
            % (name, type(value).__name__))
    for item in value:
        if not isinstance(item, str) or item == "":
            raise ValueError(
                "new_node: every item of %s must be a non-empty string"
                % name)
    return list(value)


def _gate_errors(value) -> "list[str]":
    """校验 gate：数组、长度 ≥ 1、每项非空字符串（gate[0] 是命令名，
    其余是参数）。非数组报 "must be an array"；空数组报 "must not be
    an empty array"；逐项复用字符串数组规则（node.gate 前缀）。"""
    if not isinstance(value, list):
        return ["node.gate must be an array"]
    if not value:
        return ["node.gate must not be an empty array"]
    return _str_list_errors("node.gate", value)


# —— 构造 ——

def new_node(node_id, objective, *, depends_on=(), ownership=(),
             interfaces=None, constraints=None, local_check=None,
             label=None, gate=None, max_attempts=None) -> dict:
    """构造静态节点 dict（只构造 + 形状校验，不查语义约束）。

    形状校验（非法抛 ValueError / TypeError，英文消息）：
      - node_id：必须是非空 str（非 str → TypeError，空串 →
        ValueError）；格式（^[A-Za-z0-9][A-Za-z0-9-]*\\Z）由
        validate_node 落地，id 在单个 DAG 内的唯一性由图校验
        （runtime.dependency.graph_errors）负责，构造不查全图；
      - objective：允许暂缺或后补（构造从宽），非空约束由
        validate_node 落地；
      - depends_on / ownership / interfaces / constraints / local_check：
        必须是 list 或 tuple（否则 TypeError），各项必须是非空 str
        （否则 ValueError）；入参一律复制为新的 list；
      - label：给出时必须是非空 str（非 str → TypeError，
        空串 → ValueError）；
      - gate：给出时必须是 list 或 tuple 且各项非空 str
        （复用 _copy_str_list），复制为新的 list；
      - max_attempts：给出时必须是 int 且 bool 不算
        （bool → TypeError），1 ≤ 值 ≤ 5（越界 → ValueError）。

    缺省值：
      - depends_on / ownership 缺省空元组（构造从宽——「非空」是
        编译期语义约束，由 validate_node 落地）；
      - interfaces / constraints / local_check 缺省为新的空列表
        （可选字段缺省空列表，保证返回 dict 形状完整）；
      - label / gate / max_attempts 缺省 None——为 None 时不写入键
        （返回 dict 只含本模块声明的键 + 给出的可选块字段）。

    返回 dict 只含本模块声明的键，无任何运行时字段。
    """
    if not isinstance(node_id, str):
        raise TypeError(
            "new_node: node_id must be a string, got %s"
            % type(node_id).__name__)
    if node_id == "":
        raise ValueError("new_node: node_id must be a non-empty string")
    if label is not None:
        if not isinstance(label, str):
            raise TypeError(
                "new_node: label must be a string, got %s"
                % type(label).__name__)
        if label == "":
            raise ValueError("new_node: label must be a non-empty string")
    if gate is not None:
        gate = _copy_str_list("gate", gate)
    if max_attempts is not None:
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int):
            raise TypeError(
                "new_node: max_attempts must be an integer, got %s"
                % type(max_attempts).__name__)
        if max_attempts < 1 or max_attempts > 5:
            raise ValueError(
                "new_node: max_attempts must be between 1 and 5, got %d"
                % max_attempts)
    node = {
        "id": node_id,
        "objective": objective,
        "depends_on": _copy_str_list("depends_on", depends_on),
        "ownership": _copy_str_list("ownership", ownership),
        "interfaces": _copy_str_list("interfaces", interfaces or ()),
        "constraints": _copy_str_list("constraints", constraints or ()),
        "local_check": _copy_str_list("local_check", local_check or ()),
    }
    if label is not None:
        node["label"] = label
    if gate is not None:
        node["gate"] = gate
    if max_attempts is not None:
        node["max_attempts"] = max_attempts
    return node


# —— 校验 ——

def validate_node(node) -> "list[str]":
    """校验静态节点 dict，返回错误消息列表（英文，node.<字段> 前缀）。

    空列表 = 合法。不抛异常；node 非 dict → ["node must be a JSON
    object"]。规则（聚合全部错误，不短路）：
      - 必填键齐全（NODE_REQUIRED_KEYS），缺一报 "node is missing
        required key %s"；
      - id：非空字符串，且必须匹配 ^[A-Za-z0-9][A-Za-z0-9-]*\\Z（与
        runtime.state 的 task_id 同一格式；否则报 node.id 格式错误，
        写法同一）；
      - objective：非空字符串；
      - depends_on：字符串数组，且不含自身 id（自依赖归节点级校验；
        跨节点问题——缺失引用 / 重复 id / 环——归图校验 graph_errors）；
      - ownership：非空的仓库相对 scope 字符串列表（空数组、绝对
        路径、NUL 字节与 ".." 路径段报错）；
      - 可选数组（interfaces / constraints / local_check）：存在时
        必须是字符串数组（允许空列表，local_check 无「必填非空」
        语义）；
      - label：存在时必须是非空字符串；
      - gate：存在时必须是数组，长度 ≥ 1，每一项是非空字符串
        （gate[0] 是命令名，其余是参数）；
      - max_attempts：存在时必须是整数（bool 不算），1 ≤ 值 ≤ 5；
      - 未知键忽略（向前兼容），不报错。
    """
    if not isinstance(node, dict):
        return ["node must be a JSON object"]
    errors = []
    for key in NODE_REQUIRED_KEYS:
        if key not in node:
            errors.append("node is missing required key %s" % key)
    if "id" in node:
        value = node["id"]
        if not isinstance(value, str) or value == "":
            errors.append("node.id must be a non-empty string")
        elif not _NODE_ID_RE.match(value):
            errors.append(NODE_ID_FORMAT_MESSAGE_TEMPLATE % value)
    if "objective" in node:
        value = node["objective"]
        if not isinstance(value, str) or value == "":
            errors.append("node.objective must be a non-empty string")
    node_id = node.get("id")
    self_ref = isinstance(node_id, str) and node_id != ""
    if "depends_on" in node:
        errors.extend(_str_list_errors("node.depends_on",
                                       node["depends_on"]))
        if self_ref and isinstance(node["depends_on"], list) \
                and node_id in node["depends_on"]:
            errors.append("node.depends_on self-dependency: %r appears "
                          "in its own depends_on"
                          % node_id)
    if "ownership" in node:
        errors.extend(_repo_relative_errors("node.ownership",
                                            node["ownership"]))
    for key in NODE_STRING_ARRAY_KEYS:
        if key in node:
            errors.extend(_str_list_errors("node.%s" % key, node[key]))
    if "label" in node:
        value = node["label"]
        if not isinstance(value, str) or value == "":
            errors.append("node.label must be a non-empty string")
    if "gate" in node:
        errors.extend(_gate_errors(node["gate"]))
    if "max_attempts" in node:
        value = node["max_attempts"]
        if isinstance(value, bool) or not isinstance(value, int) \
                or value < 1 or value > 5:
            errors.append(
                "node.max_attempts must be an integer between 1 and 5")
    return errors
