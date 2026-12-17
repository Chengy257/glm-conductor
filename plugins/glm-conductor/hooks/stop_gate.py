#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor v3 Stop 完成守卫（hooks/hooks.json Stop 事件）。

职责：
    以 ZCode 插件钩子（hooks/hooks.json 声明）挂在 Stop 事件上的进程
    外壳：完成判定的判定本体已下沉到 runtime/completion.py（evaluate）
    ，CLI 的 finish complete 与本守卫经同一模块共用同一套检查。任一查
    失败 → stdout 单行 block JSON 请求模型续跑；pass（实施中 / 终审
    进行中）→ stderr 一行提示放行；全过任务已随判定就地完成
    （runtime.task.complete）。本钩子只是最后防线——同一套判定经
    evaluate_completion(repo_root, task_id) 暴露为可导入函数，生命周
    期 API 侧（主会话 / CLI）可显式调用。

判定序与理由文案：
    判定序（四查加两放行）、四查名（COMPLETION_CHECKS）与全部 block
    理由模板的唯一出处是 runtime/completion.py——本外壳不保留第二份
    副本，需要的名字在函数内按名导入。
    摘要：
      1. writer_guard：被其他任务持有 → 拦截并逐字报出持有者 task_id
         与 workflow_run_id；没有持有者且 workflow_runs 非空 → 拦截
         （missing writer reservation）；
      2. 实施中放行：最后一次 run 晚于最近一次验收 → pass 放行不完成，
         detail 带可能为空的越界路径清单 out_of_scope，提示归本外壳；
      3. ownership：实际改动 ⊆ blocks ownership scope 并集；
      4. 无 run 拦截：workflow_runs 为空 → block（check 名复用
         "validation"）；
      5. validation：passed 且 change_id 新鲜；
      6. review：final_review 为 True 时，verdict 必须 ship 且新鲜；
         pending 且 change_id 新鲜 → pass 放行不完成（终审进行中）。
    fix-first / rethink 永不满足完成；验证 / 评审的新鲜度统一锚定任
    务级 change_id；无任何实施 run 的任务同样永不满足（第 4 步拦截）。

触发域：
    账本根 discover_tasks 的 active 桶中 status == "active" 的 v3
    任务。waiting_user 是有意的停止点，收尾不发生在本回合，一律放
    行；终态任务无可评估；无活跃 conductor 任务静默放行（普通会话
    零干预）。corrupt / orphaned 任务目录不参与拦截，仅 stderr 一行
    提示。

进程 I/O 外壳（沿袭，逐字不变）：
    读 Stop 事件 JSON（read_stop_event，容错）、stdout 单行决策 JSON
    （emit_block_json，block 之外零输出）、stderr 提示（warn_stderr，
    UTF-8 字节写）、账本根定位（ledger_root）、钩子自身崩溃的
    fail-open 兜底（__main__ 包装：任何异常——含 main 在函数内的
    runtime 导入失败——stderr 报
    "ENFORCEMENT DEGRADED: stop_gate failed: ..." 后 exit 0，绝不
    阻断会话；模块顶层不导入 runtime——runtime 只在函数内导入，
    导入失败由 __main__ 的 fail-open 外壳兜住（stderr 一行
    "ENFORCEMENT DEGRADED"，退出码 0））。求值期结构性错误（非 git 仓库 / git 故障的
    ChangeIdError、非法 scope 模式的 OwnershipError 等）按任务隔离
    降级：stderr 一行 "ENFORCEMENT DEGRADED: ..." 报告后放行该任务
    （基础设施故障不是完成证据，沿用 fail-open 契约；前缀与
    session_start 一致，兑现 troubleshooting 的既有降级报文契约）。
    _run_guard 对求值结果 pass 的任务输出 stderr 提示后放行（实施中
    沿用既有提示、终审进行中报审查者名，detail.out_of_scope 非空时
    多一行越界警告），不输出 block JSON。

守卫总预算（有界截止期，沿袭不变）：
    git 观察整体受共享单调截止期约束：main() 启动即取 time.monotonic
    截止期 = 启动时刻 + 总预算 − 安全余量。总预算默认 =
    HOOK_STOP_TIMEOUT_MS（hooks.json Stop timeoutMs=5000 的进程内
    镜像，不读文件），GUARD_BUDGET_ENV_VAR 只能收紧——上限钳制在
    钩子预算内、非法值回退默认；安全余量（GUARD_SAFETY_MARGIN_
    SECONDS）承担进程启动 / stdin 读取 / stderr 报错 / 宿主杀停延迟，
    总额（含余量）≤ 5000。截止期经 change_id.set_git_deadline /
    ownership.set_git_deadline 注册进 runtime：单次 git 子进程超时 =
    min(GLM_CONDUCTOR_GIT_TIMEOUT 配置值, 剩余总预算)，env 调大绝不
    击穿宿主 5 秒硬杀；同回合内 ownership.begin_status_sharing 让
    同仓库根复用同一次 status 输出（3s+3s+3s 串行叠加禁止）。git
    挂起时单次超时先于宿主硬杀触发 → 结构性错误 → 按任务降级路径
    stderr 可见 ENFORCEMENT DEGRADED 报文后 exit 0（fail-open 保守、
    无界重试禁止）。evaluate_completion 被直接导入调用（主会话
    自检 / 生命周期 API 侧）时不注册截止期，git 超时行为与 CLI 侧
    一致（仅 env 配置值生效）。

v3 拆除面（本钩子不再存在这些概念）：
    v2.3 遗留任务迁移指引（state.is_legacy_state 及其迁移指引文案，
    随 v3 状态层退役）、waiting_quota 停泊态、
    route.assurance 保障路由块——相关分支与消息一并删除；journal
    终态事件统一为 runtime.task.complete 的 task_finished。

evaluate_completion(repo_root, task_id) 契约：
    repo_root 为任务账本根（.glm-conductor/tasks/<task-id>/ 所在根）；
    生效仓库根经 state.resolve_repository_root 解析（repository.root
    绑定优先，账本根回退）。返回判定记录 dict：
      {"decision": "allow" | "pass" | "block",
       "check":    runtime.completion.COMPLETION_CHECKS 之一或 None
                   （block 以外为 None），
       "detail":   结构化字段 dict 或 None，
       "reason":   英文理由或 None（block 以外为 None）}
    判定本体（含 pass 判定的 detail 形状：in_flight / review_pending /
    out_of_scope）见 runtime/completion.py；四查全过时
    runtime.completion.evaluate 就地执行 runtime.task.complete（判过即
    收尾）。任务缺失 → ValueError；实施中放行返回 pass；终审进行中
    （pending 且 change_id 新鲜）返回 pass；无 run 拦截返回 block 且
    check 为 "validation"、detail 为 {"no_run": true}；change_id 求值
    / ownership 匹配的结构性错误原样上抛（ChangeIdError /
    OwnershipError），由调用方裁决降级方式。
    钩子壳消费本函数：block → stdout 决策 JSON；pass → stderr 一行提
    示（实施中 / 终审进行中，越界路径额外一行警告）；异常 → stderr
    降级放行该任务。

依赖：
    仅 Python 3 标准库 + runtime.completion（判定本体单源）+
    runtime.change_id / runtime.ownership（main 的预算与 status 共享
    截止期注册面）。runtime 不在模块顶层导入：evaluate_completion /
    _run_guard / main 各自在函数内 import，导入失败被 __main__ 的
    fail-open 外壳兜住（stderr 一行 ENFORCEMENT DEGRADED 后
    exit 0）；3.7 兼容语法（注解引号形式）。
"""

import json
import os
import sys
import time
from pathlib import Path

# 接线插件根以复用 runtime（钩子脚本与 runtime/ 同插件）；runtime
# 一律函数内导入——模块顶层 import 失效时 __main__ 的 fail-open 外
# 壳还兜得住，顶层失效则进程直接以 traceback 退出
PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT))

# —— 守卫总预算（hooks.json Stop timeoutMs=5000 的进程内镜像；不改 hooks.json） ——
HOOK_STOP_TIMEOUT_MS = 5000.0
# 总预算覆盖环境变量：只能收紧（上限钳制在钩子预算内），非法值回退默认
GUARD_BUDGET_ENV_VAR = "GLM_CONDUCTOR_GUARD_BUDGET_MS"
# 进程启动 / stdin 读取 / stderr 报错 / 宿主杀停延迟的安全余量（秒）
GUARD_SAFETY_MARGIN_SECONDS = 0.6

# —— 外壳报文模板（集中定义：值冻结逐字不变） ——
# stderr 提示与降级报文正文的唯一出处（block 理由模板在
# runtime.completion——判定面单源）；ENFORCEMENT DEGRADED 前缀保持英文。

# 实施中放行的 stderr 提示（含任务 id、last_run_id）
IN_FLIGHT_NOTE_TEMPLATE = (
    "GLM CONDUCTOR: task %s allows the turn to end — implementation "
    "workflow still running (last_run_id: %s); run validate once it "
    "reports")

# 实施中放行时的越界路径 stderr 警告（只提示，不拦截——越界最终仍
# 会在验收之后的所有权检查被拦下）
IN_FLIGHT_OUT_OF_SCOPE_WARNING_TEMPLATE = (
    "GLM CONDUCTOR: task %s allows the turn to end with"
    " out-of-scope paths (%s); ownership is enforced again at"
    " acceptance, after the implementation workflow reports")

# 终审进行中放行的 stderr 提示（含任务 id 与审查者名；连字符 "-" 为
# 规格逐字冻结形态）
FINAL_REVIEW_IN_FLIGHT_NOTE_TEMPLATE = (
    "GLM CONDUCTOR: task %s allows the turn to end"
    " - final review in flight (%s)")

# _run_guard 的 stderr 提示（orphaned / corrupt）
ORPHANED_TASK_WARNING_TEMPLATE = (
    "GLM CONDUCTOR: task directory %s has no state.json "
    "(orphaned); completion gate skips it")
CORRUPT_TASK_WARNING_TEMPLATE = (
    "GLM CONDUCTOR: state.json of task %s is unreadable (%s); "
    "completion gate skips it")

# 降级报文（求值期按任务隔离降级 / 钩子自身崩溃 fail-open）
DEGRADED_TASK_SKIP_MESSAGE_TEMPLATE = (
    "ENFORCEMENT DEGRADED: the completion gate cannot evaluate "
    "task %s (%s); allowing the task for this round")
DEGRADED_CRASH_MESSAGE_TEMPLATE = (
    "ENFORCEMENT DEGRADED: stop_gate failed: %r")


def _git_observation_budget_seconds() -> float:
    """git 观察窗口（秒）= 守卫总预算 − 安全余量（下限 0）。

    总预算默认 = HOOK_STOP_TIMEOUT_MS；GUARD_BUDGET_ENV_VAR 可收紧
    （正数才生效、上限钳制在钩子预算内，非法值回退默认）。窗口自
    main() 启动时刻起算（time.monotonic 共享截止期），保证总额（含
    进程启动 / 读取 / 报错余量）不击穿 hooks.json Stop timeoutMs=5000。
    """
    budget_ms = HOOK_STOP_TIMEOUT_MS
    raw = os.environ.get(GUARD_BUDGET_ENV_VAR)
    if raw is not None and raw.strip() != "":
        try:
            value = float(raw)
        except ValueError:
            value = None
        if value is not None and value > 0:
            budget_ms = min(value, HOOK_STOP_TIMEOUT_MS)
    seconds = budget_ms / 1000.0 - GUARD_SAFETY_MARGIN_SECONDS
    return seconds if seconds > 0 else 0.0


# —— 进程 I/O 外壳（沿袭，逐字不变） ——

def ledger_root():
    """返回任务账本根：优先 ZCODE_PROJECT_DIR（ZCode 钩子进程注入），
    缺失时回退当前工作目录。

    语义沿袭：.glm-conductor/tasks 发现与 state / journal I/O
    恒在此根；git 求值根按任务 repository.root 绑定解析
    （state.resolve_repository_root，绑定优先、本根回退）。
    """
    return os.environ.get("ZCODE_PROJECT_DIR") or os.getcwd()


def read_stop_event():
    """读取并解析 stdin 的 Stop 事件输入，返回 dict（任何输入问题按 {} 处理）。

    输入为 Claude 兼容 JSON（含 session_id / stop_hook_active 等字段），
    可能为空串或非 JSON——不因输入问题降级，一律容错为空对象。
    本函数只读不写：stdout 是运行时严格校验的通道，不得污染。
    """
    try:
        raw = sys.stdin.read()
    except Exception:
        return {}
    if not raw or not raw.strip():
        return {}
    try:
        payload = json.loads(raw)
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def warn_stderr(message):
    """向 stderr 写一行提示。

    走 sys.stderr.buffer 显式 UTF-8 字节写：Windows 管道默认 locale 编码
    对非 ASCII 报文可能编码失败（UnicodeEncodeError），那会把一次提示整个
    吞掉。写入本身也容错——提示失败绝不能反过来让钩子崩溃（fail-open）。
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


def emit_block_json(reason):
    """stdout 精确输出一行 block JSON（UTF-8；除此之外无任何输出）。

    reason 内的换行由 json.dumps 转义为 \\n，物理上仍是单行。走
    sys.stdout.buffer 显式 UTF-8 编码：避免 Windows 管道默认 locale
    编码对非 ASCII 报文编码失败（那会把一次有意 block 变成异常降级）。
    """
    line = json.dumps({"decision": "block", "reason": reason},
                      ensure_ascii=False)
    data = (line + "\n").encode("utf-8")
    stream = getattr(sys.stdout, "buffer", None)
    if stream is not None:
        stream.write(data)
        stream.flush()
    else:  # 防御：无 buffer（如被重载的文本流）时退回文本写
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


# —— 完成判定入口（判定本体在 runtime.completion；本外壳只转发） ——

def evaluate_completion(repo_root, task_id) -> dict:
    """对单个 v3 任务求完成判定；判定本体见 runtime.completion.evaluate。

    可导入入口（生命周期 API 侧——CLI 的 finish complete、主会话自
    检——与 Stop 外壳共用同一函数）：函数内 import runtime.completion
    后原样转发其返回记录；任务缺失 / state.json 损坏 → ValueError；
    ChangeIdError / OwnershipError 原样上抛。直接导入调用时不注册截
    止期：git 超时行为与 CLI 侧一致（仅 env 配置值生效）。
    """
    from runtime import completion
    return completion.evaluate(repo_root, task_id)


# —— Stop 钩子主流程（外壳薄包装） ——

def main():
    """v3 完成守卫主流程（进程入口；四查本体见 _run_guard）。

    返回值恒为 0（block 是 stdout JSON 决策，不用退出码 2）；除 block
    的单行 JSON 外不向 stdout 写任何内容，一切提示只走 stderr。
    守卫启动（main 进入）即建共享单调截止期（模块 docstring「守卫总
    预算」）并注册进 runtime——change_id / ownership 的单次 git 子
    进程超时被钳制在剩余总预算内（env 调大不击穿钩子预算），同回合
    开启 status 观测共享；finally 恒注销，进程内不残留全局状态。
    """
    deadline = time.monotonic() + _git_observation_budget_seconds()
    # runtime 模块在函数内 import（模块顶层不导入 runtime）：其上的
    # sys.path 接线已就绪，import 失败会被 __main__ 的 fail-open 外
    # 壳捕获（stderr 一行 ENFORCEMENT DEGRADED 后 exit 0）
    from runtime import change_id, ownership
    change_id.set_git_deadline(deadline)
    ownership.set_git_deadline(deadline)
    ownership.begin_status_sharing()
    try:
        return _run_guard()
    finally:
        change_id.clear_git_deadline()
        ownership.clear_git_deadline()
        ownership.end_status_sharing()


def _run_guard():
    """四查守卫本体（main 已注册截止期与 status 共享）。

    stop_hook_active=true（续行循环中的 Stop）照常校验（载荷不参与
    分支决策，保留解析以备扩展）。触发域见模块 docstring：仅对
    status == "active" 的 v3 任务求完成判定；第一个 block 即输出并
    返回（恰好一条理由），pass 任务按 detail 输出 stderr 提示后放行
    （不出 block JSON），allow（全绿）任务已随 evaluate_completion
    就地完成。
    """
    from runtime import state
    # 判定面单源（runtime.completion）：pass 提示要用的名字在函数内
    # 按名导入（模块顶层无 runtime import）
    from runtime.completion import _display_id

    # 1) 读 stdin（容错）
    read_stop_event()

    # 2) 账本根与任务发现（discover_tasks 四分类）
    ledger = ledger_root()
    discovery = state.discover_tasks(ledger)

    # 3) 非拦截桶仅 stderr 一行提示（corrupt / orphaned 不参与判定；
    #    先于无任务早退——损坏 / 孤儿目录也要可见）
    for name, _reason in discovery["orphaned"]:
        warn_stderr(ORPHANED_TASK_WARNING_TEMPLATE % name)
    for name, reason in discovery["corrupt"]:
        warn_stderr(CORRUPT_TASK_WARNING_TEMPLATE % (name, reason))

    active = [name for name, _status in discovery["active"]]
    if not active:
        return 0  # 无活跃 conductor 任务 → 静默放行（普通会话零干预）

    # 4) 逐任务筛选求值域（目录名排序，确定性）：waiting_user 是有
    #    意的停止点，放行（收尾不发生在本回合）；仅 status ==
    #    "active" 的任务进入四查
    gated = []
    for name in sorted(active):
        try:
            st = state.load_state(ledger, name)
        except (ValueError, OSError) as exc:
            warn_stderr(CORRUPT_TASK_WARNING_TEMPLATE % (name, exc))
            continue
        if st is None:
            continue
        if st.get("status") != "active":
            continue  # waiting_user：有意停止点，放行
        gated.append(name)

    # 5) 逐任务求值：首个 block 即 stdout 决策 JSON（恰好一条英文理
    #    由）；pass → 按 detail 输出 stderr 提示后放行（实施中沿用既
    #    有提示、终审进行中报审查者名，detail.out_of_scope 非空时多一
    #    行越界警告），不输出 block JSON；求值结构性错误（非 git 仓库
    #    等）按任务隔离降级放行（stderr 一行 ENFORCEMENT DEGRADED 报
    #    告，沿用 fail-open 契约；git 挂起时该报文由 min(env, 剩余总
    #    预算) 的单次超时先于宿主硬杀触发，降级可见）
    for name in gated:
        try:
            result = evaluate_completion(ledger, name)
        except Exception as exc:
            warn_stderr(DEGRADED_TASK_SKIP_MESSAGE_TEMPLATE % (name, exc))
            continue
        if result["decision"] == "block":
            emit_block_json(result["reason"])
            return 0
        detail = result.get("detail")
        if isinstance(detail, dict):
            if detail.get("in_flight"):
                warn_stderr(
                    IN_FLIGHT_NOTE_TEMPLATE
                    % (name, _display_id(detail.get("last_run_id"))))
            if detail.get("review_pending"):
                warn_stderr(
                    FINAL_REVIEW_IN_FLIGHT_NOTE_TEMPLATE
                    % (name, _display_id(detail.get("reviewer"))))
            out_of_scope = detail.get("out_of_scope")
            if out_of_scope:
                warn_stderr(
                    IN_FLIGHT_OUT_OF_SCOPE_WARNING_TEMPLATE
                    % (name, ", ".join(out_of_scope)))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # fail-open：钩子自身崩溃绝不阻断会话
        warn_stderr(DEGRADED_CRASH_MESSAGE_TEMPLATE % (exc,))
        sys.exit(0)
