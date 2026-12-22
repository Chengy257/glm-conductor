#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor quota 凭证解析层。

职责：
    解析 GLM Coding Plan API 凭证，返回 (source, key) 二元组，供
    resolver 层级 2 的 provider 构造消费：
      - env 优先：环境变量 GLM_CONDUCTOR_QUOTA_API_KEY（非空 str）
        命中 → ("env", 值)；空串按未设置处理；
      - ZCode provider 配置回退：读取 ~/.zcode/v2/config.json（实测
        结构：{"provider": {"builtin:bigmodel-coding-plan":
        {"options": {"apiKey": "<49 字符点分格式>"}}}}），结构遍历
        顶层 provider dict → PROVIDER_KEY 条目 → options dict →
        apiKey 非空 str → ("zcode-provider", 值)；
      - (None, None)：两路都不可得 → 无凭证；解析层不因此抛错。

凭证纪律（tests/test_quota_credentials.py 逐条锚定）：
    - 本模块绝不 print / log / raise key 值：任何路径不调用 print，
      不把 key 拼进任何异常消息，返回值之外零副作用；
    - 含 \r / \n / \x00 控制字符的值一律视为「未设置」（_FORBIDDEN）：
      这类 env 值 / apiKey 值不产生凭证，回落配置文件路径或无凭证
      ——这样的值喂给 http.client 会炸出裸 ValueError；
    - 不修改配置文件（只读打开，不写不删）；
    - 文件级失败（OSError / JSON 解析失败 / 结构不符）一律静默降级
      为 (None, None)——解析层不报告原因。

依赖：
    仅 Python 3.7 标准库（json / os），零第三方依赖。
"""

import json
import os

# —— 词汇表常量 ——

# 凭证来源词汇（resolve_credential 返回的 source 取值）
CREDENTIAL_SOURCES = ("env", "zcode-provider")

# 环境变量名（env 优先策略的唯一事实源）
ENV_VAR = "GLM_CONDUCTOR_QUOTA_API_KEY"

# ZCode provider 配置中的 provider 键（实测）
PROVIDER_KEY = "builtin:bigmodel-coding-plan"

# 缺省配置路径标记：None = 调用时不显式传 config_path 的展开语义
# （运行时按 ~/.zcode/v2/config.json 展开，见 _default_config_path）
DEFAULT_CONFIG_PATH = None

# 固定回退路径（仅供 config_path=None 时 expanduser 展开；实测）
_DEFAULT_ZCODE_CONFIG = "~/.zcode/v2/config.json"

# 凭证值中的禁用控制字符（任何其一在场即视为「未设置」）：这类值进
# http.client 会炸裸 ValueError（review L3 的根因）
_FORBIDDEN = "\r\n\x00"


def _default_config_path():
    """config_path 缺省时的展开路径：~/.zcode/v2/config.json。"""
    return os.path.expanduser(_DEFAULT_ZCODE_CONFIG)


def _is_nonempty_str(value):
    """值是否为可信非空 str：非 str / 空串 / 含 \r、\n、\x00 任一
    控制字符（_FORBIDDEN）一律 False（视为「未设置」——这样的值喂给
    http.client 会炸出裸 ValueError）。绝不 raise、绝不 print。
    """
    return isinstance(value, str) and value != "" \
        and not any(ch in value for ch in _FORBIDDEN)


def resolve_credential(config_path=None, *, environ=None):
    """解析 GLM Coding Plan 凭证 → (source, key) 二元组。

    参数：
      - config_path：ZCode provider 配置文件路径；None（缺省）→
        ~/.zcode/v2/config.json（expanduser 展开）；
      - environ：env 查找用的映射（如 os.environ）；None（缺省）→
        os.environ；测试可注入 dict 隔离真实环境。

    返回（key 为非空 str 或 None；绝不 print / raise key 值）：
      - ("env", 值)：环境变量命中（非空 str；空串按未设置）——
        env 优先，命中即返回，不读配置文件；
      - ("zcode-provider", 值)：env 未命中且配置文件结构遍历命中
        （provider dict → PROVIDER_KEY → options → apiKey 非空 str）；
      - (None, None)：两路都不可得（无凭证）。文件不存在 /
        OSError / 非 JSON / 顶层或任一层结构不符 → 静默降级到此，
        不抛错、不打印、不写任何文件。
    """
    if environ is None:
        environ = os.environ
    env_value = environ.get(ENV_VAR)
    if _is_nonempty_str(env_value):
        return ("env", env_value)
    return _from_zcode_config(config_path)


def _from_zcode_config(config_path):
    """ZCode provider 配置回退路径（只读；任何失败静默 (None, None)）。"""
    if config_path is None:
        config_path = _default_config_path()
    try:
        with open(config_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        # OSError：文件不存在 / 权限 / 路径是目录等；
        # ValueError：JSONDecodeError / UnicodeDecodeError 的共同基类。
        return (None, None)
    if not isinstance(data, dict):
        return (None, None)
    providers = data.get("provider")
    if not isinstance(providers, dict):
        return (None, None)
    entry = providers.get(PROVIDER_KEY)
    if not isinstance(entry, dict):
        return (None, None)
    options = entry.get("options")
    if not isinstance(options, dict):
        return (None, None)
    api_key = options.get("apiKey")
    if _is_nonempty_str(api_key):
        return ("zcode-provider", api_key)
    return (None, None)
