#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3.2 PermissionRequest 钩子——单一配置实现 + conductor 档。

职责：
    以 ZCode 插件钩子（hooks/hooks.json 声明，matcher "CreateWorkflow"）
    按 PermissionRequest 事件挂载：宿主权限请求层对 CreateWorkflow 提交
    弹确认卡时，本钩子与 UI 授权卡在请求层并发竞速、先到先得。放行即输出
    decision:{behavior:"allow"} 直接应答；其余一律弃权（stdout 空，默认
    人工确认行为不变）。

配置：
    配置只经 runtime.config 的单一实现解析（本文件没有任何私有配置读取
    面）。effective auto_approve_workflow 已是「用户级是上限」合成后的
    结果：取值序 off < conductor < path < all，项目文件只能下调、最高到
    缺省 conductor；用户显式 off 时项目级无论写什么都 off（永远弹卡）。
    任一配置文件存在但无法解析 / 顶层非对象 / 含未知键 / 取值越界 →
    ConfigError → 弃权 config_unreadable，绝不落回另一来源或缺省。

判定链（顺序固定；任一不过即弃权 = stdout 空 + exit 0）：
      1. stdin 非 JSON / 非 dict → bad_payload；
      2. hookEventName != "PermissionRequest" → bad_event；
      3. toolName != "CreateWorkflow" → bad_tool；
      4. toolInput 非 dict → bad_tool_input；
      5. repo_root()（ZCODE_PROJECT_DIR 优先，缺失回退 cwd）；函数内
         from runtime import config——导入失败 / 任何异常 →
         runtime_unavailable（stderr 另起一行 ENFORCEMENT DEGRADED）；
         cfg = config.load_config(root)，ConfigError → config_unreadable
         （消息原样进 detail）；mode == "off" → disabled；
      6. 提交类型判定：toolInput.path 非空 str → path 型；否则 saved 是
         dict → saved 型；否则 → 内联型（script）；
      7. mode == "all" → 放行（不问类型与边界）；
      8. kind != path（inline / saved）→ non_path_submission；
      9. mode == "path"：相对路径以 repo_root 为基准（ZCODE_PROJECT_DIR
         优先，缺失回退进程工作目录），realpath 归一后不严格位于
         realpath(root) 之内 → path_outside；否则放行；
     10. mode == "conductor"：
           - config.is_trusted(cfg, root) 为假 → workspace_untrusted
             （宿主确认卡照常弹出）；
           - 相对路径 → relative_path（本档只认绝对路径）；
           - real = realpath 归一后的提交路径；
           - 函数内 from runtime import state，state.discover_tasks(root)
             后逐个读取 active 桶任务（status 为 active / waiting_user）：
             任一批次 reservation == "reserved" 且 realpath(script) 与
             real 相同 → 命中；多个命中取批次号最小的（并列取任务目录名
             字典序）；
           - 命中即放行（确凿证据——即使别的任务文件损坏也放行）；
           - 无命中且 corrupt 桶非空或读取 active 任务状态时出任何异常 →
             ledger_unreadable（不能排除，不猜）；
           - 否则 → script_not_reserved。
     第 10 步不经过写者守卫：预约的事实是「任务账本里有一条
     reservation == "reserved" 的批次且脚本路径一致」，账本在会话工作区
     （ZCODE_PROJECT_DIR）的 .glm-conductor/tasks/ 下，任务的预约落在独
     立 worktree 上时判定照样成立。discovery 的 terminal / needs_migration
     / orphaned 桶不参与匹配（已收尾任务、pre-3.2 旧账本、无 state.json
     的目录都不可能持有活的 v3.2 预约）。

路径口径：
    全部比较用 realpath 归一（符号链接、Windows junction 与 8.3 短名），
    Windows 上再 normcase（盘符与大小写）。「严格位于……之内」=
    normcase(realpath(path)) 以 normcase(realpath(root)) + os.sep 开头。
    conductor 档只认绝对路径（compile 返回的就是绝对路径），相对路径一
    律弃权——宿主日志不记钩子的 stderr，无法事后取证解析基准，用规则规
    避而不是探针。

stderr 观测面：
    弃权一行 `PERMISSION_HOOK abstain: reason=<code> detail=…`，原因码恰
    十三值：bad_payload / bad_event / bad_tool / bad_tool_input /
    runtime_unavailable / config_unreadable / disabled /
    non_path_submission / path_outside / workspace_untrusted /
    relative_path / script_not_reserved / ledger_unreadable。放行一行
    `PERMISSION_HOOK allow: mode=<mode> kind=<kind> repo_root=<root>
    repo_root_source=<源>`，conductor 档末尾追加 ` task=<task_id>
    batch=<k>`。观测面独立于 stdout 决策契约。

纯本地红线：
    零写盘、零联网、零 git 子进程，timeoutMs 5000 内完成——纯只读。

fail-open 契约：
    全路径只放行或弃权，绝不输出拒绝决策、绝不阻断权限请求；钩子自身崩
    溃 → stdout 空 + stderr 一行 "ENFORCEMENT DEGRADED:
    permission_request_workflow failed: ..." 后 exit 0。绝不存在输出非空
    且 exit 非 0 的路径。
"""

import json
import os
import sys

# 接线插件根以复用 runtime（钩子脚本与 runtime/ 同插件）；与 stop_gate.py
# 同款——顶层只接线 sys.path，不 import runtime：runtime 一律在 main()
# 内函数导入，导入失效落进 main 的 runtime_unavailable 分支或 __main__ 的
# fail-open 外壳（ENFORCEMENT DEGRADED + exit 0），进程不以 traceback 退出
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

# —— 外壳报文模板（集中定义：英文值，逐字稳定） ——

# 降级报文：钩子自身崩溃（fail-open 外壳兜住）
DEGRADED_FAILURE_MESSAGE_TEMPLATE = (
    "ENFORCEMENT DEGRADED: permission_request_workflow failed: %r\n")

# 降级报文：runtime / runtime.config 导入失败（step 5 的
# runtime_unavailable 分支；弃权行之外 stderr 另起一行）
DEGRADED_RUNTIME_MESSAGE_TEMPLATE = (
    "ENFORCEMENT DEGRADED: permission hook cannot load runtime.config: "
    "%r\n")

# stderr 观测行模板：弃权一行原因码 + detail，放行一行模式/类型/仓库根
# 四元组——观测面独立于 stdout 决策契约
ABSTAIN_LINE_TEMPLATE = "PERMISSION_HOOK abstain: reason=%s detail=%s\n"
ALLOW_LINE_TEMPLATE = (
    "PERMISSION_HOOK allow: mode=%s kind=%s "
    "repo_root=%s repo_root_source=%s")
# conductor 档放行的观测行与 message 附加段（task 与批次号；观测行收尾
# 的换行由 _allow 统一补）
ALLOW_LINE_SUFFIX_TEMPLATE = " task=%s batch=%s"
ALLOW_MESSAGE_SUFFIX_TEMPLATE = " task %s batch %s"

# 放行 message 模板（decision-only 输出的 message 字段）
ALLOW_MESSAGE_TEMPLATE = (
    "glm-conductor auto-approve "
    "(config auto_approve_workflow=%s, %s submission)")

# 提交类型码（stdout message 与 stderr 观测行共用）
KIND_PATH = "path"
KIND_SAVED = "saved"
KIND_INLINE = "inline"


# —— 判定链共用助手 ——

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


def _readlink_target(path):
    """os.readlink 解引用一次；非链接 / 读取失败 → None（调用方保持
    现形——宁可弃权，不猜）。

    单独成函数是因为部分 Windows 3.7 环境（WindowsApps Store 解释器）
    的 os.path.realpath 不解析符号链接，判定链的路径比较需要显式解
    引用补齐 3.7 兼容。
    """
    try:
        target = os.readlink(path)
    except (OSError, ValueError):
        return None
    # \\?\ 前缀归一（Windows 扩展长度前缀剥除，UNC 形式还原为常规形）
    if target.startswith("\\\\?\\UNC\\"):
        target = "\\\\" + target[8:]
    elif target.startswith("\\\\?\\"):
        target = target[4:]
    if target != "" and not os.path.isabs(target):
        target = os.path.join(os.path.dirname(path), target)
    return target


def _canonical(path):
    """路径归一（判定链所有路径比较的统一口径）：显式解引用符号链接
    （3.7 兼容——见 _readlink_target）→ realpath 归一（junction / 8.3
    短名）→ Windows 上 normcase（盘符与大小写、分隔符变体）。"""
    resolved = os.path.abspath(path)
    for _ in range(40):  # 解引用循环上限（链接环宁可不解析，不猜）
        if not os.path.islink(resolved):
            break
        target = _readlink_target(resolved)
        if target is None:
            break
        resolved = os.path.abspath(target)
    resolved = os.path.realpath(resolved)
    if os.name == "nt":
        resolved = os.path.normcase(resolved)
    return resolved


def _strictly_under(path, root):
    """path 归一后是否严格位于 root 目录之下（等于 root 本身不算）。"""
    return _canonical(path).startswith(_canonical(root) + os.sep)


def _classify(tool_input):
    """判定提交类型：path 非空 str → (path, 路径)；否则 saved 是 dict →
    (saved, None)；否则 → (inline, None)。"""
    path = tool_input.get("path")
    if isinstance(path, str) and path:
        return KIND_PATH, path
    if isinstance(tool_input.get("saved"), dict):
        return KIND_SAVED, None
    return KIND_INLINE, None


# —— conductor 档的账本扫描（只读） ——

def _hit_sort_key(hit):
    """命中排序键：批次号最小者优先（非整数批号排最后），并列取任务
    目录名字典序（discover_tasks 的 active 桶已按目录名排序）。"""
    number = hit["batch"]
    if isinstance(number, int) and not isinstance(number, bool):
        return (0, number, hit["order"])
    return (1, 0, hit["order"])


def _reserved_hit(root, real):
    """扫描任务账本找「活预约批次登记的脚本」命中（conductor 档第 10 步）。

    只读（零写盘、零联网、零 git 子进程）。返回三元组
    (hit, error, corrupt_ids)：
      hit          = (task_id, batch_number) 或 None——active 桶任务中
                     任一批次 reservation == "reserved" 且 realpath(script)
                     归一后与 real 相同即命中；多个命中取批次号最小的；
      error        = 读取 active 任务状态时捕获的异常或 None；
      corrupt_ids  = discovery["corrupt"] 桶中的损坏任务 id 列表。
    """
    from runtime import state
    discovery = state.discover_tasks(root)
    corrupt_ids = [name for name, _reason in discovery["corrupt"]]
    hits = []
    error = None
    for order, (task_id, _status) in enumerate(discovery["active"]):
        try:
            loaded = state.load_state(root, task_id)
        except Exception as exc:  # 读取异常 → 不能排除，记录后继续扫
            error = exc
            continue
        for batch in (loaded.get("batches") or []):
            if not isinstance(batch, dict):
                continue
            if batch.get("reservation") != "reserved":
                continue
            script = batch.get("script")
            if not isinstance(script, str) or not script:
                continue
            if _canonical(script) == real:
                hits.append({"batch": batch.get("batch"),
                             "task": task_id,
                             "order": order})
    hit = None
    if hits:
        best = min(hits, key=_hit_sort_key)
        hit = (best["task"], best["batch"])
    return hit, error, corrupt_ids


# —— 放行输出 ——

def _allow_message(mode, kind, task_id=None, batch=None):
    """放行 message：形态固定，mode/kind 插值；conductor 档再附
    task <task_id> batch <k>。"""
    text = ALLOW_MESSAGE_TEMPLATE % (mode, kind)
    if task_id is not None:
        text += ALLOW_MESSAGE_SUFFIX_TEMPLATE % (task_id, batch)
    return text


def emit_allow_json(mode, kind, task_id=None, batch=None):
    """放行输出：stdout 单行 JSON（紧凑分隔符，形态 decision-only）。"""
    output = {
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": {
                "behavior": "allow",
                "message": _allow_message(mode, kind, task_id, batch),
            },
        },
        "suppressOutput": True,
    }
    sys.stdout.write(json.dumps(output, separators=(",", ":")) + "\n")


def _allow(root_source, mode, kind, root, task_id=None, batch=None):
    """放行：stdout 决策 JSON + stderr 一行摘要（conductor 档附
    task=/batch= 附加段）。"""
    emit_allow_json(mode, kind, task_id, batch)
    suffix = ""
    if task_id is not None:
        suffix = ALLOW_LINE_SUFFIX_TEMPLATE % (task_id, batch)
    sys.stderr.write(
        ALLOW_LINE_TEMPLATE % (mode, kind, root, root_source)
        + suffix + "\n")
    return 0


# —— 主流程 ——

def main():
    """主流程：判定链十步，顺序固定，任一不过即弃权（stdout 空 +
    stderr 一行原因码）；全过才放行（stdout 决策 JSON + stderr 摘要）。
    runtime 只在此函数内导入（模块顶层零 runtime import）。"""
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

    # (4) toolInput 形状（先于配置闸——读不出提交形状则配置结果无从生效）
    tool_input = payload.get("toolInput")
    if not isinstance(tool_input, dict):
        return _abstain(
            "bad_tool_input", "toolInput is %s, not an object"
            % (type(tool_input).__name__,))

    # (5) repo_root + 配置解析（runtime.config 单一实现；用户级是上限）。
    #     runtime 在函数内导入：导入失败 / 任何异常 → runtime_unavailable
    #     （stderr 另起一行 ENFORCEMENT DEGRADED，绝不猜默认模式）
    root, root_source = repo_root()
    try:
        from runtime import config
    except Exception as exc:
        # 弃权行在前、降级行另起一行在后（观测面主行是原因码行）；绝不
        # 猜默认模式，交还宿主确认卡
        sys.stderr.write(ABSTAIN_LINE_TEMPLATE % (
            "runtime_unavailable",
            "cannot import runtime.config from plugin root %s: %r"
            % (PLUGIN_ROOT, exc)))
        sys.stderr.write(DEGRADED_RUNTIME_MESSAGE_TEMPLATE % (exc,))
        return 0
    try:
        cfg = config.load_config(root)
    except ValueError as exc:
        # 配置解析失败 → 弃权 config_unreadable（消息原样进 detail），
        # 绝不落回另一来源或缺省值。ConfigError 是 ValueError 子类，按
        # ValueError 捕获即完整覆盖 ConfigError 口径；同时也接住
        # runtime.config 在「项目级 auto_approve_workflow 取值非法」这一
        # 边角抛出的裸 ValueError（取值序比较对非模式值无定义），同一
        # 弃权口径处理
        return _abstain("config_unreadable", str(exc))
    mode = cfg["auto_approve_workflow"]
    if mode == "off":
        return _abstain(
            "disabled",
            "config auto_approve_workflow=off repo_root=%r "
            "repo_root_source=%s" % (root, root_source))

    # (6) 提交类型判定
    kind, path = _classify(tool_input)

    # (7) mode == "all"：不问类型与边界，一律放行
    if mode == "all":
        return _allow(root_source, mode, kind, root)

    # (8) inline / saved 在 conductor / path 档一律弃权
    if kind != KIND_PATH:
        return _abstain(
            "non_path_submission",
            "mode=%s kind=%s repo_root=%r repo_root_source=%s"
            % (mode, kind, root, root_source))

    if mode == "path":
        # (9) path 档：相对路径以 repo_root 为基准（ZCODE_PROJECT_DIR
        #     优先，缺失回退进程工作目录——宿主日志不记钩子 stderr，
        #     用规则规避解析基准不可取证的问题）；realpath 归一后须
        #     严格位于 realpath(root) 之内
        candidate = path if os.path.isabs(path) else os.path.join(root, path)
        if not _strictly_under(candidate, root):
            return _abstain(
                "path_outside",
                "path_raw=%r path_real=%r repo_root=%r repo_root_source=%s"
                % (path, _canonical(candidate), root, root_source))
        return _allow(root_source, mode, kind, root)

    # (10) conductor 档：信任门 → 绝对路径门 → 账本预约匹配。
    #      real 先算（workspace_untrusted / script_not_reserved 的 detail
    #      都要点名 path_raw / path_real / repo_root）
    real = _canonical(path)
    if not config.is_trusted(cfg, root):
        return _abstain(
            "workspace_untrusted",
            "path_raw=%r path_real=%r repo_root=%r repo_root_source=%s"
            % (path, real, root, root_source))
    if not os.path.isabs(path):
        return _abstain(
            "relative_path",
            "path_raw=%r repo_root=%r repo_root_source=%s"
            % (path, root, root_source))
    hit, error, corrupt_ids = _reserved_hit(root, real)
    if hit is not None:
        # 命中即确凿证据：即使别的任务文件损坏也放行
        return _allow(root_source, mode, kind, root,
                      task_id=hit[0], batch=hit[1])
    if error is not None or corrupt_ids:
        # 无命中且不能排除（损坏文件 / 读取异常）→ 不猜，弃权
        parts = []
        if corrupt_ids:
            parts.append("corrupt tasks: %s" % ", ".join(corrupt_ids))
        if error is not None:
            parts.append("read error: %r" % (error,))
        return _abstain("ledger_unreadable", "; ".join(parts))
    return _abstain(
        "script_not_reserved",
        "path_raw=%r path_real=%r repo_root=%r repo_root_source=%s"
        % (path, real, root, root_source))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # fail-open：只放行或弃权，绝不阻断权限请求
        sys.stderr.write(DEGRADED_FAILURE_MESSAGE_TEMPLATE % (exc,))
        sys.exit(0)
