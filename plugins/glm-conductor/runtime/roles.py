#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3.2 角色模型层（requested vs effective roles）。

职责：
    把任务要冻结的 roles 块（恰五键，见 00-conventions 合同 2.1）按
    「能观察到的事实」构造出来，并把「请求与生效不一致 / 无法观察 /
    会让派发直接失败的配置」转成英文说明清单：

      - resolve_roles(config_result, worker_override, *, agents_dir,
        host_state_path, workspace_agents_dir=None)：构造状态里冻结的
        roles 块。worker 恒为主会话显式传递的模型（主会话提交工作流时
        显式传 subagent_model）；scout / reviewer 的生效定义依次看三处
        ——工作区级 <repo>/.zcode/agents/<agent>.md > 宿主 agent 状态
        文件里的模型覆盖 > 插件 agent 文件 frontmatter > 跟随会话模型
        （观察不到写 "unknown"）。宿主实测：工作区级文件同时存在时派发
        的裸名解析到的是它（effective 按它填，来源记 "workspace_agent"）；
        工作区级文件与宿主覆盖并存时谁生效未证实——代码取工作区级文件，
        说明清单里注明（role_conflicts）。

      - role_conflicts(roles)：对冻结的 roles 块派生英文说明清单。
        请求与生效的对比只读 roles 块本身；「缺理由档」与「工作区级
        文件与宿主覆盖并存」两条需要当前定义的实时形状，按 role_conflicts
        的可选路径参数（缺省走环境变量与默认路径）重新观察——观察不
        到或形状异常一律按「没有」处理，不猜测、不落账。

    只读宿主（宿主状态文件与工作区级 agent 文件只读），不建模型目录、
    不做回退、不修改宿主全局设置。

依赖：
    仅 Python 3 标准库（json / os / pathlib）+ runtime.messages
    + runtime.state（roles.sources 取值词汇表的唯一出处是
    runtime.state.ROLE_MODEL_SOURCES，本模块不再自带字面量）；
    3.7 兼容语法，零第三方依赖。
"""

import json
import os
import pathlib

from runtime import messages, state

# —— 角色槽与 agent 名的固定映射（插件 agents/ 目录的文件名） ——

ROLE_SLOTS = ("worker", "scout", "reviewer")

# scout / reviewer 派发用的 agent 名（裸名；技能里派发的就是裸名）。
ROLE_AGENTS = {"scout": "conductor-scout", "reviewer": "glm-reviewer"}

# roles.sources 的取值词汇（合同 2.1；恰七值）：唯一出处是
# runtime.state.ROLE_MODEL_SOURCES，本名字保留给现有调用方。注意：
# 词汇表不含 "unknown"——effective 观察不到时是值本身写 "unknown"，
# 来源仍有下表之一（最常见为 "default"）。
ROLE_SOURCE_VALUES = state.ROLE_MODEL_SOURCES

# 宿主 agent 状态文件：路径可用环境变量覆盖，缺省 ~/.zcode/v2/agents-state.json
HOST_STATE_ENV = "ZCODE_AGENTS_STATE"
DEFAULT_HOST_STATE_PATH = "~/.zcode/v2/agents-state.json"

# 工作区级 agent 文件目录：路径可用环境变量覆盖，缺省 <仓库根>/.zcode/agents
WORKSPACE_AGENTS_ENV = "ZCODE_WORKSPACE_AGENTS"
WORKSPACE_AGENTS_SUBDIR = os.path.join(".zcode", "agents")

# 宿主覆盖键前缀（pluginAgentModelSelectionOverrides 的键：
# plugin:glm-conductor@glm-conductor:<agent>）
_HOST_KEY_PREFIX = "plugin:glm-conductor@glm-conductor:"


# —— 只读观察源 ——

def _read_text_lines(path):
    """读文本按行返回；不可读（不存在 / OSError）→ None（按「没有」处理）。

    encoding 用 utf-8-sig：开头的 UTF-8 BOM 剥掉（不带 BOM 的文件读进
    来不变），frontmatter 的围栏行才能对上。"""
    try:
        with open(str(path), "r", encoding="utf-8-sig") as handle:
            return handle.read().splitlines()
    except OSError:
        return None


def _frontmatter_value(raw):
    """frontmatter 一行的值 → 去掉行内注释与成对引号后的字符串。

    成对引号包住的值取引号内部（引号后面的注释一并丢弃）；未加引号的值
    从行首的 # 或空白后的 # 处截断；两侧空白剥掉。只做行切分，不是 YAML。
    """
    value = raw.strip()
    if value[:1] in ("\"", "'"):
        close = value.find(value[0], 1)
        if close >= 1:
            return value[1:close]
    cut = len(value)
    for index, char in enumerate(value):
        if char == "#" and (index == 0 or value[index - 1].isspace()):
            cut = index
            break
    return value[:cut].strip()


def _parse_frontmatter(path):
    """解析 Markdown 文件开头两个 ``---`` 行之间的 ``key: value`` 行。

    只做普通行切分（不引入 YAML 库），容忍三种人手写形状：UTF-8 BOM
    （_read_text_lines 用 utf-8-sig 剥掉）、开头若干空行（围栏取第一
    个非空行，不是第 0 行）、值尾的行内注释（_frontmatter_value 截
    断）。第一个非空行必须是 ``---``；到下一个 ``---`` 为止，每行按
    首个 ``:`` 切 key / value。文件不可读 → None（按「没有」处理）；
    开头不是 frontmatter 形状 → 空 dict。"""
    lines = _read_text_lines(path)
    if lines is None:
        return None
    if not lines:
        return {}
    index = 0
    while index < len(lines) and not lines[index].strip():
        index += 1
    if index >= len(lines) or lines[index].strip() != "---":
        return {}
    end = None
    for scan in range(index + 1, len(lines)):
        if lines[scan].strip() == "---":
            end = scan
            break
    if end is None:
        return {}
    meta = {}
    for line in lines[index + 1:end]:
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        if not sep:
            continue
        key = key.strip()
        if key:
            meta[key] = _frontmatter_value(value)
    return meta


def _host_override(host_state_path, agent):
    """宿主状态文件里该 agent 的模型覆盖（读不到 / 形状异常 → None）。

    pluginAgentModelSelectionOverrides 键
    ``plugin:glm-conductor@glm-conductor:<agent>`` 的 providerId /
    modelId 组成 "<provider>/<model>"；options.reasoningLevel 缺失或
    形状异常按 None 记（缺理由档的说明据此判定）。"""
    if not isinstance(host_state_path, str) or host_state_path == "":
        return None
    path = pathlib.Path(host_state_path)
    if not path.is_file():
        return None
    try:
        with open(str(path), "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError):
        return None
    overrides = document.get("pluginAgentModelSelectionOverrides") \
        if isinstance(document, dict) else None
    if not isinstance(overrides, dict):
        return None
    selection = overrides.get(_HOST_KEY_PREFIX + agent)
    if not isinstance(selection, dict):
        return None
    provider = selection.get("providerId")
    model_id = selection.get("modelId")
    if not (isinstance(provider, str) and provider
            and isinstance(model_id, str) and model_id):
        return None
    options = selection.get("options")
    level = options.get("reasoningLevel") if isinstance(options, dict) else None
    if not isinstance(level, str) or level == "":
        level = None
    return {"model": "%s/%s" % (provider, model_id), "reasoning_level": level}


def _workspace_definition(workspace_agents_dir, agent):
    """工作区级 agent 文件的定义（目录 / 文件缺失或不可读 → None）。

    返回 {"model": <model 键值或 None>, "thought_level": <thoughtLevel
    键值或 None>}；模型缺省即「跟随会话模型，观察不到」。"""
    if not isinstance(workspace_agents_dir, str) or workspace_agents_dir == "":
        return None
    path = pathlib.Path(workspace_agents_dir) / ("%s.md" % agent)
    if not path.is_file():
        return None
    meta = _parse_frontmatter(path)
    if meta is None:
        return None
    model = meta.get("model")
    if not isinstance(model, str) or model == "":
        model = None
    level = meta.get("thoughtLevel")
    if not isinstance(level, str) or level == "":
        level = None
    return {"model": model, "thought_level": level}


def _frontmatter_definition(agents_dir, agent):
    """插件 agent 文件 frontmatter 的定义（文件缺失 / 不可读 → None）。"""
    if not isinstance(agents_dir, str) or agents_dir == "":
        return None
    return _workspace_definition(agents_dir, agent)


# —— 理由档判定 ——

def _has_reasoning_level(model, level_value):
    """生效定义是否钉了理由档：模型 id 带 ``$<档>`` 或定义带理由档键。"""
    if isinstance(level_value, str) and level_value != "":
        return True
    if isinstance(model, str) and "$" in model:
        return True
    return False


def _base_model_id(model):
    """provider/model 基础 id（剥掉 ``$<档>`` 后缀；供请求与生效对比）。"""
    if isinstance(model, str) and "$" in model:
        return model.split("$", 1)[0]
    return model


def _host_path_from_env(environ=None):
    """role_conflicts 缺省路径解析：宿主状态文件路径（env 覆盖 → 默认路径）。"""
    env = os.environ if environ is None else environ
    raw = env.get(HOST_STATE_ENV)
    if raw:
        return raw
    return str(pathlib.Path(DEFAULT_HOST_STATE_PATH).expanduser())


def _workspace_dir_from_env(environ=None):
    """role_conflicts 缺省路径解析：工作区级 agent 目录（env 覆盖 → None）。"""
    env = os.environ if environ is None else environ
    return env.get(WORKSPACE_AGENTS_ENV) or None


# —— 构造与冲突派生 ——

def resolve_roles(config_result, worker_override, *, agents_dir,
                  host_state_path, workspace_agents_dir=None):
    """构造任务要冻结的 roles 块（恰五键；见模块 docstring 的观察链）。

    config_result 是 load_config_with_sources 的结果（{"config",
    "sources"}）；worker_override 为 --model 的值（None = 未给）。
    worker_model = 覆盖后的 worker 模型；scout_model / reviewer_model =
    配置值（None = 不请求覆盖）。sources 恰三键，取值见
    ROLE_SOURCE_VALUES：worker 取 --model 时记 "task"，否则取配置键的
    来源；scout / reviewer 按观察命中处记 "host" / "workspace_agent" /
    "frontmatter"，三处都没有时记配置键的来源（有请求）或 "default"
    （无请求）。"""
    cfg = config_result["config"]
    src = config_result["sources"]
    if worker_override is not None:
        worker = worker_override
        worker_source = "task"
    else:
        worker = cfg["worker_model"]
        worker_source = src["worker_model"]
    effective = {"worker": worker}
    sources = {"worker": worker_source}
    for slot in ("scout", "reviewer"):
        agent = ROLE_AGENTS[slot]
        workspace = _workspace_definition(workspace_agents_dir, agent)
        host = _host_override(host_state_path, agent)
        if workspace is not None:
            # 宿主实测：工作区级文件取代裸名（effective 按它填），宿主
            # 覆盖同时存在时优先级未证实——说明清单里注明（role_conflicts）
            model = workspace["model"]
            effective[slot] = model if model is not None else "unknown"
            sources[slot] = "workspace_agent"
        elif host is not None:
            effective[slot] = host["model"]
            sources[slot] = "host"
        else:
            plugin = _frontmatter_definition(agents_dir, agent)
            if plugin is not None and plugin["model"] is not None:
                effective[slot] = plugin["model"]
                sources[slot] = "frontmatter"
            else:
                effective[slot] = "unknown"
                requested = cfg.get("%s_model" % slot)
                # 有请求而三处都没有 → 配置键的来源；都没有 → "default"
                sources[slot] = (src.get("%s_model" % slot, "default")
                                 if requested is not None else "default")
    return {
        "worker_model": worker,
        "scout_model": cfg["scout_model"],
        "reviewer_model": cfg["reviewer_model"],
        "effective": effective,
        "sources": sources,
    }


def role_conflicts(roles, *, agents_dir=None, host_state_path=None,
                   workspace_agents_dir=None):
    """对冻结的 roles 块派生英文说明清单（可能有条目也不算错误）。

    只读 roles 块即可判定的：请求与生效不一致（比较 provider/model
    基础 id，忽略 $<档>）、生效无法观察。「缺理由档」与「工作区级文
    件与宿主覆盖并存」需要当前定义的实时形状，按可选路径参数重新观察
    ——缺省走环境变量与默认路径（宿主状态文件 env
    ZCODE_AGENTS_STATE，工作区级目录 env ZCODE_WORKSPACE_AGENTS）；
    观察不到或形状异常一律按「没有」处理。worker 永不冲突（它由主会
    话显式传递）。"""
    notes = []
    if not isinstance(roles, dict):
        return notes
    effective = roles.get("effective") \
        if isinstance(roles.get("effective"), dict) else {}
    sources = roles.get("sources") \
        if isinstance(roles.get("sources"), dict) else {}
    for slot in ("scout", "reviewer"):
        agent = ROLE_AGENTS.get(slot, slot)
        requested = roles.get("%s_model" % slot)
        effective_value = effective.get(slot)
        source = sources.get(slot)
        # 1) 请求与生效（请求过才比；worker 永不比）
        if requested is not None:
            if effective_value == "unknown":
                notes.append(messages.ROLE_UNOBSERVABLE_NOTE
                             % (slot, requested, source))
            elif _base_model_id(effective_value) != _base_model_id(requested):
                notes.append(messages.ROLE_MISMATCH_CONFLICT
                             % (slot, requested, effective_value, source))
        # 2) 缺理由档（会让派发直接失败的配置；按实时形状重新观察）
        if effective_value is not None and effective_value != "unknown":
            definition = None
            if source == "host":
                definition = _host_override(
                    host_state_path or _host_path_from_env(), agent)
            elif source == "workspace_agent":
                directory = (workspace_agents_dir
                             if workspace_agents_dir is not None
                             else _workspace_dir_from_env())
                definition = _workspace_definition(directory, agent)
            elif source == "frontmatter":
                directory = agents_dir or str(
                    pathlib.Path(__file__).resolve().parents[1] / "agents")
                definition = _frontmatter_definition(directory, agent)
            if isinstance(definition, dict) \
                    and definition.get("model") is not None \
                    and not _has_reasoning_level(
                        definition["model"],
                        definition.get("thought_level")
                        or definition.get("reasoning_level")):
                notes.append(messages.ROLE_NO_REASONING_LEVEL_NOTE
                             % (slot, definition["model"]))
        # 3) 工作区级文件两条说明（来源为 workspace_agent 才看）
        if source == "workspace_agent":
            notes.append(messages.ROLE_WORKSPACE_SESSION_NOTE % (slot,))
            host = _host_override(
                host_state_path or _host_path_from_env(), agent)
            if host is not None:
                notes.append(messages.ROLE_WORKSPACE_HOST_OVERLAP_NOTE
                             % (slot,))
    return notes
