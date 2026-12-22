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
      1. stdin 非 JSON / 非 dict → bad_payload；stdin 按 UTF-8 字节读入
         再解码（宿主写 UTF-8；Windows 上 Python 3.7 的文本流默认区域
         编码会把非 ASCII 路径解坏）；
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
         realpath(root) 之内 → path_outside；严格位于仓库内但 Windows
         Python 3.7 上 root 到 path 的任一段是 reparse point（realpath
         不解析 junction / 目录符号链接，盲区）→ path_unresolved_link
         （多弹卡，不放行）；否则放行；
     10. mode == "conductor"：
           - 相对路径 → relative_path（本档只认绝对路径；canonical 归一
             不为它计算——L6：先过门、后归一）；
           - real = realpath 归一后的提交路径；
           - config.is_trusted(cfg, root) 为假 → workspace_untrusted
             （宿主确认卡照常弹出）；
           - 函数内 from runtime import state，state.discover_tasks(root)
             后逐个读取 active 桶任务（status 为 active / waiting_user；
             status == waiting_user 的任务整个跳过——暂停或停泊的任务不
             派发，残留预约脚本同样不放行）；每个任务 load_state 重读后
             再核 status 仍为 active，否则整个跳过（M9：发现快照与扫描
             读之间任务可能已暂停 / 收尾；读不到（None）或不是对象的
             任务同样整个跳过）；
             任一批次 reservation == "reserved"、run 不在途（没有 run，或 run.state 已终结——
             run 绑定后预约不释放，在途批次的脚本再提交会被自动放行，
             宿主上会两份 Worker 并发写同一批文件）、realpath(script)
             与 real 相同且脚本字节 SHA-256 等于批次登记的 script_sha256
             （同真实路径且同内容——H5：compile 与提交之间被改写的脚
             本不再放行）→ 命中；多个命中取批次号最小的（并列取任务
             目录名字典序）；每个任务的 load_state 与每份脚本摘要计算
             前都查共享单调截止期，耗尽即停止扫描（M11，见「钩子预算」）；
           - 命中即放行（确凿证据——即使别的任务文件损坏也放行）；
             扫描中止且无命中 → budget_exhausted；
           - 无命中且 corrupt 桶非空或读取任务状态时出任何异常 →
             ledger_unreadable（不能排除，不猜；corrupt 桶的任务目录名
             以 repr() 进 detail——换行等控制字符不破坏单行观测面）；
           - 无命中且干净账本但有路径匹配批次因摘要问题被跳过 → 弃权
             script_digest_missing（登记摘要不可用或脚本读不到）/ 
             script_digest_mismatch（盘上字节哈希对不上登记摘要）；
           - 否则 → script_not_reserved。
     第 10 步不经过写者守卫：预约的事实是「任务账本里有一条
     reservation == "reserved" 的批次、脚本真实路径一致且脚本内容一致」，
     账本在会话工作区（ZCODE_PROJECT_DIR）的 .glm-conductor/tasks/ 下，
     任务的预约落在独立 worktree 上时判定照样成立。discovery 的
     terminal / needs_migration / orphaned 桶不参与匹配（已收尾任务、
     pre-3.2 旧账本、无 state.json 的目录都不可能持有活的 v3.2 预约）。

路径口径：
    全部比较用 realpath 归一 + Windows normcase（盘符与大小写）。
    「严格位于……之内」= normcase(realpath(path)) 以 normcase(realpath(root))
    + os.sep 开头（root 归一结果自身以分隔符收尾时前缀取其原样；path
    归一结果等于 root 归一结果时不算之内——L6 的根目录口径）。归一的实际能力随解释器不同：
    末段符号链接在所有解释器上经 os.readlink 显式解引用；其余链接
    （目录符号链接与 junction）在 POSIX 与 Windows 的 Python 3.8+ 上由
    realpath 解析；Windows 的 Python 3.7 上 realpath 不解析其它任何链
    接（也不展开 8.3 短名）——本机 3.7.9 实测，`path` 档在那里对经过
    reparse point 的路径直接弃权（见 _unresolved_link_component），
    不做「盲目放行」。conductor 档只认绝对路径（compile 返回的就是
    绝对路径），相对路径一律弃权——宿主日志不记钩子的 stderr，无法
    事后取证解析基准，用规则规避而不是探针。

stderr 观测面：
    弃权一行 `PERMISSION_HOOK abstain: reason=<code> detail=…`；所有
    stderr 写出经 warn_stderr 走 sys.stderr.buffer 的 UTF-8 字节（失败
    不抛）——非 ASCII 的仓库根 / 弃权 detail 路径在 Windows 区域编码
    （如 cp936）的文本流上可能编码失败，而那时 stdout 的放行决策可能
    已经写出。原因码恰十八值：bad_payload / payload_too_large /
    bad_event /
    bad_tool / bad_tool_input / runtime_unavailable / config_unreadable /
    disabled / non_path_submission / path_outside / path_unresolved_link /
    workspace_untrusted / relative_path / script_not_reserved /
    script_digest_missing / script_digest_mismatch /
    ledger_unreadable / budget_exhausted。放行一行 `PERMISSION_HOOK allow: mode=<mode>
    kind=<kind> repo_root=<root> repo_root_source=<源>`，conductor 档
    末尾追加 ` task=<task_id> batch=<k>`。观测面独立于 stdout 决策契约。

纯本地红线：
    零写盘、零联网、零 git 子进程，timeoutMs 5000 内完成——纯只读。

钩子预算（M11）：
    main() 启动即取共享单调截止期 = time.monotonic() + (5000 − 600) ms
    （hooks.json timeoutMs=5000 的进程内镜像减 600 ms 安全余量；HOOK_
    TIMEOUT_MS / RESERVE_MS 常量镜像，不读 hooks.json）。stdin 只读
    MAX_STDIN_BYTES（1 MiB）——再多只读 1 字节用于判超（超出即弃权
    payload_too_large）。账本扫描（_reserved_hit）在每个任务的
    load_state 与每份脚本摘要计算前查该截止期，耗尽即停止扫描并以
    budget_exhausted 弃权（此前的命中照常成立——命中优先于预算旗标）。

fail-open 契约：
    全路径只放行或弃权，绝不输出拒绝决策、绝不阻断权限请求；钩子自身崩
    溃 → stdout 空 + stderr 一行 "ENFORCEMENT DEGRADED:
    permission_request_workflow failed: ..." 后 exit 0（经 warn_stderr
    的 UTF-8 字节写，失败不抛）。绝不存在输出非空且 exit 非 0 的路径。
"""

import json
import os
import stat
import sys
import time

# 接线插件根以复用 runtime（钩子脚本与 runtime/ 同插件）；与 stop_gate.py
# 同款——顶层只接线 sys.path，不 import runtime：runtime 一律在 main()
# 内函数导入，导入失效落进 main 的 runtime_unavailable 分支或 __main__ 的
# fail-open 外壳（ENFORCEMENT DEGRADED + exit 0），进程不以 traceback 退出
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

# —— 钩子预算（hooks.json PermissionRequest timeoutMs=5000 的进程内镜像，
#    不读文件；与 stop_gate.py 的守卫总预算同口径） ——
HOOK_TIMEOUT_MS = 5000.0
RESERVE_MS = 600.0
# stdin 字节上限（M11）：宿主推送的载荷再大也只读这么多，超出即弃权
MAX_STDIN_BYTES = 1024 * 1024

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

def warn_stderr(message):
    """向 stderr 写一行提示。

    走 sys.stderr.buffer 显式 UTF-8 字节写：Windows 管道默认 locale 编
    码对非 ASCII 报文可能编码失败（UnicodeEncodeError）——非 ASCII 的
    仓库根 / 弃权 detail 路径正是本钩子观测行的常态内容，那会把一次提
    示整个吞掉，甚至毁掉已写出的 stdout 放行决策的配套观测行。写入本身
    也容错——提示失败绝不能反过来让钩子崩溃（fail-open）。
    """
    text = message.rstrip("\n") + "\n"
    try:
        stream = getattr(sys.stderr, "buffer", None)
        if stream is not None:
            stream.write(text.encode("utf-8", "replace"))
            stream.flush()
        else:  # 防御：无 buffer（如被重载的文本流）时退回文本写
            sys.stderr.write(text)
    except Exception:
        pass


def _abstain(reason, detail):
    """弃权观测行：stderr 一行原因码（决策仍为 stdout 空 + exit 0）。"""
    warn_stderr(ABSTAIN_LINE_TEMPLATE % (reason, detail))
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
    """路径归一（判定链所有路径比较的统一口径）。

    归一的实际能力随解释器不同：末段符号链接在所有解释器上经
    os.readlink 显式解引用（见 _readlink_target，3.7 兼容）；其余链接
    （目录符号链接与 junction）在 POSIX 与 Windows 的 Python 3.8+ 上由
    realpath 解析；Windows 的 Python 3.7 上 realpath 不解析其它任何链
    接（也不展开 8.3 短名，本机 3.7.9 实测）。故 path 档在 Windows
    Python 3.7 上对经过 reparse point 的路径直接弃权
    （见 _unresolved_link_component），不盲目放行。Windows 上再
    normcase（盘符与大小写、分隔符变体）。"""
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
    """path 归一后是否严格位于 root 目录之下（等于 root 本身不算）。

    root 归一后自身以分隔符收尾（POSIX 的 "/"、Windows 的盘符根
    "C:\\"）时前缀取 root 归一结果原样——不再二次拼接 os.sep 把
    "//"、"C:\\\\" 这类畸形前缀比出来；path 归一结果等于 root 归一
    结果时同样 False（等于 root 本身不算「之内」）。"""
    path_real = _canonical(path)
    root_real = _canonical(root)
    if path_real == root_real:
        return False
    prefix = root_real if root_real.endswith(os.sep) else root_real + os.sep
    return path_real.startswith(prefix)


def _unresolved_link_component(path, root):
    """Windows + Python 3.7 专用：这个解释器的 os.path.realpath 不解析
    junction 与目录符号链接，逐段 os.lstat 找出 root 到 path 之间第一个
    reparse point；没有链接、不适用（非 Windows 或 3.8+）、某段不存在
    → None。path 须已严格位于 root 之内（调用方先判）。"""
    if os.name != "nt" or sys.version_info >= (3, 8):
        return None
    current = root
    for part in os.path.relpath(path, root).split(os.sep):
        if part in ("", ".", ".."):
            continue
        current = os.path.join(current, part)
        try:
            st = os.lstat(current)
        except OSError:
            return None
        if getattr(st, "st_file_attributes", 0) \
                & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return current
    return None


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

# 批次登记脚本摘要的合法形态（64 位小写十六进制）；re 不进顶层 import
# （纯度锚：顶层 import 恰 json / os / stat / sys），_reserved_hit 内
# 编译使用
_SCRIPT_SHA256_PATTERN = r"^[0-9a-f]{64}$"

def _hit_sort_key(hit):
    """命中排序键：批次号最小者优先（非整数批号排最后），并列取任务
    目录名字典序（discover_tasks 的 active 桶已按目录名排序）。"""
    number = hit["batch"]
    if isinstance(number, int) and not isinstance(number, bool):
        return (0, number, hit["order"])
    return (1, 0, hit["order"])


def _reserved_hit(root, real, deadline):
    """扫描任务账本找「活预约批次登记的脚本」命中（conductor 档第 10 步）。

    只读（零写盘、零联网、零 git 子进程）。返回五元组
    (hit, error, corrupt_ids, digest_problem, budget_gone)：
      hit           = (task_id, batch_number) 或 None——active 桶任务中
                      status 为 waiting_user 的整个跳过（暂停或停泊的任
                      务不派发，残留预约同样不放行）；任一批次
                      reservation == "reserved"、submit != "unknown"
                      （提交结果未知 → 按可能正在执行对待，不放行）且
                      run 不在途（没有 run 或 run.state 已终结）且
                      realpath(script) 归一后与 real 相同且脚本字节的
                      SHA-256 等于批次登记的 script_sha256（同真实路径
                      且同内容）→ 命中；多个命中取批次号最小的；
      error         = 每次任务重读时捕获的异常或 None（重读后 status
                      不是 active 的任务整个跳过——发现时 active 不代表
                      扫描时仍 active，M9 的读后再核；读不到（None）或
                      不是对象的任务同样整个跳过）；
      corrupt_ids   = discovery["corrupt"] 桶中的损坏任务 id 列表；
      digest_problem= 最后一个因摘要问题被跳过的路径匹配批次的代码
                      （script_digest_missing：登记摘要不是 64 位小写
                      十六进制或脚本文件读不到；script_digest_mismatch：
                      盘上字节哈希对不上登记摘要），无则 None；
      budget_gone   = True 表示扫描中途预算耗尽（每个任务的 load_state
                      与每份脚本摘要计算前都查共享单调截止期，耗尽即停
                      止扫描；此前的命中照常成立——命中优先于预算旗标）。
    """
    import hashlib
    import re
    from runtime import state
    digest_pattern = re.compile(_SCRIPT_SHA256_PATTERN)
    discovery = state.discover_tasks(root)
    corrupt_ids = [name for name, _reason in discovery["corrupt"]]
    hits = []
    error = None
    digest_problem = None
    budget_gone = False
    for order, (task_id, status) in enumerate(discovery["active"]):
        if status == "waiting_user":
            # 暂停 / 停泊任务整个跳过：暂停阻止新派发（规格 3.7），
            # 残留预约脚本同样不为它自动放行
            continue
        if time.monotonic() >= deadline:
            # M11：预算耗尽即停止扫描（本任务及后续任务不再读取）；
            # 此前已收集的命中仍成立
            budget_gone = True
            break
        try:
            loaded = state.load_state(root, task_id)
        except Exception as exc:  # 读取异常 → 不能排除，记录后继续扫
            error = exc
            continue
        if not isinstance(loaded, dict):
            # 任务目录在发现与重读之间消失（load_state → None）或读到的不是
            # 对象：整个跳过，不让 AttributeError 逃到进程外壳
            continue
        if loaded.get("status") != "active":
            # M9：load_state 重读后再核任务状态——discovery 的 active
            # 桶只是发现时刻的快照，扫描时已暂停（waiting_user）或
            # 已收尾（completed 等终态）的任务整个跳过
            continue
        for batch in (loaded.get("batches") or []):
            if not isinstance(batch, dict):
                continue
            if batch.get("reservation") != "reserved":
                continue
            if batch.get("submit") == "unknown":
                # 提交结果未知（合同 2.9：按可能正在执行对待）——可能
                # 正有一个未核实的 run 在写同一批文件，再放行同一脚本
                # 会并发出两份 Worker；核实到 run 就 launch 绑定、确认
                # 没有 run 就 --release 复位后重新 reserve，不经这里
                continue
            run = batch.get("run")
            if isinstance(run, dict) \
                    and run.get("state") not in state.TERMINAL_RUN_STATES:
                # run 在途（running / unknown 等非终结态）→ 预约仍被这
                # 次 run 占用：再放行同一脚本会在宿主上并发出两份 Worker
                continue
            script = batch.get("script")
            if not isinstance(script, str) or not script:
                continue
            if _canonical(script) != real:
                continue
            expected = batch.get("script_sha256")
            if not isinstance(expected, str) \
                    or not digest_pattern.match(expected):
                digest_problem = "script_digest_missing"
                continue
            if time.monotonic() >= deadline:
                # M11：摘要计算前再查预算——读取脚本字节也可能是大文件
                # I/O，耗尽即停（本批次摘要不再计算）
                budget_gone = True
                break
            try:
                with open(script, "rb") as handle:
                    actual = hashlib.sha256(handle.read()).hexdigest()
            except OSError:
                digest_problem = "script_digest_missing"
                continue
            if actual != expected:
                digest_problem = "script_digest_mismatch"
                continue
            hits.append({"batch": batch.get("batch"),
                         "task": task_id,
                         "order": order})
        if budget_gone:
            # 预算耗尽：外层任务循环同样停止（本任务剩余批次不再看）
            break
    hit = None
    if hits:
        best = min(hits, key=_hit_sort_key)
        hit = (best["task"], best["batch"])
    return hit, error, corrupt_ids, digest_problem, budget_gone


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
    task=/batch= 附加段；摘要行经 warn_stderr 的 UTF-8 字节写——仓库根
    与路径都可能非 ASCII，文本流在区域编码下可能编码失败，而那时
    stdout 的放行决策已经写出）。"""
    emit_allow_json(mode, kind, task_id, batch)
    suffix = ""
    if task_id is not None:
        suffix = ALLOW_LINE_SUFFIX_TEMPLATE % (task_id, batch)
    warn_stderr(
        ALLOW_LINE_TEMPLATE % (mode, kind, root, root_source)
        + suffix)
    return 0


# —— 主流程 ——

def main():
    """主流程：判定链十步，顺序固定，任一不过即弃权（stdout 空 +
    stderr 一行原因码）；全过才放行（stdout 决策 JSON + stderr 摘要）。
    runtime 只在此函数内导入（模块顶层零 runtime import）。"""
    # 共享单调截止期先行（M11）：5000 ms 宿主预算 − 600 ms 安全余量。
    # 判定链任何耗时环节都以它为界；账本扫描在预算耗尽时弃权
    # budget_exhausted（确认卡照常弹出）
    deadline = time.monotonic() + (HOOK_TIMEOUT_MS - RESERVE_MS) / 1000.0

    # (1) stdin 解析失败 / 非 JSON / 非 dict → 弃权（读不出事件就放不了行）。
    #     按 UTF-8 字节读入再解码：宿主写 UTF-8；Windows 上 Python 3.7 的
    #     文本流默认区域编码（本机 cp936）会把非 ASCII 路径解坏（JSONDecodeError
    #     或路径字符变样）→ bad_payload 弃权 → 「确认一次之后不再弹卡」永不成立
    try:
        stream = getattr(sys.stdin, "buffer", None)
        if stream is not None:
            raw = stream.read(MAX_STDIN_BYTES + 1)
        else:  # 防御：无 buffer（如被重载的文本流）时退回文本读
            raw = sys.stdin.read(MAX_STDIN_BYTES + 1)
    except Exception as exc:
        return _abstain("bad_payload", "stdin is not valid JSON: %r" % (exc,))
    if len(raw) > MAX_STDIN_BYTES:
        # M11：字节上限——宿主推送再大的载荷也只读这么多，超出即弃权
        # （stdin 截断读不会把进程拖过宿主 5 秒硬杀）
        return _abstain("payload_too_large",
                        "stdin exceeded %d bytes" % (MAX_STDIN_BYTES,))
    try:
        if isinstance(raw, bytes):
            payload = json.loads(raw.decode("utf-8"))
        else:  # 防御：无 buffer（如被重载的文本流）时退回文本读
            payload = json.loads(raw)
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
        warn_stderr(ABSTAIN_LINE_TEMPLATE % (
            "runtime_unavailable",
            "cannot import runtime.config from plugin root %s: %r"
            % (PLUGIN_ROOT, exc)))
        warn_stderr(DEGRADED_RUNTIME_MESSAGE_TEMPLATE % (exc,))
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
        #     严格位于 realpath(root) 之内；Windows Python 3.7 上
        #     realpath 不解析 junction / 目录符号链接，root→path 任一段
        #     是 reparse point → 弃权（多弹卡，不放行）
        candidate = path if os.path.isabs(path) else os.path.join(root, path)
        if not _strictly_under(candidate, root):
            return _abstain(
                "path_outside",
                "path_raw=%r path_real=%r repo_root=%r repo_root_source=%s"
                % (path, _canonical(candidate), root, root_source))
        link = _unresolved_link_component(_canonical(candidate),
                                          _canonical(root))
        if link is not None:
            return _abstain(
                "path_unresolved_link",
                "path_raw=%r path_real=%r repo_root=%r link=%r"
                % (path, _canonical(candidate), root, link))
        return _allow(root_source, mode, kind, root)

    # (10) conductor 档：绝对路径门 → 信任门 → 账本预约匹配。
    #      绝对路径门在前（L6：归一路径 real 只在过门之后才算——相对
    #      路径不触碰 _canonical）；过门后 real 先算
    #      （workspace_untrusted / script_not_reserved 的 detail 都要点
    #      名 path_raw / path_real / repo_root）
    if not os.path.isabs(path):
        return _abstain(
            "relative_path",
            "path_raw=%r repo_root=%r repo_root_source=%s"
            % (path, root, root_source))
    real = _canonical(path)
    if not config.is_trusted(cfg, root):
        return _abstain(
            "workspace_untrusted",
            "path_raw=%r path_real=%r repo_root=%r repo_root_source=%s"
            % (path, real, root, root_source))
    hit, error, corrupt_ids, digest_problem, budget_gone = _reserved_hit(
        root, real, deadline)
    if hit is not None:
        # 命中即确凿证据：即使别的任务文件损坏也放行
        return _allow(root_source, mode, kind, root,
                      task_id=hit[0], batch=hit[1])
    if budget_gone:
        # 预算耗尽（M11）：扫描中止且无命中 → 弃权（宿主确认卡照常弹出）
        return _abstain(
            "budget_exhausted",
            "path_raw=%r path_real=%r repo_root=%r repo_root_source=%s"
            % (path, real, root, root_source))
    if error is not None or corrupt_ids:
        # 无命中且不能排除（损坏文件 / 读取异常）→ 不猜，弃权
        parts = []
        if corrupt_ids:
            parts.append("corrupt tasks: %s" % ", ".join(
                repr(name) for name in corrupt_ids))
        if error is not None:
            parts.append("read error: %r" % (error,))
        return _abstain("ledger_unreadable", "; ".join(parts))
    detail = ("path_raw=%r path_real=%r repo_root=%r repo_root_source=%s"
              % (path, real, root, root_source))
    if digest_problem is not None:
        # 无命中且干净账本但有路径匹配批次因摘要问题被跳过 → 弃权并点
        # 名原因码（script_digest_missing / script_digest_mismatch），
        # detail 与 script_not_reserved 同形（观测面同形，宿主确认卡照
        # 常弹出）
        return _abstain(digest_problem, detail)
    return _abstain("script_not_reserved", detail)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # fail-open：只放行或弃权，绝不阻断权限请求
        warn_stderr(DEGRADED_FAILURE_MESSAGE_TEMPLATE % (exc,))
        sys.exit(0)
