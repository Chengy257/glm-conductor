#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""glm-conductor v3.0 运行层配置面（v3 P1-A）。

职责：
    以 DEFAULTS 模块常量为唯一默认值事实源，按「DEFAULTS ← 用户配置
    ← 项目配置」的顺序合并两层 JSON 配置文件，产出一份经
    validate_config 校验的合并配置 dict，供后续 CLI 块（v3 P1-C）
    与运行时消费。本模块只做纯合并 + 校验：绝不写盘，绝不改写
    DEFAULTS。

层级：
    1. DEFAULTS（模块常量，事实源）；
    2. 用户配置  user_config_path()：GLM_CONDUCTOR_HOME 非空时为
       <该目录>/config.json，否则 ~/.glm-conductor/config.json
       （expanduser）；
    3. 项目配置  project_config_path(repo_root)：恒为
       <repo_root>/.glm-conductor/config.json。

错误口径：
    形状 / 未知键 / 取值越界 → ConfigError（ValueError 子类），消息
    英文、含文件路径等定位信息；validate_config 如实披露全部问题
    （英文错误列表，绝不抛异常）。

依赖：
    仅 Python 3.7 标准库（json / os / pathlib），零第三方依赖。
"""

import copy
import json
import os
import pathlib

# —— 默认值事实源（load_config 恒返回本表的新拷贝，绝不回写） ——

DEFAULTS = {
    "worker_model": (
        "account:bigmodel-individual-coding-plan/GLM-5.3-Flash$max"
    ),
    "auto_resume": True,
    "max_resumes": 3,
    "wake_grace_minutes": 5,
    "skip_peak_hours": True,
    "peak_days": [1, 2, 3, 4, 5],
    "peak_windows": [["14:00", "18:00"]],
    "auto_approve_workflow": "all",
    "assure": "standard",
    "final_review": True,
    "max_fix_rounds": 2,
}

# auto_approve_workflow 的合法取值（v3 P1-C：仓库级免确认模式三值
# 字符串，恰为 off / path / all；其它任何值——含布尔——非法）
AUTO_APPROVE_MODES = ("off", "path", "all")
# 可编辑键清单（config get/set 只认 DEFAULTS 的全部键；只读派生）
EDITABLE_KEYS = tuple(sorted(DEFAULTS))

# assure 的合法取值
ASSURE_LEVELS = ("standard", "strict")
# worker_model 的 $<level> 合法档位
REASONING_LEVELS = ("low", "high", "max")
# 用户配置根目录的环境变量名
ENV_HOME = "GLM_CONDUCTOR_HOME"


class ConfigError(ValueError):
    """配置文件缺失必需形状、含未知键或取值越界。"""


# —— 英文错误消息常量（消息口径见 00-conventions 规则 7） ——

_ERR_NOT_OBJECT = "config must be a JSON object"
_ERR_UNREADABLE = "cannot read config file %s: %s"
_ERR_TOP_LEVEL = "config file %s must contain a JSON object"
_ERR_UNKNOWN_KEYS = "unknown config key(s) in %s: %s; valid keys: %s"
_ERR_BOOL = "%s must be a boolean"
_ERR_MODE = (
    "auto_approve_workflow must be one of %s (booleans are not modes)"
    % ", ".join(AUTO_APPROVE_MODES)
)
_ERR_RANGE = "%s must be an int in range [%d, %d]"
_ERR_CROSS_STRICT = "assure 'strict' requires final_review to be true"
_ERR_CROSS_AUTO_RESUME = (
    "auto_resume true requires max_resumes to be at least 1"
)
_ERR_WORKER_MODEL_NOT_STRING = (
    "worker_model must be a non-empty string without whitespace"
)
_ERR_WORKER_MODEL_WHITESPACE = (
    "worker_model must not contain whitespace"
)
_ERR_WORKER_MODEL_SLASH = (
    "worker_model must contain exactly one '/'"
)
_ERR_WORKER_MODEL_EMPTY_SIDE = (
    "worker_model '/' must have non-empty provider and model"
)
_ERR_WORKER_MODEL_EMPTY_MODEL = (
    "worker_model must have a non-empty model before '$'"
)
_ERR_WORKER_MODEL_BAD_LEVEL = (
    "worker_model '$' level must be one of %s" % ", ".join(REASONING_LEVELS)
)
_ERR_SKIP_PEAK_NOT_BOOL = "skip_peak_hours must be a boolean"
_ERR_PEAK_DAYS_NOT_LIST = "peak_days must be a non-empty list"
_ERR_PEAK_DAYS_ITEM = (
    "peak_days[%d] must be an int in range [1, 7]"
    " (booleans are not ints)")
_ERR_PEAK_WINDOWS_NOT_LIST = "peak_windows must be a non-empty list"
_ERR_PEAK_WINDOWS_ITEM = (
    "peak_windows[%d] must be a list of exactly two strings")
_ERR_PEAK_WINDOW_TIME = (
    "peak_windows[%d][%d] must be an \"HH:MM\" time"
    " (zero-padded 24-hour clock, 00:00 to 23:59)")
_ERR_PEAK_WINDOW_ORDER = (
    "peak_windows[%d] start must be earlier than end"
    " (windows do not cross midnight; split a midnight-crossing"
    " window into two)")


def _user_config_path_from(environ):
    """按给定 environ 解析用户配置路径（user_config_path 的参数化实现）。

    environ 传 os.environ 时即 user_config_path()；load_config 的
    environ 注入（测试可注入）经本助手生效，绝不读真实环境。
    """
    home = environ.get(ENV_HOME)
    if home:
        return pathlib.Path(home) / "config.json"
    return pathlib.Path("~/.glm-conductor/config.json").expanduser()


def user_config_path() -> pathlib.Path:
    """用户配置文件路径：GLM_CONDUCTOR_HOME 非空时取
    <该目录>/config.json；否则取 ~/.glm-conductor/config.json
    （expanduser）。"""
    return _user_config_path_from(os.environ)


def project_config_path(repo_root) -> pathlib.Path:
    """项目配置文件路径：恒为 <repo_root>/.glm-conductor/config.json。"""
    return pathlib.Path(repo_root) / ".glm-conductor" / "config.json"


def split_worker_model(value):
    """解析 "<provider>/<model>[$<level>]" → (provider, model, level)。

    value 须为非空 str、不含空白、恰含一个 "/" 且两侧都非空；level
    缺省 None，给出时必须属于 REASONING_LEVELS。违反 → ConfigError
    （英文消息）。
    """
    if not isinstance(value, str) or value == "":
        raise ConfigError(_ERR_WORKER_MODEL_NOT_STRING)
    for char in value:
        if char.isspace():
            raise ConfigError(_ERR_WORKER_MODEL_WHITESPACE)
    if value.count("/") != 1:
        raise ConfigError(_ERR_WORKER_MODEL_SLASH)
    provider, model_part = value.split("/", 1)
    if provider == "" or model_part == "":
        raise ConfigError(_ERR_WORKER_MODEL_EMPTY_SIDE)
    level = None
    if "$" in model_part:
        model, _sep, level_text = model_part.partition("$")
        if model == "":
            raise ConfigError(_ERR_WORKER_MODEL_EMPTY_MODEL)
        if level_text not in REASONING_LEVELS:
            raise ConfigError(_ERR_WORKER_MODEL_BAD_LEVEL)
        level = level_text
    else:
        model = model_part
    return (provider, model, level)


def _is_plain_int(value):
    """int 且 bool 不算（JSON true/false 不得冒充数值键）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_hhmm(text) -> bool:
    """text 恰为合法 "HH:MM"（24 小时制、零填充，00:00 到 23:59）→ True。

    零填充逐字符校验（只认 ASCII 数字，绝不接受 "9:00" 这类缺零或
    "24:00" 的越界时刻）。
    """
    if not isinstance(text, str) or len(text) != 5 or text[2] != ":":
        return False
    for part, upper in ((text[:2], 23), (text[3:], 59)):
        if not all(char in "0123456789" for char in part):
            return False
        if int(part) > upper:
            return False
    return True


def validate_config(config) -> "list[str]":
    """校验合并后配置 → 英文错误列表（空列表 = 合法；绝不抛异常）。

    规则：worker_model 可被 split_worker_model 解析；auto_resume 与
    final_review 为 bool；auto_approve_workflow ∈ AUTO_APPROVE_MODES
    （布尔值报错）；max_resumes ∈ [0, 20]、wake_grace_minutes ∈
    [0, 120]、max_fix_rounds ∈ [0, 5]（int 且 bool 不算）；assure ∈
    ASSURE_LEVELS；skip_peak_hours 为 bool；peak_days 为非空 list、
    元素为 [1, 7] 内的 int（bool 不算，ISO 星期：1 是星期一、7 是星
    期日）；peak_windows 为非空 list、元素为恰含两个 "HH:MM" 字符串
    的 list（24 小时制、零填充，开始早于结束——窗口不跨午夜，跨午
    夜的窗口拆成两个表达）；交叉约束 1：assure == "strict" 时
    final_review 必须为 True；交叉约束 2：auto_resume 为 True 时
    max_resumes 必须 >= 1。config 非 dict →
    ["config must be a JSON object"]。
    """
    if not isinstance(config, dict):
        return [_ERR_NOT_OBJECT]
    errors = []
    try:
        split_worker_model(config.get("worker_model"))
    except ConfigError as exc:
        errors.append("worker_model: %s" % (exc,))
    for key in ("auto_resume", "final_review"):
        if not isinstance(config.get(key), bool):
            errors.append(_ERR_BOOL % (key,))
    if config.get("auto_approve_workflow") not in AUTO_APPROVE_MODES:
        errors.append(_ERR_MODE)
    max_resumes = config.get("max_resumes")
    if not _is_plain_int(max_resumes) or not 0 <= max_resumes <= 20:
        errors.append(_ERR_RANGE % ("max_resumes", 0, 20))
    wake_grace = config.get("wake_grace_minutes")
    if not _is_plain_int(wake_grace) or not 0 <= wake_grace <= 120:
        errors.append(_ERR_RANGE % ("wake_grace_minutes", 0, 120))
    if config.get("assure") not in ASSURE_LEVELS:
        errors.append(
            "assure must be one of %s" % ", ".join(ASSURE_LEVELS)
        )
    fix_rounds = config.get("max_fix_rounds")
    if not _is_plain_int(fix_rounds) or not 0 <= fix_rounds <= 5:
        errors.append(_ERR_RANGE % ("max_fix_rounds", 0, 5))
    peak_days = config.get("peak_days")
    if not isinstance(peak_days, list) or not peak_days:
        errors.append(_ERR_PEAK_DAYS_NOT_LIST)
    else:
        for index, item in enumerate(peak_days):
            if not _is_plain_int(item) or not 1 <= item <= 7:
                errors.append(_ERR_PEAK_DAYS_ITEM % index)
    peak_windows = config.get("peak_windows")
    if not isinstance(peak_windows, list) or not peak_windows:
        errors.append(_ERR_PEAK_WINDOWS_NOT_LIST)
    else:
        for index, window in enumerate(peak_windows):
            if (not isinstance(window, list) or len(window) != 2
                    or not all(isinstance(side, str) for side in window)):
                errors.append(_ERR_PEAK_WINDOWS_ITEM % index)
            elif not _is_hhmm(window[0]):
                errors.append(_ERR_PEAK_WINDOW_TIME % (index, 0))
            elif not _is_hhmm(window[1]):
                errors.append(_ERR_PEAK_WINDOW_TIME % (index, 1))
            elif window[0] >= window[1]:
                errors.append(_ERR_PEAK_WINDOW_ORDER % index)
    if not isinstance(config.get("skip_peak_hours"), bool):
        errors.append(_ERR_SKIP_PEAK_NOT_BOOL)
    if (config.get("assure") == "strict"
            and config.get("final_review") is not True):
        errors.append(_ERR_CROSS_STRICT)
    if (config.get("auto_resume") is True
            and _is_plain_int(max_resumes) and max_resumes < 1):
        errors.append(_ERR_CROSS_AUTO_RESUME)
    return errors


def _read_config_object(path):
    """读单个配置文件 → dict 或 None（不存在 → None）。

    JSON 损坏或顶层不是 JSON 对象 → ConfigError（消息含文件路径）。
    """
    try:
        with open(str(path), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ConfigError(_ERR_UNREADABLE % (path, exc))
    if not isinstance(data, dict):
        raise ConfigError(_ERR_TOP_LEVEL % (path,))
    return data


def load_config(repo_root, *, environ=None):
    """合并 DEFAULTS ← 用户配置 ← 项目配置 → 校验后的新 dict。

    缺省值含自动续跑跳高峰三键（skip_peak_hours / peak_days /
    peak_windows，v3.1 q1 §1.1）：skip_peak_hours 为真时自动续跑的
    唤醒时刻落在高峰窗口内即推迟到窗口结束 + 宽限分钟。单文件：不
    存在 → 跳过；JSON 损坏 / 顶层非对象 → ConfigError（消息含路径）；
    含未知键 → ConfigError（消息列出未知键、路径与全部合法键名）。
    合并后 validate_config 非空 → ConfigError（消息为用 "; " 连接的
    错误列表）。environ 缺省取 os.environ（测试可注入）；返回新
    dict，绝不改写 DEFAULTS。
    """
    env = os.environ if environ is None else environ
    merged = copy.deepcopy(DEFAULTS)
    for path in (_user_config_path_from(env),
                 project_config_path(repo_root)):
        data = _read_config_object(path)
        if data is None:
            continue
        unknown = sorted(set(data) - set(DEFAULTS))
        if unknown:
            raise ConfigError(_ERR_UNKNOWN_KEYS % (
                path, ", ".join(unknown), ", ".join(sorted(DEFAULTS))))
        merged.update(data)
    problems = validate_config(merged)
    if problems:
        raise ConfigError("; ".join(problems))
    return merged


def merge_options(config, overrides):
    """overrides 非 None 值覆盖 config 同名键 → 校验后的新 dict。

    overrides 中值为 None 的键被忽略；结果过 validate_config，非空
    → ConfigError（消息为用 "; " 连接的错误列表）；绝不改写入参。
    """
    merged = copy.deepcopy(config)
    for key, value in overrides.items():
        if value is None:
            continue
        merged[key] = value
    problems = validate_config(merged)
    if problems:
        raise ConfigError("; ".join(problems))
    return merged
