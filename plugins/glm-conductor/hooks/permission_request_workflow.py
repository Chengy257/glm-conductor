#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3 PermissionRequest 钩子——CreateWorkflow 配置驱动免确认。

职责：
    以 ZCode 插件钩子（hooks/hooks.json 声明，matcher "CreateWorkflow"）
    按 PermissionRequest 事件挂载：宿主权限请求层对 CreateWorkflow 提交
    弹确认卡时，本钩子与 UI 授权卡在请求层并发竞速、先到先得（机制依据
    v2.7 B0 spike：alwaysAsk 只挡 PreToolUse 升级层，不挡请求层应答）。
    放行即输出 decision:{behavior:"allow"} 直接应答；其余一律弃权
    （stdout 空，默认人工确认行为不变）。

    v3 裁定：免确认默认开启，由仓库配置键 auto_approve_workflow 决定，
    不依赖任何任务账本状态；path 型、内联 script、saved 三种提交按模式
    放行。任一配置文件存在但（无法解析 / 顶层非 JSON 对象 / 含未知键 /
    auto_approve_workflow 取值不合法，含布尔）时弃权交还宿主确认卡
    （与 CLI 对同一文件报 ConfigError 同口径），绝不静默落回默认值或
    另一个来源；文件不存在仍按缺省处理。

配置键 auto_approve_workflow（语义与 runtime/config.py 同步，读取自足）：
      "all"  → 放行全部 CreateWorkflow 提交（path / inline / saved）；
      "path" → 只放行 path 型，且脚本必须位于被检查仓库根之内；
      "off"  → 一律弃权（交还宿主确认卡）。
    合法取值恰为字符串 "all"、"path"、"off"（区分大小写）；缺省
    "all"。两个配置文件都读取（先项目后用户）：任一文件存在但无法解
    析 / 顶层不是对象 / 含未知键 / auto_approve_workflow 取值不合法
    （含布尔）→ 弃权（config_unreadable），绝不落到另一个来源或默认
    值；之后取值：项目文件提供键 → 用它，否则用户文件提供键 → 用它
    ，否则缺省。
    文件不存在 → 视为未提供。来源依序：
      1. <root>/.glm-conductor/config.json
      2. $GLM_CONDUCTOR_HOME/config.json（env 非空时）或
         ~/.glm-conductor/config.json

判定链（顺序固定，任一不过即弃权 = stdout 空 + exit 0）：
      1. stdin 非法 JSON / 非 dict → bad_payload；
      2. hookEventName != "PermissionRequest" → bad_event；
      3. toolName != "CreateWorkflow" → bad_tool；
      4. 配置解析（项目与用户两个文件都读取，先项目后用户；文件缺失
         视为未提供）：mode == "off" → disabled；任一文件存在但
         （无法解析 / 顶层非对象 / 含未知键 / auto_approve_workflow
         取值不合法，含布尔）→ config_unreadable（绝不落到另一来源
         或缺省）；
      5. toolInput 非 dict → bad_tool_input；
      6. 提交类型判定：toolInput.path 非空 str → path 型；否则
         toolInput.saved 是 dict → saved 型；否则 → 内联型（script）；
      7. path 型：os.path.abspath 归一后不严格位于 root 之内（等于
         root 本身不算）→ path_outside；内联/saved 型不做路径检查；
      8. 内联/saved 型且 mode == "path" → inline_under_path_mode；
      9. 放行：stdout 单行 decision-only JSON（零持久化——绝不携带
         permissionUpdates / updatedPermissions / updatedInput），stderr
         一行放行摘要。

stderr 观测面：
      弃权分支一行 `PERMISSION_HOOK abstain: reason=<code> detail=…`，
      原因码恰八值：bad_payload / bad_event / bad_tool / disabled /
      config_unreadable / bad_tool_input / path_outside /
      inline_under_path_mode；放行一行
      `PERMISSION_HOOK allow: mode=<mode> kind=<kind> repo_root=<root>
      repo_root_source=<源>`。观测面独立于 stdout 决策契约。

纯本地红线（与 session_start / stop_gate 同款）：
    零 runtime import（仅 json/os/sys）、零第三方依赖、零写盘、零联网、
    无 git subprocess、timeoutMs 5000 内完成——纯只读。

fail-open 契约：
    全路径只放行或弃权，绝不输出 decision deny、绝不阻断权限请求；任何
    内部异常 → stdout 空 + stderr 一行 "ENFORCEMENT DEGRADED:
    permission_request_workflow failed: ..." 后 exit 0。绝不存在输出
    非空且 exit 非 0 的路径。

repo_root 口径：
    ZCODE_PROJECT_DIR 优先（ZCode 钩子进程注入），缺失回退当前工作
    目录——与 session_start / stop_gate 同源。
"""

import json
import os
import sys

# 降级报文模板（fail-open 契约的 stderr 一行；ENFORCEMENT DEGRADED
# 前缀与 session_start / stop_gate 一致，英文值）
DEGRADED_FAILURE_MESSAGE_TEMPLATE = (
    "ENFORCEMENT DEGRADED: permission_request_workflow failed: %r\n")

# stderr 观测行模板：弃权一行原因码 + detail，放行一行模式/类型/仓库根
# 四元组——观测面独立于 stdout 决策契约
ABSTAIN_LINE_TEMPLATE = "PERMISSION_HOOK abstain: reason=%s detail=%s\n"
ALLOW_LINE_TEMPLATE = (
    "PERMISSION_HOOK allow: mode=%s kind=%s "
    "repo_root=%s repo_root_source=%s\n")

# 配置来源弃权原因码（判定链第 4 步）：配置文件存在但无法读取（JSON
# 损坏 / 顶层非 JSON 对象 / IO 故障 / 含未知键 / auto_approve_
# workflow 取值不合法，含布尔）——与 CLI（runtime/config.py 对同一
# 文件抛 ConfigError）同口径：绝不落回默认值或另一个来源（那会把损
# 坏配置静默放大成 "all"），改为弃权交还宿主确认卡
CONFIG_UNREADABLE_REASON = "config_unreadable"

# 配置键与合法取值（恰三值字符串，区分大小写；缺省 all）
CONFIG_KEY = "auto_approve_workflow"
VALID_MODES = ("all", "path", "off")

# 与 runtime/config.py 的 DEFAULTS 键集一致（钩子不能导入 runtime，
# 这里是它的副本；tests/test_config.py 有同步断言）
CONFIG_KEYS = (
    "assure", "auto_approve_workflow", "auto_resume", "final_review",
    "max_fix_rounds", "max_resumes", "peak_days", "peak_windows",
    "skip_peak_hours", "wake_grace_minutes", "worker_model",
)

# 提交类型码（stdout message 与 stderr 观测行共用）
KIND_PATH = "path"
KIND_SAVED = "saved"
KIND_INLINE = "inline"

# 放行输出模板（decision-only：只答本请求，绝无 permissionUpdates/
# updatedPermissions/updatedInput——零持久化设计）
ALLOW_MESSAGE_TEMPLATE = (
    "glm-conductor auto-approve "
    "(config auto_approve_workflow=%s, %s submission)")


class ConfigUnreadableError(Exception):
    """配置文件存在但无法读取（JSON 损坏 / 顶层非 JSON 对象 / IO 故障
    / 含未知键 / auto_approve_workflow 取值不合法，含布尔）。

    与 CLI 口径一致（runtime/config.py 对同一文件抛 ConfigError）：
    钩子侧不猜默认值，弃权交还宿主确认卡。
    """


def _abstain(reason, detail):
    """弃权观测行：stderr 一行原因码（决策仍为 stdout 空 + exit 0）。"""
    sys.stderr.write(ABSTAIN_LINE_TEMPLATE % (reason, detail))
    return 0


def repo_root():
    """返回被检查的仓库根及其来源（ZCODE_PROJECT_DIR 优先——ZCode
    钩子进程注入；缺失回退当前工作目录），来源字符串恰两值：
    "ZCODE_PROJECT_DIR" / "cwd"。"""
    env = os.environ.get("ZCODE_PROJECT_DIR")
    if env:
        return env, "ZCODE_PROJECT_DIR"
    return os.getcwd(), "cwd"


def _read_config_mode(path):
    """读单个配置文件：合法 JSON 对象、不含未知键且 auto_approve_
    workflow 取值合法 → 返回该模式字符串；文件缺失 / 合法对象但缺键
    → None（视为该来源未提供）；文件无法打开（除缺失外的 IO 故障，
    含路径上是目录）/ 无法解析 / 顶层非 JSON 对象 / 含未知键 / 取值
    不合法（含布尔）→ 抛 ConfigUnreadableError（消息含路径与底层原
    因）——与 CLI 同口径。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return None  # 文件不存在 → 该来源未提供
    except (OSError, ValueError) as exc:
        raise ConfigUnreadableError(
            "config file %s cannot be read (%s)" % (path, exc))
    if not isinstance(data, dict):
        raise ConfigUnreadableError(
            "config file %s cannot be read (top level is not a JSON "
            "object)" % (path,))
    unknown = sorted(set(data) - set(CONFIG_KEYS))
    if unknown:
        raise ConfigUnreadableError(
            "config file %s cannot be read (unknown keys: %s; known "
            "keys: %s)" % (path, ", ".join(unknown),
                           ", ".join(CONFIG_KEYS)))
    if CONFIG_KEY not in data:
        return None
    value = data[CONFIG_KEY]
    if not isinstance(value, str) or value not in VALID_MODES:
        raise ConfigUnreadableError(
            "config file %s cannot be read (auto_approve_workflow must "
            "be one of all, path, off; got %r)" % (path, value))
    return value


def _user_config_path():
    """用户级配置文件路径：GLM_CONDUCTOR_HOME 非空取 <home>/config.json，
    否则回退 ~/.glm-conductor/config.json。"""
    home = os.environ.get("GLM_CONDUCTOR_HOME")
    if home:
        return os.path.join(home, "config.json")
    return os.path.join(
        os.path.expanduser("~"), ".glm-conductor", "config.json")


def _resolve_mode(root) -> "str":
    """两个配置文件都读取（先项目后用户），之后取值：项目文件提供键
    → 用它，否则用户文件提供键 → 用它，否则缺省 "all"。

    任一文件存在但无法解析 / 顶层非对象 / 含未知键 / 取值不合法
    （含布尔）→ ConfigUnreadableError 原样上抛（main 以
    config_unreadable 弃权，绝不落到另一个来源或缺省值）。
    """
    project_mode = _read_config_mode(
        os.path.join(root, ".glm-conductor", "config.json"))
    user_mode = _read_config_mode(_user_config_path())
    if project_mode is not None:
        return project_mode
    if user_mode is not None:
        return user_mode
    return "all"


def _classify(tool_input):
    """判定提交类型：path 非空 str → (path, 路径)；否则 saved 是 dict →
    (saved, None)；否则 → (inline, None)。"""
    path = tool_input.get("path")
    if isinstance(path, str) and path:
        return KIND_PATH, path
    if isinstance(tool_input.get("saved"), dict):
        return KIND_SAVED, None
    return KIND_INLINE, None


def _strictly_under(path, root):
    """path 归一后是否严格位于 root 目录之下（等于 root 本身不算）。"""
    path = os.path.abspath(path)
    root = os.path.abspath(root)
    return path.startswith(root + os.sep)


def _allow_message(mode, kind):
    """放行 message：形态固定，mode/kind 插值。"""
    return ALLOW_MESSAGE_TEMPLATE % (mode, kind)


def emit_allow_json(mode, kind):
    """放行输出：stdout 单行 JSON（紧凑分隔符，形态 decision-only）。"""
    output = {
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": {
                "behavior": "allow",
                "message": _allow_message(mode, kind),
            },
        },
        "suppressOutput": True,
    }
    sys.stdout.write(json.dumps(output, separators=(",", ":")) + "\n")


def main():
    """主流程：判定链九步，顺序固定，任一不过即弃权（stdout 空 +
    stderr 一行原因码）；全过才放行（stdout 决策 JSON + stderr 摘要）。"""
    # (1) stdin 解析失败 / 非 JSON / 非 dict → 弃权（读不出事件就放不了行）
    try:
        payload = json.loads(sys.stdin.read())
    except Exception as exc:
        return _abstain("bad_payload", "stdin is not valid JSON: %r" % (exc,))
    if not isinstance(payload, dict):
        return _abstain(
            "bad_payload", "top-level stdin JSON is %s, not an object"
            % (type(payload).__name__,))

    # (2)(3) 事件形状防御（matcher 本已过滤，此处二次校验）
    if payload.get("hookEventName") != "PermissionRequest":
        return _abstain(
            "bad_event", "hookEventName=%r" % (payload.get("hookEventName"),))
    if payload.get("toolName") != "CreateWorkflow":
        return _abstain(
            "bad_tool", "toolName=%r" % (payload.get("toolName"),))

    # (4) 配置模式（root 在此首次需要：项目配置相对被检查仓库根）；
    #     两个配置文件都读取，任一文件存在但（无法解析 / 顶层非对象
    #     / 取值不合法，含布尔）→ 弃权 config_unreadable（与 CLI 对
    #     同一文件报 ConfigError 同口径，绝不落到另一来源或缺省）
    root, root_source = repo_root()
    try:
        mode = _resolve_mode(root)
    except ConfigUnreadableError as exc:
        return _abstain(CONFIG_UNREADABLE_REASON, str(exc))
    if mode == "off":
        return _abstain(
            "disabled",
            "config auto_approve_workflow=off repo_root=%r "
            "repo_root_source=%s" % (root, root_source))

    # (5) toolInput 形状（非 dict 一律弃权，三种类型无从谈起）
    tool_input = payload.get("toolInput")
    if not isinstance(tool_input, dict):
        return _abstain(
            "bad_tool_input", "toolInput is %s, not an object"
            % (type(tool_input).__name__,))

    # (6) 提交类型判定
    kind, path = _classify(tool_input)

    # (7) path 型：归一后必须严格位于 root 之内（detail 四元组服务
    #     repo_root 口径 / 相对 path 归一基判别）
    if kind == KIND_PATH:
        norm_path = os.path.abspath(path)
        if not _strictly_under(path, root):
            return _abstain(
                "path_outside",
                "path_raw=%r path_norm=%r repo_root=%r repo_root_source=%s"
                % (path, norm_path, root, root_source))

    # (8) 内联/saved 型在 path 模式下弃权（path 模式只认仓库内脚本文件）
    if kind in (KIND_INLINE, KIND_SAVED) and mode == "path":
        return _abstain(
            "inline_under_path_mode",
            "mode=path kind=%s repo_root=%r repo_root_source=%s"
            % (kind, root, root_source))

    # (9) 放行：stdout 决策 JSON + stderr 一行摘要（mode/kind/root/来源）
    emit_allow_json(mode, kind)
    sys.stderr.write(ALLOW_LINE_TEMPLATE % (mode, kind, root, root_source))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # fail-open：只放行或弃权，绝不阻断权限请求
        sys.stderr.write(DEGRADED_FAILURE_MESSAGE_TEMPLATE % (exc,))
        sys.exit(0)
