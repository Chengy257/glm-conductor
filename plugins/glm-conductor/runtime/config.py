#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""glm-conductor v3.2 运行层配置面。

职责：
    以 DEFAULTS 模块常量为唯一默认值事实源，按「DEFAULTS ← 用户配置
    ← 项目配置」的顺序合并两层 JSON 配置文件，产出一份经
    validate_config 校验的合并配置 dict（load_config），以及每个键的
    生效来源（load_config_with_sources），供 CLI 与权限钩子消费。
    本模块只做纯合并 + 校验：绝不写盘，绝不改写 DEFAULTS。

层级：
    1. DEFAULTS（模块常量，事实源）；
    2. 用户配置  user_config_path()：GLM_CONDUCTOR_HOME 非空时为
       <该目录>/config.json，否则 ~/.glm-conductor/config.json
       （expanduser）；
    3. 项目配置  project_config_path(repo_root)：恒为
       <repo_root>/.glm-conductor/config.json。

语义要点：
    - verify_carrier 为真时：登记计时器（wake --armed）/ 派发前
      （reserve 的延续性闸）/ 回合结束（Stop 钩子）三处都核实计时器
      进程真的在跑（timer_probe.running 进程表探针）；为假时三处都跳过
      进程核实。
    - auto_approve_workflow 取值序 off < conductor < path < all；上限
      = 用户级显式值，用户级未设置时就是缺省值 conductor：项目文件
      只能下调、最高到缺省，不能把权限提到缺省之上（仓库要用
      path / all，用户必须在自己的配置里显式写出更高的值）；用户级
      显式 off 时项目级无论写什么都是 off（永远弹确认卡）。
    - 授权六键（allow_real_execution / allow_downloads /
      allow_hpc_submit / git_commit / git_push / git_merge）以用户级
      为天花板：基线 = 用户级显式值（用户级未设置即 DEFAULTS 值），
      项目文件只能把它们关掉，项目级 true 永远抬不过基线——想放宽的
      项目值被忽略，键名记入 load_config_with_sources 结果的 capped
      清单（升序，常见情形为空），conductor doctor 点名。
    - final_review 是地板：基线同上，项目文件只能把它打开，项目级
      false 压不下去——想关闭的项目值被忽略并记入 capped。
    - assure 只能上调：在 ASSURE_LEVELS 的序（standard < strict）上
      取两层中更严的一层——项目文件可以把 standard 抬到 strict，
      永远不能把基线压低；更低的项目值被忽略并记入 capped。
    - start 的显式参数（--no-review / --assure / --model / ...）仍是
      最后一层：那是用户在对话里的指令，不受天花板 / 地板限制
      （effective_policy / merge_options 不变）。
    - auto_approve_workflow 的显式 null（任一层文件写了该键且取值为
      null）→ ConfigError，不是「未设置」。
    - trusted_workspaces 条目必须是非空、无 NUL、非纯空白的绝对路径；
      merge_options 拒绝 DEFAULTS 之外的键；单个配置文件超过
      _MAX_CONFIG_FILE_BYTES（1 MiB）或任一层 JSON 对象出现重复键 →
      ConfigError；max_parallel_workers ≤ 64、max_workflow_runs ≤ 1000。
    - trusted_workspaces 只认用户级文件；项目级文件出现该键 →
      ConfigError。
    - canonical_workspace / is_trusted 为权限钩子与 config trust 共用
      的信任清单助手（清单存用户给的路径原文，比较时现算规范形式）。

错误口径：
    形状 / 未知键 / 取值越界 → ConfigError（ValueError 子类），消息
    英文、含文件路径等定位信息；validate_config 如实披露全部问题
    （英文错误列表，绝不抛异常）。

依赖：
    仅 Python 3.7 标准库（copy / json / os / pathlib），零第三方依赖。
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
    "scout_model": None,           # null = 沿用 frontmatter / 跟随会话模型
    "reviewer_model": None,        # null = 沿用 frontmatter / 跟随会话模型
    "trusted_workspaces": [],      # 仅用户级：已确认过的仓库根（存路径原文）
    "auto_resume": True,
    "max_resumes": 3,
    "wake_grace_minutes": 5,
    "skip_peak_hours": True,
    "verify_carrier": True,        # 登记计时器 / 派发前 / 回合结束时核实计时器进程真的在跑
    "peak_days": [1, 2, 3, 4, 5],
    "peak_windows": [["14:00", "18:00"]],
    "auto_approve_workflow": "conductor",
    "assure": "standard",
    "final_review": True,
    "max_fix_rounds": 2,
    "max_parallel_workers": None,  # null = 不向宿主传 max_concurrency
    "max_gate_attempts": 5,        # 块的 max_attempts 上限（块显式值优先，但不超过它）
    "max_workflow_runs": None,     # 全任务 run 数上限，null = 不设
    "allow_real_execution": True,  # 是否允许真的执行命令 / 测试
    "allow_downloads": False,      # 外部下载
    "allow_hpc_submit": False,     # HPC 作业提交
    "git_commit": True,            # Git 操作授权
    "git_push": False,
    "git_merge": False,
    "spec_required": False,        # 为真时 start 必须带 --spec
}

# auto_approve_workflow 的合法取值（四值字符串，恰为 off / conductor /
# path / all；元组顺序即强度序：索引越小越保守；其它任何值——含布尔——非法）
AUTO_APPROVE_MODES = ("off", "conductor", "path", "all")

# 仅允许出现在用户级配置文件中的键（项目级文件出现即 ConfigError）
USER_ONLY_KEYS = ("trusted_workspaces",)

# 授权六键：用户级是天花板 —— 项目文件只能把它们关掉，项目级 true
# 永远抬不过用户基线（想放宽，用户必须在自己的配置里显式写出）。
USER_CEILING_BOOL_KEYS = ("allow_real_execution", "allow_downloads",
                          "allow_hpc_submit", "git_commit", "git_push",
                          "git_merge")
# final_review 是地板：项目文件只能把它打开，项目级 false 压不过用户
# 基线（缺省 true，因此用户级未设置时项目文件关不掉终审）。
USER_FLOOR_BOOL_KEYS = ("final_review",)

# 可编辑键清单（config get/set 只认 DEFAULTS 的全部键；只读派生）
EDITABLE_KEYS = tuple(sorted(DEFAULTS))

# assure 的合法取值
ASSURE_LEVELS = ("standard", "strict")
# worker_model 的 $<level> 合法档位
REASONING_LEVELS = ("low", "high", "max")
# 用户配置根目录的环境变量名
ENV_HOME = "GLM_CONDUCTOR_HOME"
# 单个配置文件的字节上限（超过即拒绝读取 → ConfigError；1 MiB）
_MAX_CONFIG_FILE_BYTES = 1024 * 1024


class ConfigError(ValueError):
    """配置文件缺失必需形状、含未知键或取值越界。"""


# —— 英文错误消息常量（消息口径见 00-conventions 规则 7） ——

_ERR_NOT_OBJECT = "config must be a JSON object"
_ERR_UNREADABLE = "cannot read config file %s: %s"
_ERR_TOP_LEVEL = "config file %s must contain a JSON object"
_ERR_UNKNOWN_KEYS = "unknown config key(s) in %s: %s; valid keys: %s"
_ERR_USER_ONLY_KEY = (
    "config key %s may only be set in the user config file, not in %s"
)
_ERR_BOOL = "%s must be a boolean"
_ERR_MODE = (
    "auto_approve_workflow must be one of %s (booleans are not modes)"
    % ", ".join(AUTO_APPROVE_MODES)
)
_ERR_RANGE = "%s must be an int in range [%d, %d]"
_ERR_UPPER = "%s must be at most %d"
_ERR_POSINT_OR_NULL = (
    "%s must be null or an int >= 1 (booleans are not ints)"
)
_ERR_TRUSTED_NOT_LIST = "trusted_workspaces must be a list"
_ERR_TRUSTED_ITEM = (
    "trusted_workspaces[%d] must be a non-empty absolute path"
)
_ERR_CONFIG_TOO_LARGE = (
    "config file %s is %d bytes, over the %d-byte limit"
)
_ERR_DUPLICATE_KEY = (
    "config file %s has a duplicate JSON key: %s"
)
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

    规则：worker_model / scout_model / reviewer_model 可被
    split_worker_model 解析（scout / reviewer 允许 None = 沿用
    frontmatter / 跟随会话模型）；auto_resume、verify_carrier、
    final_review 与授权六键（allow_real_execution /
    allow_downloads / allow_hpc_submit / git_commit / git_push /
    git_merge）、spec_required 为 bool；
    auto_approve_workflow ∈ AUTO_APPROVE_MODES（布尔值报错）；
    max_resumes ∈ [0, 20]、wake_grace_minutes ∈ [0, 120]、
    max_fix_rounds ∈ [0, 5]（int 且 bool 不算）；max_parallel_workers
    / max_workflow_runs 为 None 或 >= 1 的 int（bool 不算）；
    max_gate_attempts ∈ [1, 5]（int 且 bool 不算）；trusted_workspaces
    为 list（可空），元素为非空、无 NUL、非纯空白、os.path.isabs 的
    绝对路径字符串；assure ∈ ASSURE_LEVELS；
    max_parallel_workers ≤ 64、max_workflow_runs ≤ 1000（None 或
    < 1 → _ERR_POSINT_OR_NULL，超出上限 → _ERR_UPPER，bool 不算）；
    skip_peak_hours 为 bool；peak_days 为非空 list、元素为 [1, 7] 内
    的 int（bool 不算，ISO 星期：1 是星期一、7 是星期日）；
    peak_windows 为非空 list、元素为恰含两个 "HH:MM" 字符串的 list
    （24 小时制、零填充，开始早于结束——窗口不跨午夜，跨午夜的窗口
    拆成两个表达）；交叉约束 1：assure == "strict" 时 final_review 必
    须为 True；交叉约束 2：auto_resume 为 True 时 max_resumes 必须
    >= 1。config 非 dict → ["config must be a JSON object"]。
    """
    if not isinstance(config, dict):
        return [_ERR_NOT_OBJECT]
    errors = []
    for key in ("worker_model", "scout_model", "reviewer_model"):
        value = config.get(key)
        if key != "worker_model" and value is None:
            continue
        try:
            split_worker_model(value)
        except ConfigError as exc:
            errors.append("%s: %s" % (key, exc))
    for key in ("auto_resume", "verify_carrier", "final_review",
                "allow_real_execution", "allow_downloads", "allow_hpc_submit",
                "git_commit", "git_push", "git_merge", "spec_required"):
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
    for key, upper in (("max_parallel_workers", 64),
                       ("max_workflow_runs", 1000)):
        value = config.get(key)
        if value is None:
            continue
        if not _is_plain_int(value) or value < 1:
            errors.append(_ERR_POSINT_OR_NULL % (key,))
        elif value > upper:
            errors.append(_ERR_UPPER % (key, upper))
    gate_attempts = config.get("max_gate_attempts")
    if not _is_plain_int(gate_attempts) or not 1 <= gate_attempts <= 5:
        errors.append(_ERR_RANGE % ("max_gate_attempts", 1, 5))
    trusted = config.get("trusted_workspaces")
    if not isinstance(trusted, list):
        errors.append(_ERR_TRUSTED_NOT_LIST)
    else:
        for index, item in enumerate(trusted):
            if (not isinstance(item, str) or not item or "\x00" in item
                    or not item.strip()
                    or not os.path.isabs(item)):
                errors.append(_ERR_TRUSTED_ITEM % index)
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


class _DuplicateConfigKey(ValueError):
    """_read_config_object 的 object_pairs_hook 哨兵：携带重复键名。

    json.load 不包裹 hook 抛出的异常（原样向上传播），_read_config_
    object 在 except 链中把它转成点名文件与键的 ConfigError。
    """

    def __init__(self, key):
        super().__init__(key)
        self.key = key


def _object_pairs_no_duplicates(pairs):
    """json.load 的 object_pairs_hook：把每一层 JSON 对象按序构造为
    dict，同层出现重复键（同名键第二次出现）→ 抛 _DuplicateConfigKey
    （携带键名）。嵌套层（peak_windows 等）同样生效。"""
    seen = set()
    obj = {}
    for key, value in pairs:
        if key in seen:
            raise _DuplicateConfigKey(key)
        seen.add(key)
        obj[key] = value
    return obj


def _read_config_object(path):
    """读单个配置文件 → dict 或 None（不存在 → None）。

    文件超过 _MAX_CONFIG_FILE_BYTES（1 MiB）→ ConfigError（消息含
    路径与实际字节数）；JSON 损坏 / 任一层 JSON 对象出现重复键 /
    顶层不是 JSON 对象 → ConfigError（消息含文件路径，重复键另点名
    键名）。
    """
    try:
        size = os.path.getsize(str(path))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigError(_ERR_UNREADABLE % (path, exc))
    if size > _MAX_CONFIG_FILE_BYTES:
        raise ConfigError(_ERR_CONFIG_TOO_LARGE % (path, size,
                                                   _MAX_CONFIG_FILE_BYTES))
    try:
        with open(str(path), "r", encoding="utf-8") as handle:
            data = json.load(handle,
                             object_pairs_hook=_object_pairs_no_duplicates)
    except FileNotFoundError:
        return None
    except _DuplicateConfigKey as exc:
        raise ConfigError(_ERR_DUPLICATE_KEY % (path, exc.key))
    except (OSError, ValueError) as exc:
        raise ConfigError(_ERR_UNREADABLE % (path, exc))
    if not isinstance(data, dict):
        raise ConfigError(_ERR_TOP_LEVEL % (path,))
    return data


def load_config_with_sources(repo_root, *, environ=None) -> dict:
    """合并 DEFAULTS ← 用户配置 ← 项目配置 →
    {"config", "sources", "capped"}。

    sources 每键取 "default" | "user" | "project"，键集合恰为
    DEFAULTS 的键集合；capped 是升序键名清单（常见情形为空），点名
    项目文件里想放宽而用户级不允许的键（被忽略的取值）。来源口径
    统一为：项目文件设置了该键且其取值即为生效值、未被 capped →
    "project"；否则用户级有显式值 → "user"；否则 "default"。

    - 普通键：DEFAULTS ← 用户配置 ← 项目配置，来源取最后写入的那层；
    - auto_approve_workflow：上限 = 用户级显式值，用户级未设置时就是
      缺省 conductor。项目级设置了 → 有效值 = 项目级与上限在
      AUTO_APPROVE_MODES 中的较小者；项目级未设置 → 有效值 = 上限
      （两层都没设置即缺省 conductor）。来源：项目级把有效值压得低
      于上限 → "project"；否则用户级有显式值 → "user"；都没有 →
      "default"；
    - 授权六键（USER_CEILING_BOOL_KEYS）：以用户级为天花板。基线 =
      用户级显式值，用户级未设置即 DEFAULTS 值；项目文件设置了该键
      → 有效值 = 基线 and 项目值——项目 false 把键关掉（生效值即项
      目值 → 来源 "project"，含基线本就为 false 时项目 false 站住的
      情形），项目 true 抬不过基线（基线为 false 时被忽略并记入
      capped，来源仍记基线层 user / default；基线为 true 时是空操作，
      生效值即项目值 → "project"）。用户级取值不是布尔 → 原样写入
      （来源 "user"），交给 validate_config 如实报错——不做布尔合并，
      项目文件的取值不参与；
    - final_review（USER_FLOOR_BOOL_KEYS）：以用户级为地板。基线同
      上；项目文件设置了该键 → 有效值 = 基线 or 项目值——项目 true
      把键打开（生效值即项目值 → "project"），项目 false 压不过基线
      （基线为 true 时被忽略并记入 capped，来源记基线层；基线为
      false 时项目 false 站住 → "project"）。用户级取值不是布尔 →
      原样写入（来源 "user"），交给 validate_config 如实报错——不做
      布尔合并，项目文件的取值不参与；
    - assure：在 ASSURE_LEVELS 的序（standard < strict）上取基线与
      项目值中更严的一层——项目 strict 抬高生效值（来源 "project"），
      项目 standard 压不过 strict 基线（忽略并记 capped，来源记基线
      层）；两层同值时项目值站住 → "project"。基线（用户级显式值，
      未设置即缺省值 standard）不是合法档位 → 照写基线值（来源
      "user"），交给 validate_config 如实报错——项目文件的取值不参
      与，非法用户档位不得被项目值掩盖；基线合法而项目值非法 →
      照写项目值（来源 "project"），同样交给 validate_config 如实
      报错（与旧口径一致）；
    - trusted_workspaces 只认用户级文件；项目级文件出现 USER_ONLY_KEYS
      中的键 → ConfigError（消息点名路径与键）。

    单文件口径：不存在 → 跳过；超过 1 MiB、JSON 损坏 / 任一层 JSON
    对象出现重复键 / 顶层非对象 / 含未知键 → ConfigError（消息含
    文件路径）。auto_approve_workflow 任一层写了显式 null 或非法档
    位 → ConfigError（消息点名来源文件路径、键名与实际取值）。合并
    后 validate_config 非空 → ConfigError（消息为用 "; " 连接的错误
    列表）。environ 缺省取 os.environ（测试可注入）。返回新 dict，
    绝不改写 DEFAULTS。授权六键 / final_review / assure 的天花板 /
    地板只约束文件层：start 的显式参数（effective_policy）仍是最后
    一层，不受此限制。
    """
    env = os.environ if environ is None else environ
    user_path = _user_config_path_from(env)
    project_path = project_config_path(repo_root)
    user_data = _read_config_object(user_path)
    project_data = _read_config_object(project_path)

    # 单文件形状检查（既有口径）：未知键按文件点名
    for path, data in ((user_path, user_data),
                       (project_path, project_data)):
        if data is not None:
            unknown = sorted(set(data) - set(DEFAULTS))
            if unknown:
                raise ConfigError(_ERR_UNKNOWN_KEYS % (
                    path, ", ".join(unknown), ", ".join(sorted(DEFAULTS))))

    # trusted_workspaces 只认用户级：项目级文件出现即拒绝
    for key in USER_ONLY_KEYS:
        if project_data is not None and key in project_data:
            raise ConfigError(_ERR_USER_ONLY_KEY % (key, project_path))

    merged = copy.deepcopy(DEFAULTS)
    sources = dict.fromkeys(DEFAULTS, "default")
    capped = []

    # 普通键：用户层 → 项目层依次覆盖；来源取最后写入层。
    # auto_approve_workflow / 授权六键 / final_review / assure 两层都
    # 不在此写入：各自的序语义见下（普通键的合并不受影响）。
    for data, source in ((user_data, "user"), (project_data, "project")):
        if data is None:
            continue
        for key, value in data.items():
            if (key == "auto_approve_workflow"
                    or key in USER_CEILING_BOOL_KEYS
                    or key in USER_FLOOR_BOOL_KEYS
                    or key == "assure"):
                continue
            merged[key] = value
            sources[key] = source
    # auto_approve_workflow：上限 = 用户级显式值，用户级未设置时就是
    # 缺省值 conductor —— 项目文件只能下调、最高到缺省，不能把权限
    # 提到缺省之上（要用 path / all，用户必须显式写出更高的值）。
    user_mode = user_data.get("auto_approve_workflow") if user_data else None
    project_mode = (project_data.get("auto_approve_workflow")
                    if project_data else None)
    # L1：显式 null（文件写了该键且取值为 null）不是「未设置」——
    # 连同非法档位（含布尔）一样，先于取值序比较抛 ConfigError，
    # 点名来源文件路径、键名与实际取值。
    for source_path, data in ((user_path, user_data),
                              (project_path, project_data)):
        present = (data is not None
                   and "auto_approve_workflow" in data)
        if present and data["auto_approve_workflow"] not in AUTO_APPROVE_MODES:
            raise ConfigError(
                "auto_approve_workflow in %s must be one of %s; got %s"
                % (source_path, ", ".join(AUTO_APPROVE_MODES),
                   data["auto_approve_workflow"]))
    ceiling = (user_mode if user_mode is not None
               else DEFAULTS["auto_approve_workflow"])
    if user_mode is not None or project_mode is not None:
        if project_mode is not None:
            effective = min(ceiling, project_mode,
                            key=AUTO_APPROVE_MODES.index)
        else:
            effective = ceiling
        merged["auto_approve_workflow"] = effective
        if project_mode is not None and (
                AUTO_APPROVE_MODES.index(project_mode)
                < AUTO_APPROVE_MODES.index(ceiling)):
            sources["auto_approve_workflow"] = "project"
        elif user_mode is not None:
            sources["auto_approve_workflow"] = "user"
        else:
            sources["auto_approve_workflow"] = "default"

    # 授权六键：用户级是天花板 —— 基线 = 用户级显式值（未设置即
    # DEFAULTS 值）；项目文件只能把键关掉，项目级 true 抬不过基线。
    # 来源口径：项目值即为生效值（未被 capped）→ "project"；否则
    # 用户级有显式值 → "user"；否则 "default"。
    for key in USER_CEILING_BOOL_KEYS:
        user_set = user_data is not None and key in user_data
        project_set = (project_data is not None and key in project_data)
        if user_set and not isinstance(user_data[key], bool):
            # 用户级取值不是布尔：原样写入，交给 validate_config 如实报错
            # ——不做任何布尔合并（项目文件的取值不参与）
            merged[key] = user_data[key]
            sources[key] = "user"
            continue
        base = user_data[key] if user_set else DEFAULTS[key]
        if not project_set:
            merged[key] = base
            sources[key] = "user" if user_set else "default"
            continue
        project_value = project_data[key]
        if isinstance(project_value, bool):
            effective = base and project_value
            merged[key] = effective
            if project_value is True and not base:
                # 项目文件想放宽：忽略项目值、保留基线并记入 capped
                capped.append(key)
                sources[key] = "user" if user_set else "default"
            elif effective == project_value:
                sources[key] = "project"
            else:
                sources[key] = "user" if user_set else "default"
        else:
            # 非布尔项目值：照写原始值，validate_config 如实报错
            # （旧口径——非法形状由合并后校验收口，绝不静默吞掉）
            merged[key] = project_value
            sources[key] = "project"

    # final_review：用户级是地板 —— 项目文件只能把键打开，项目级
    # false 压不过基线（缺省 true，用户级未设置时项目文件关不掉）。
    for key in USER_FLOOR_BOOL_KEYS:
        user_set = user_data is not None and key in user_data
        project_set = (project_data is not None and key in project_data)
        if user_set and not isinstance(user_data[key], bool):
            # 用户级取值不是布尔：原样写入，交给 validate_config 如实报错
            # ——不做任何布尔合并（项目文件的取值不参与）
            merged[key] = user_data[key]
            sources[key] = "user"
            continue
        base = user_data[key] if user_set else DEFAULTS[key]
        if not project_set:
            merged[key] = base
            sources[key] = "user" if user_set else "default"
            continue
        project_value = project_data[key]
        if isinstance(project_value, bool):
            effective = base or project_value
            merged[key] = effective
            if project_value is False and base is True:
                # 项目文件想关闭：忽略项目值、保留基线并记入 capped
                capped.append(key)
                sources[key] = "user" if user_set else "default"
            elif effective == project_value:
                sources[key] = "project"
            else:
                sources[key] = "user" if user_set else "default"
        else:
            # 非布尔项目值：照写原始值，validate_config 如实报错
            # （旧口径——非法形状由合并后校验收口，绝不静默吞掉）
            merged[key] = project_value
            sources[key] = "project"

    # assure：只能上调 —— 在 ASSURE_LEVELS 的序（standard < strict）
    # 上取基线与项目值中更严的一层；更低的项目值被忽略并记 capped。
    user_assure_set = user_data is not None and "assure" in user_data
    project_assure_set = (project_data is not None
                          and "assure" in project_data)
    assure_base = user_data["assure"] if user_assure_set else DEFAULTS["assure"]
    if not project_assure_set:
        merged["assure"] = assure_base
        sources["assure"] = "user" if user_assure_set else "default"
    else:
        project_value = project_data["assure"]
        base_ok = assure_base in ASSURE_LEVELS
        project_ok = project_value in ASSURE_LEVELS
        if not base_ok:
            # 基线（用户级显式值；缺省值恒合法）不是合法档位：照写
            # 基线值，交给 validate_config 如实报错——项目文件的取值
            # 不参与合并，非法用户档位不得被项目值掩盖
            merged["assure"] = assure_base
            sources["assure"] = "user" if user_assure_set else "default"
        elif not project_ok:
            # 项目级非法档位：照写项目值，validate_config 如实报错
            # （与旧口径一致，靠 merge 后校验收口）
            merged["assure"] = project_value
            sources["assure"] = "project"
        else:
            effective = max(assure_base, project_value,
                            key=ASSURE_LEVELS.index)
            merged["assure"] = effective
            if (ASSURE_LEVELS.index(project_value)
                    < ASSURE_LEVELS.index(assure_base)):
                capped.append("assure")
                sources["assure"] = "user" if user_assure_set else "default"
            elif effective == project_value:
                sources["assure"] = "project"
            else:
                sources["assure"] = "user" if user_assure_set else "default"

    problems = validate_config(merged)
    if problems:
        raise ConfigError("; ".join(problems))
    return {"config": merged, "sources": sources, "capped": sorted(capped)}


def load_config(repo_root, *, environ=None):
    """合并 DEFAULTS ← 用户配置 ← 项目配置 → 校验后的新 dict。

    返回全部键的扁平 dict；语义同 load_config_with_sources 的
    "config" 一侧（见其 docstring：授权六键的天花板、final_review
    的地板与 assure 的只升不降都已在合并时生效）。本函数只是上者的
    ["config"] 取值薄封装：不重复读文件、不复制合并逻辑。environ
    缺省取 os.environ（测试可注入）；返回新 dict，绝不改写 DEFAULTS。
    """
    return load_config_with_sources(repo_root, environ=environ)["config"]


def merge_options(config, overrides):
    """overrides 非 None 值覆盖 config 同名键 → 校验后的新 dict。

    overrides 出现 DEFAULTS 之外的键 → ConfigError（消息形如
    _ERR_UNKNOWN_KEYS，点名 "overrides" 与合法键清单）；overrides 中
    值为 None 的键被忽略；结果过 validate_config，非空 → ConfigError
    （消息为用 "; " 连接的错误列表）；绝不改写入参。
    """
    unknown = sorted(set(overrides) - set(DEFAULTS))
    if unknown:
        raise ConfigError(_ERR_UNKNOWN_KEYS % (
            "overrides", ", ".join(unknown), ", ".join(sorted(DEFAULTS))))
    merged = copy.deepcopy(config)
    for key, value in overrides.items():
        if value is None:
            continue
        merged[key] = value
    problems = validate_config(merged)
    if problems:
        raise ConfigError("; ".join(problems))
    return merged


def canonical_workspace(path) -> str:
    """规范化工作区路径（信任清单与信任判断共用的同一形式）。

    os.path.realpath(os.path.abspath(path))；Windows 上再做
    os.path.normcase（盘符与全路径小写、正斜杠转反斜杠），使大小写
    与分隔符变体归一。返回 str。
    """
    resolved = os.path.realpath(os.path.abspath(str(path)))
    if os.name == "nt":
        resolved = os.path.normcase(resolved)
    return resolved


def is_trusted(config, path) -> bool:
    """path 已在 config 的 trusted_workspaces 信任清单中 → True。

    清单里存的是用户给的路径原文；本助手对清单每一项与 path 都现算
    canonical_workspace 再做相等比较（不做任何迁移）。清单为空或缺
    键 → False。
    """
    canonical = canonical_workspace(path)
    for entry in config.get("trusted_workspaces") or ():
        if canonical_workspace(entry) == canonical:
            return True
    return False
