#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor runtime 用户可见消息常量。

职责：
    CLI 面用户可见字符串的单一常量源：runtime/cli.py 的 USAGE 与全部
    用户可见消息（缺命令 / 未知命令 / 用法错误 / 各命令参数
    取值拒绝），runtime/task.py 的生命周期拒绝文案、runtime/state.py
    的盘面拒绝消息、runtime/writer_guard.py
    的持有人 / 冲突结构校验消息。

纪律：
    消息一律英文（00-conventions 规则 5）；格式化仍在消费点执行，
    消费模块仅经 import 接线。

依赖：
    零 import（叶子模块，仅常量）；3.7 兼容语法；仅 Python 3 标准库。
"""

# ============================================================
# —— runtime/cli.py：USAGE 与用户可见消息 ——
# ============================================================

# USAGE 帮助块（v3.2：13 个动词命令的调用形态；未知命令 / 无参数时
# 打到 stderr，stdout 恒为单行 JSON 错误对象。--spec / --worktree 已
# 随规格驱动与可选 worktree 落地，config trust 语义归配置块）
CLI_USAGE = (
    "Usage: python3 plugins/glm-conductor/runtime/cli.py "
    "<command> [args] [--repo <path>]\n"
    "  start <task_id> <goal> --blocks <blocks.json>"
    " [--assure standard|strict] [--no-review] [--model <id>]"
    " [--models <path>] [--max-resumes N] [--no-resume]"
    " [--spec <path>] [--worktree]"
    " [--repo <path>]\n"
    "  compile <blocks.json> --task <task_id> [--out <path>]"
    " [--kind implement|fix] [--repo <path>]\n"
    "  reserve <task_id> --batch <k>"
    " [--release | --unknown | --rejected] [--repo <path>]\n"
    "  launch <task_id> <run_id> --batch <k> [--repo <path>]\n"
    "  result <task_id> --batch <k> --run <run_id> --state <s>"
    " [--stop-reason <r>] --source <src> [--blocks <results.json>]"
    " [--repo <path>]\n"
    "  validate <task_id> <passed|failed> [--summary <s>]"
    " [--commands \"<exit_code> <command>\"]..."
    " [--evidence run|static_only|not_run] [--repo <path>]\n"
    "  review <task_id> <reviewer> <pending|ship|fix-first|rethink>"
    " [--findings <s>] [--dispatch <agent id>] [--extra-round]"
    " [--interrupted] [--repo <path>]\n"
    "  finish <task_id> <complete|fail|cancel> [--repo <path>]"
    " (complete succeeds only when every completion check passes)\n"
    "  status [<task_id>] [--json] [--repo <path>]\n"
    "  wake <task_id> [--resume [--carrier <id>] | --wait |"
    " --armed <carrier_id> --wake-at <iso>] [--repo <path>]\n"
    "  wake --pre-task [--carrier <id> | --armed <carrier_id>"
    " --wake-at <iso>] [--repo <path>]\n"
    "  config <get|set|list|trust> [args] [--user] [--repo <path>]\n"
    "  doctor [--repo <path>]\n"
    "  handoff [<task_id>] [--out <path>] [--json] [--repo <path>]")

# —— 用法 / 命令级错误（_dispatch；stdout 恒为单行 JSON 错误对象）——

CLI_USAGE_MISSING_COMMAND = "Missing command."
CLI_USAGE_UNKNOWN_COMMAND = "Unknown command %r."
CLI_USAGE_FLAG_MISSING_VALUE = "%s: flag %r is missing a value."
CLI_USAGE_FLAG_ONCE = "%s: flag %r may be given at most once."
CLI_USAGE_UNKNOWN_FLAG = "%s: unknown flag %r."
CLI_USAGE_BATCH_INVALID = "%s: --batch must be a positive integer, got %r."

CLI_USAGE_START = (
    "start requires <task_id> <goal> --blocks <blocks.json>"
    " and accepts only --assure <standard|strict>, --no-review,"
    " --model <id>, --models <path>, --max-resumes <N>,"
    " --no-resume, --spec <path>, --worktree, and"
    " --repo <path> as optional arguments"
    " (each flag at most once).")
CLI_USAGE_START_BLOCKS_REQUIRED = "start: --blocks <blocks.json> is required."
CLI_USAGE_START_BLOCKS_EMPTY = (
    "start: the blocks file contains no nodes.")
CLI_USAGE_START_MAX_RESUMES_INVALID = (
    "start: --max-resumes must be an integer >= 0, got %r.")
CLI_START_MODELS_READ_ERROR = (
    "start: cannot read the model manifest %r: %s")
CLI_START_MODELS_PARSE_ERROR = (
    "start: the model manifest %r is not valid JSON: %s")
CLI_START_MODELS_SHAPE_INVALID = (
    "start: the model manifest must be a JSON array or an object"
    " containing a \"models\" array; top level of %r is %s")
CLI_START_MODELS_ENTRY_INVALID = (
    "start: model manifest entries must be non-empty model id"
    " strings or objects with a non-empty \"id\" key; got %r")
CLI_START_WORKER_MODEL_NOT_IN_MANIFEST = (
    "start: the configured worker model %r is not in the model"
    " manifest (base id %r is not among the selectable base ids:"
    " %s); pick one of the listed ids with --model")

# —— start 的 --spec（规格驱动）与 --worktree（可选独立工作区）——

CLI_START_SPEC_UNREADABLE = "start: cannot read the spec file %r: %s"
CLI_START_SPEC_REQUIRED = (
    "start: the task's frozen policy requires a spec"
    " (spec_required is true); retry with --spec <path>")
CLI_START_SPEC_BLOB_FAILED = (
    "start: git hash-object failed for the spec file %r (repo=%s);"
    " stderr: %s")
CLI_START_WORKTREE_LEAK = (
    "start: task creation failed after the worktree was created;"
    " the worktree remains on disk: %s (branch %s) — inspect it with"
    " `git worktree list` in the main checkout and clean it up"
    " manually if the task will not use it (this command never"
    " removes worktrees); underlying error: %s")

CLI_USAGE_COMPILE = (
    "compile requires <blocks.json> --task <task_id>"
    " and accepts only --out <path>, --kind <implement|fix>, and"
    " --repo <path> as optional arguments.")
CLI_USAGE_COMPILE_TASK_REQUIRED = "compile: --task <task_id> is required."
CLI_COMPILE_REJECTED = "compile: %s"
CLI_COMPILE_BLOCKS_EMPTY = "compile: the blocks file contains no nodes."
CLI_COMPILE_REAL_EXECUTION_OFF = (
    "compile: real execution is not authorized by the task's frozen"
    " policy (allow_real_execution is false); refusing to compile gated"
    " block(s): %s")
CLI_COMPILE_DEPENDENCY_UNSATISFIED = (
    "compile: block %r in this batch depends on %r, whose latest"
    " recorded result is %s; a cross-batch dependency is only pruned"
    " when that result is complete with gate passed or"
    " not_applicable. Either include %r in this batch as well, or"
    " let it deliver successfully first, then compile again.")

# start / compile 共用的规格引用闸（节点 objective 里的
# .glm-conductor/specs/... 引用必须指向真实存在的文件；消息恰两参，
# 点名节点 id 与路径）
CLI_SPEC_REFERENCE_MISSING = (
    "block %r references the spec file %s, which does not exist;"
    " write the spec file first, or fix the path in the objective so"
    " it matches the actual file")

CLI_USAGE_RESERVE = (
    "reserve requires <task_id> --batch <k>"
    " and accepts at most one of --release, --unknown and --rejected"
    " besides --repo <path>"
    " (no flag: acquire the reservation; --release: the submission"
    " is confirmed absent; --rejected: the host or the user"
    " explicitly refused the submission, confirm no run exists;"
    " --unknown: the submission outcome is unknown, keep the"
    " reservation).")
CLI_USAGE_LAUNCH = (
    "launch requires <task_id> <run_id> --batch <k>"
    " and accepts only --repo <path> as an optional argument"
    " (the batch must hold the reservation first).")
CLI_USAGE_RESULT = (
    "result requires <task_id> --batch <k> --run <run_id>"
    " --state <s> --source <src>"
    " and accepts only --stop-reason <r>, --blocks <results.json>,"
    " and --repo <path> as optional arguments.")
CLI_USAGE_VALIDATE = (
    "validate requires <task_id> <passed|failed>"
    " and accepts only --summary <s> (at most once),"
    " --commands \"<exit_code> <command>\" (repeatable),"
    " --evidence <run|static_only|not_run>, and --repo <path> as"
    " optional arguments.")
CLI_USAGE_REVIEW = (
    "review requires <task_id> <reviewer> <pending|ship|fix-first|"
    "rethink>"
    " and accepts only --findings <s>, --dispatch <agent id>,"
    " --extra-round, --interrupted, and --repo <path> as optional"
    " arguments."
    " verdict \"pending\" takes no --findings; --dispatch is only"
    " valid with \"pending\"; --extra-round is only valid with"
    " \"fix-first\" or \"rethink\"; --interrupted is only valid"
    " with \"pending\".")
CLI_REVIEW_PENDING_FINDINGS = (
    "review: verdict \"pending\" takes no --findings; record them"
    " later with the final verdict (ship / fix-first / rethink).")
CLI_REVIEW_DISPATCH_ONLY_PENDING = (
    "review: --dispatch <agent id> is only valid with verdict"
    " \"pending\" (got %r).")
CLI_REVIEW_EXTRA_ROUND_NOT_ALLOWED = (
    "review: --extra-round is only valid with verdict \"fix-first\""
    " or \"rethink\" (got %r).")
CLI_REVIEW_INTERRUPTED_ONLY_PENDING = (
    "review: --interrupted is only valid with verdict \"pending\""
    " (got %r).")
CLI_USAGE_FINISH = (
    "finish requires <task_id> <complete|fail|cancel>"
    " and accepts only --repo <path> as an optional argument."
    " complete succeeds only when every completion check passes.")
CLI_FINISH_OUTCOME_INVALID = (
    "finish: outcome %r is not in the allowed values"
    " (complete, fail, cancel).")
CLI_FINISH_NOT_READY = "task is not ready to complete: %s"

CLI_USAGE_STATUS = (
    "status accepts at most one <task_id>"
    " and only --json and --repo <path> as optional arguments.")
CLI_USAGE_WAKE = (
    "wake requires <task_id>"
    " and accepts only --resume (with optional --carrier <id>),"
    " --wait, --armed <carrier_id>, --wake-at <iso>, and"
    " --repo <path>; or `wake --pre-task` with no <task_id>: alone it"
    " plans the timer that covers the analysis before a task exists, with"
    " --armed <carrier_id> --wake-at <iso> it registers that timer, with"
    " --carrier <id> it answers the pre-task wake line.")
CLI_WAKE_FLAGS_EXCLUSIVE = (
    "wake: --resume, --wait, and --armed <carrier_id> are"
    " mutually exclusive; give at most one.")
CLI_WAKE_CARRIER_REQUIRES_RESUME = (
    "wake: --carrier <id> is only valid together with --resume.")
CLI_WAKE_ARMED_REQUIRES_WAKE_AT = (
    "wake: --armed <carrier_id> requires --wake-at <iso>.")
CLI_WAKE_AT_REQUIRES_ARMED = (
    "wake: --wake-at <iso> is only valid together with"
    " --armed <carrier_id>.")
CLI_WAKE_RESUME_TERMINAL = (
    "wake --resume: task %s is already in terminal state %r;"
    " a terminal task cannot resume.")
CLI_WAKE_RESUME_BUDGET_DAMAGED = (
    "wake: the resume block of task %s is damaged (%s must be a "
    "non-negative integer, bool excluded); nothing was written - repair "
    ".glm-conductor/tasks/%s/state.json by hand, or start a new task")
# wake --armed 的载体核实（cli._verify_carrier）：探针报载体进程不在
# 进程表 → 拒绝登记并指回 wake 计划的 command（先起后台命令再登记）
TASK_ARM_CARRIER_NOT_RUNNING = (
    "wake --armed: no process carrying carrier %r was found in the process "
    "table (%s) - start the timer's background command first (the "
    "`command` of the wake plan that minted this carrier), then register "
    "it again. If `conductor doctor` reports that this host's process table "
    "does not show command lines, set verify_carrier to false")
# 任务前计时器（wake --pre-task 三形态）的用法与提示文案
CLI_WAKE_PRE_TASK_WITH_TASK_ID = (
    "wake --pre-task takes no <task_id>; the pre-task timer exists before "
    "any task does.")
CLI_WAKE_PRE_TASK_FLAGS_EXCLUSIVE = (
    "wake --pre-task accepts --carrier <id>, or --armed <carrier_id> with "
    "--wake-at <iso>, or neither - and never --resume or --wait.")
CLI_WAKE_PRE_TASK_HINT_NONE = (
    "No unfinished task: reply one line. A /glm-conductor request that was "
    "being analyzed starts again at the top of [1], with a fresh pre-task "
    "timer armed first.")
CLI_WAKE_PRE_TASK_HINT_TASKS = (
    "Act by each task's next_action; arm a timer a task lacks before any "
    "work continues.")

CLI_USAGE_CONFIG = (
    "config requires get|set|list|trust as its first argument"
    " (get takes <key>, set takes <key> <value>, list takes"
    " none, trust takes on|off|list and only --repo <path>);"
    " --user targets the user-level config file,"
    " otherwise the project file"
    " <repo>/.glm-conductor/config.json.")
CLI_USAGE_CONFIG_TRUST = (
    "config trust requires on|off|list as its second argument"
    " and accepts only --repo <path> as an optional argument"
    " (--user is not valid with trust; trust always operates on"
    " the user-level config file).")
CLI_USAGE_CONFIG_GET = "config get requires exactly one <key>."
CLI_USAGE_CONFIG_SET = (
    "config set requires exactly two arguments: <key> <value>.")
CLI_CONFIG_KEY_NOT_EDITABLE = (
    "config: key %r is not editable; editable keys: %s")
CLI_CONFIG_FILE_CORRUPT = (
    "config: the target config file %s is not valid JSON;"
    " refusing to overwrite it: %s")

CLI_USAGE_DOCTOR = (
    "doctor accepts no positional arguments and only --repo <path>"
    " as an optional argument.")

CLI_USAGE_HANDOFF = (
    "handoff accepts at most one <task_id>"
    " and only --out <path>, --json, and --repo <path> as optional"
    " arguments.")

CLI_TASK_MISSING = (
    "Task %s does not exist (no state.json under %s).")

# CLI 入口的 task_id 闸（M8 的 CLI 半边）：会构造出穿越账本路径的
# 值在触碰账本之前按用法错误拒绝（恰两参：命令名 + 原值截断到 80 字符）
CLI_TASK_ID_INVALID = ("%s: <task_id> must be letters, digits and hyphens,"
                       " starting with a letter or a digit; got %.80r.")

# —— pre-3.2 旧账本的只读呈现（status 的 needs_migration 形态）——

CLI_STATUS_MIGRATION_NOTE = (
    "task %s has a pre-3.2 ledger (schema key missing or not %d);"
    " it is shown read-only and every write command refuses it —"
    " export or verify it manually before continuing")

# —— 块文件读取（start 第 3 步与 compile 第 1 步共用）——

CLI_BLOCKS_FILE_READ_ERROR = "cannot read the blocks file %r: %s"
CLI_BLOCKS_FILE_PARSE_ERROR = (
    "cannot parse the blocks file %r as JSON: %s")
CLI_BLOCKS_FILE_SHAPE_INVALID = (
    "the blocks file must be a node array or a JSON object"
    " containing a nodes array; top level of %r is %s")
CLI_BLOCKS_FILE_INVALID = "invalid blocks file: %s"

# —— result 的 --blocks 文件读取（JSON 对象 {<块 id>: {status, gate}}）——

CLI_RESULT_BLOCKS_READ_ERROR = (
    "result: cannot read the blocks file %r: %s")
CLI_RESULT_BLOCKS_PARSE_ERROR = (
    "result: the blocks file %r is not valid JSON: %s")
CLI_RESULT_BLOCKS_SHAPE_INVALID = (
    "result: the blocks file %r must be a JSON object mapping block"
    " ids to {\"status\", \"gate\"} objects; top level is %s")

# —— validate 的 --commands 解析拒绝 ——

CLI_VALIDATE_EMPTY_COMMAND = (
    "validate: an empty --commands value is not allowed; each value"
    " must be \"<exit_code> <command>\" or the command itself.")

# —— config set 的取值校验拒绝 ——

CLI_CONFIG_SET_INVALID = "config set: %s"

# config set 对 USER_ONLY_KEYS 键的落点拒绝（项目级文件不能写信任清单）
CLI_CONFIG_USER_ONLY_KEY = (
    "config: key %s may only be set in the user-level config file"
    " (retry with --user); %s cannot grant it — manage the workspace"
    " trust list with `config trust on|off`.")

CLI_UNEXPECTED_ERROR = "%s: %s"

# ============================================================
# —— runtime/roles.py：角色冲突与观察说明（输出字符串，非错误）——
# ============================================================

# 请求与生效不一致（比较 provider/model 基础 id 后仍不同）
ROLE_MISMATCH_CONFLICT = (
    "role %s: requested model %s but the effective model is %s"
    " (source %s); the dispatch uses the effective definition, so"
    " the project-level override is not what actually applies")
# 请求了模型但生效无法观察（effective == "unknown"）
ROLE_UNOBSERVABLE_NOTE = (
    "role %s: requested model %s cannot be observed (effective is"
    " unknown, source %s); the agent follows the session model"
    " until a definition pins one")
# 生效定义钉了模型却没有理由档（宿主实测：派发直接失败）
ROLE_NO_REASONING_LEVEL_NOTE = (
    "role %s: the effective definition pins model %s without a"
    " reasoning level; the host refuses to dispatch such an agent"
    " (\"No reasoning level selected\") — add thoughtLevel to the"
    " agent file, a $<level> suffix to the model id, or"
    " options.reasoningLevel to the host override")
# 工作区级文件与宿主覆盖并存（优先级未证实）
ROLE_WORKSPACE_HOST_OVERLAP_NOTE = (
    "role %s: both the host override and the workspace-level agent"
    " file define this agent; the effective model shown follows the"
    " workspace file and the priority between them is unproven")
# 工作区级文件只对它创建之后启动的会话生效（运行中会话沿用旧定义）
ROLE_WORKSPACE_SESSION_NOTE = (
    "role %s: the workspace-level agent file only applies to"
    " sessions started after it was created; running sessions keep"
    " the previous definition until restarted")

# ============================================================
# —— runtime/task.py：生命周期拒绝与决策 reason ——
# ============================================================

# —— 公共助手 ——

TASK_MISSING = (
    "Task %s does not exist (no state.json); cannot perform the "
    "lifecycle operation")
TASK_TERMINAL_FROZEN = (
    "%s: task %s is already in terminal state %r; the ledger is "
    "frozen (terminal states accept no transitions in v3)")
TASK_TRANSITION_NO_TARGETS = (
    "none (terminal states accept no transitions)")
TASK_TRANSITION_DISALLOWED = (
    "%s: status transition %r → %r is not allowed (allowed "
    "targets of %s: %s; "
    "see state.TASK_TRANSITIONS for the full transition table)")

# —— 创建 / 读取 ——

# —— v3.2 启动（start_task） ——

TASK_START_ALREADY_EXISTS = (
    "start_task: task %s already exists (state.json already on "
    "disk); refusing to recreate (an existing ledger is never "
    "overwritten)")
TASK_START_STATE_INVALID = (
    "start_task: task state is invalid; refusing to persist: %s")
TASK_START_OPTIONS_TYPE = "start_task: options must be a dict, got %s"
TASK_START_OPTIONS_KEYS_INVALID = (
    "start_task: options must contain exactly the keys (policy, "
    "roles, resume), got keys (%s)")
TASK_START_OPTIONS_FIELD_TYPE = (
    "start_task: options.%s must be a dict, got %s")
TASK_START_OPTIONS_RESUME_TYPE = (
    "start_task: options.resume must be a dict or None, got %s")

# —— v3.2 启动的 worktree 与规格（start_task 的新增关键字参数）——

TASK_START_WORKTREE_INVALID = (
    "start_task: worktree must be None or a dict with exactly the"
    " keys (path, branch), got %s")
TASK_START_WORKTREE_PATH_INVALID = (
    "start_task: worktree.path must be a non-empty string, got %r")
TASK_START_WORKTREE_BRANCH_INVALID = (
    "start_task: worktree.branch must be a non-empty string"
    " or None, got %r")
TASK_START_SPEC_INVALID = (
    "start_task: spec_path and spec_blob must be non-empty strings"
    " or None (spec_path=%r, spec_blob=%r)")

# —— 批次生命周期（record_batch / reserve / release_reservation /
#    mark_submit） ——

TASK_BATCH_KIND_INVALID = (
    "record_batch: kind %r is not in the allowed values (%s)")
TASK_BATCH_SCRIPT_INVALID = (
    "record_batch: script %r must be an absolute path in "
    "forward-slash form")
TASK_BATCH_SCRIPT_REUSED = (
    "record_batch: script %s is already the script of batch %d; "
    "a compiled batch script is never overwritten")
TASK_BATCH_BLOCKS_TYPE = (
    "record_batch: blocks must be an array of node dicts, got %s")
TASK_BATCH_BLOCK_INVALID = (
    "record_batch: blocks[%d] must be a dict with a non-empty "
    "string \"id\" key, got %r")
TASK_BATCH_STATE_INVALID = (
    "record_batch: the merged task state is invalid; refusing to "
    "persist: %s")
TASK_BATCH_ARG_INVALID = (
    "the batch argument must be a positive integer (booleans are "
    "not integers), got %r")
TASK_BATCH_DEPS_TYPE = (
    "record_batch: depends_on_batches must be an array of batch "
    "numbers, got %s")
TASK_BATCH_DEP_INVALID = (
    "record_batch: depends_on_batches[%d] must be a positive "
    "integer less than this batch number (%d)")
TASK_BATCH_MISSING = "task %s has no batch %d"

# —— 预约（reserve / release_reservation / mark_submit） ——

TASK_RESERVE_ALREADY_BOUND = (
    "reserve: batch %d of task %s already has a bound run "
    "(run_id=%s); a batch whose reservation was released cannot be "
    "reserved again; an already reserved batch with a bound run only "
    "restores the repository writer guard")
TASK_BATCH_LIVE_RESERVATION = (
    "reserve: batch %d of task %s cannot reserve while batch %d "
    "holds the live reservation; release it first (at most one "
    "batch of a task may hold an active reservation)")
TASK_RESERVE_GUARD_CONFLICT = (
    "reserve: this repository's writer guard is currently held by "
    "task %s; task %s must not reserve batch %d")
TASK_RESERVE_RUN_BUDGET_EXHAUSTED = (
    "reserve: the run budget of task %s is exhausted (%d of %d "
    "workflow runs used); the budget is not extended automatically"
    " — after the user agrees, return the task to active with"
    " `wake <task> --resume`, then decide whether to raise the"
    " cap (policy.max_workflow_runs is frozen at task start);"
    " batch %d got no reservation")
TASK_RELEASE_PRECONDITION = (
    "%s: batch %d of task %s must be a reserved batch without a "
    "bound run (reservation=%r, run=%s); only an unbound reserved "
    "batch may be released, marked rejected, or marked unknown")
TASK_MARK_SUBMIT_INVALID = (
    "mark_submit: submit %r is not in the allowed values "
    "(rejected, unknown)")
# 暂停 / 停泊（waiting_user）的任务不派发：reserve 拒绝（先经
# wake --resume 或授权追加修复轮回到 active）
TASK_RESERVE_WAITING_USER = (
    "reserve refused: task %s is waiting for the user (paused or "
    "parked) - a paused task dispatches nothing. Resume it first "
    "(`wake %s --resume`), or record the authorized extra round "
    "(`review %s glm-reviewer <verdict> --extra-round`), then "
    "reserve again.")
# reserve 的延续性闸（ContinuityRefused）：自动续跑任务计时器未武装
# 好且无豁免判定时拒绝派发，判定随异常携带（CLI 原样输出，主会话照
# 判定里的 wake.command 重新武装计时器）
TASK_RESERVE_CONTINUITY_REQUIRED = (
    "reserve: task %s has work outstanding and no resume timer is armed "
    "(state %s, reason %s) - start the timer the refusal carries "
    "(wake.command, in background mode), register it with `wake <task_id> "
    "--armed <wake.carrier_id> --wake-at <wake.wake_at>`, then reserve again")
TASK_RESERVE_CONTINUITY_SHAPE_INVALID = (
    "reserve: the continuity verdict must be a dict with exactly the keys "
    "%s, a boolean `required` and a known state")
TASK_RESERVE_CONTINUITY_MISSING = (
    "reserve: task %s resumes automatically and its timer is not armed "
    "(wake_state=%r, wake_at=%r); the caller must pass a continuity "
    "verdict - the CLI does")

# —— run 绑定与登记（bind_run / record_result） ——

TASK_BIND_RUN_ID_INVALID = (
    "bind_run: run_id must be a non-empty string, got %r")
TASK_BATCH_NOT_RESERVED = (
    "bind_run: batch %d of task %s has reservation=%r; nothing may "
    "be submitted without a reservation — call `reserve` first")
TASK_RUN_ID_ALREADY_BOUND = (
    "bind_run: run_id %r is already bound to batch %d of task %s; "
    "a run id binds to exactly one batch")
TASK_RUN_IN_FLIGHT = (
    "bind_run: batch %d of task %s already has run %r in flight "
    "(state=%r); record its terminal state with record_result "
    "before binding another run")
TASK_RESULT_RUN_MISMATCH = (
    "record_result: batch %d of task %s has no bound run %r "
    "(bound run_id=%s); record_result must repeat the bound "
    "run_id")
TASK_RESULT_STATE_INVALID = (
    "run_state %r is not in the allowed values (%s)")
TASK_RESULT_STOP_REASON_REQUIRED = (
    "record_result: run_state \"stopped\" requires a stop_reason "
    "in (%s); got %r")
TASK_RESULT_STOP_REASON_NULL_REQUIRED = (
    "record_result: stop_reason must be None unless run_state is "
    "\"stopped\" (run_state=%r, stop_reason=%r)")
TASK_RESULT_SOURCE_INVALID = (
    "record_result: source %r is not in the allowed values (%s)")
TASK_RESULT_SOURCE_UNKNOWN_REQUIRED = (
    "record_result: run_state \"unknown\" requires source "
    "\"unknown\" (got %r)")
TASK_RESULT_SOURCE_UNKNOWN_FORBIDDEN = (
    "record_result: source \"unknown\" is only valid together "
    "with run_state \"unknown\" (run_state=%r)")
TASK_RESULT_BLOCKS_TYPE = (
    "record_result: blocks must be a dict or None, got %s")
TASK_RESULT_BLOCK_UNKNOWN = (
    "record_result: blocks key %r does not belong to batch %d's "
    "blocks (%s)")
TASK_RESULT_BLOCK_INVALID = (
    "record_result: blocks[%s] must be a dict with exactly the "
    "keys (status, gate), status in (%s), and gate in (%s); "
    "got %r")

# —— 验收（record_validation） ——

# 零 run 拦截（record_validation；op = 入口名）：任务还没有任何绑定
# run 的批次——实施必须先交给工作流（record_batch、reserve、bind_run），
# 主会话不得自施验收
TASK_NO_WORKFLOW_RUN = (
    "%s: task %s has no batch with a bound run yet; implementation "
    "must be delegated to a workflow run first (record_batch, "
    "reserve, then bind_run)")
TASK_RECORD_VALIDATION_STATUS_INVALID = (
    "record_validation: status %r is not in the allowed values (%s)")
TASK_RECORD_VALIDATION_SUMMARY_INVALID = (
    "record_validation: summary must be a string or None, got %r")
TASK_VALIDATION_EVIDENCE_INVALID = (
    "record_validation: evidence %r is not in the allowed values "
    "(%s)")
TASK_VALIDATION_CHECKS_TYPE = (
    "record_validation: checks must be an array of check dicts or "
    "None, got %s")
TASK_VALIDATION_CHECK_INVALID = (
    "record_validation: checks[%d] must be a dict with exactly the "
    "keys (command, exit_code, note), a non-empty string command, "
    "an integer or null exit_code, and a string or null note; "
    "got %r")
TASK_VALIDATION_RUN_IN_FLIGHT = (
    "%s: task %s still has a run in flight (batch %d, run_id=%s, "
    "state=%r); record its terminal state with record_result "
    "before validating")
TASK_VALIDATION_OUT_OF_SCOPE = (
    "record_validation: %d changed path(s) fall outside the task's "
    "ownership scopes (%s); a passed validation requires every "
    "change inside the declared scopes; record \"failed\", extend "
    "the scopes, or revert the changes")
# 验收更严条件（passed 才检查；failed 照常可记）
TASK_VALIDATION_RESULT_MISSING = (
    "record_validation: batch %d's run %r completed without any "
    "block results; register them first with `result <task_id> "
    "--batch %d --run %s --blocks <file>` before validating")
TASK_VALIDATION_BLOCKS_NOT_PASSED = (
    "record_validation: not every block succeeded; a passed "
    "validation requires every block to report status=complete"
    " with gate passed or not_applicable:%s; hand the failing"
    " blocks to a fix workflow and re-validate")
TASK_VALIDATION_EVIDENCE_NOT_RUN = (
    "record_validation: evidence \"not_run\" cannot back a passed "
    "validation; run the checks for real and record with evidence"
    " \"run\", or record \"failed\"")
TASK_VALIDATION_STATIC_NOT_ALLOWED = (
    "record_validation: evidence \"static_only\" is only allowed"
    " when policy.allow_real_execution is false or none of the"
    " covered blocks declares a gate; these covered blocks declare"
    " gates that must really execute: %s")
TASK_VALIDATION_STALE_DOWNSTREAM = (
    "record_validation: %d stale downstream edge(s) after revision;"
    " these downstream blocks were not re-delivered after their"
    " upstream was revised: %s; put the downstream blocks into a new"
    " batch and re-run them, or with the user's decision abandon /"
    " finish the task (a failed validation is not blocked)")

# —— 终审顺序闸与修复轮上限（v3.2 按事实排序闸） ——

# 终审顺序闸一（先验收后终审）
TASK_REVIEW_NO_VALIDATION = (
    "record_review: task %s has no validation record yet; "
    "refusing to record the review "
    "(validate before review; run record_validation first)")
TASK_REVIEW_VALIDATION_FAILED = (
    "record_review: the recorded validation of task %s is %r; "
    "a review requires a passed validation (re-validate after "
    "fixing)")

TASK_REVIEW_MAX_FIX_ROUNDS_INVALID = (
    "record_review: max_fix_rounds must be an integer >= 0 "
    "(booleans are not integers), got %r")
# 锁内权威复核命中上限（预检与提交之间的并发改写路径，无法在锁内
# 停泊——消息不承诺停泊）
TASK_REVIEW_FIX_ROUND_CAP = (
    "record_review: the fix-round cap is reached (fix_rounds=%d "
    ">= max_fix_rounds=%d); return to the analysis phase instead "
    "of recording another fix-first or rethink verdict")
# 预检命中上限（常态路径）：不记录评审，任务停泊 waiting_user 后拒绝
TASK_REVIEW_FIX_ROUND_CAP_PARKED = (
    "record_review: fix round cap (%d) reached; the fix-round "
    "budget is exhausted and the task is parked in waiting_user "
    "for the user; after the user explicitly agrees to one more "
    "round, record the verdict with `review <task_id> <reviewer> "
    "<verdict> --extra-round`")
# extra_round 只对 fix-first / rethink 有意义；interrupted 只对 pending
# 有意义
TASK_REVIEW_EXTRA_ROUND_VERDICT_INVALID = (
    "record_review: extra_round=True is only valid with verdict "
    "\"fix-first\" or \"rethink\" (got %r)")
TASK_REVIEW_INTERRUPTED_VERDICT_INVALID = (
    "record_review: interrupted=True is only valid with verdict "
    "\"pending\" (got %r)")
TASK_REVIEW_STALE_AFTER_LAUNCH = (
    "record_review: batches with runs are missing from the "
    "validation record or still in flight (batches: %s); task %s "
    "must finish all implementation runs and re-validate before "
    "the review")
TASK_REVIEW_DISPATCH_AGENT_INVALID = (
    "record_review: dispatch_agent must be a string or None, "
    "got %r")
TASK_RECORD_REVIEW_REVIEWER_EMPTY = (
    "record_review: reviewer must be a non-empty string, got %r")
TASK_RECORD_REVIEW_VERDICT_INVALID = (
    "record_review: verdict %r is not in the allowed values (%s)")
TASK_RECORD_REVIEW_FINDINGS_INVALID = (
    "record_review: findings must be a non-empty string or None, "
    "got %r")
# pending（终审进行中）只登记事实、不带发现：findings 归最终裁决
TASK_REVIEW_PENDING_FINDINGS_INVALID = (
    "record_review: a pending verdict records no findings; pass "
    "them later with the final verdict (ship / fix-first / rethink)")
# 同一交付不得再审（规格 3.6）：已有 fix-first / rethink 裁决且交付
# 未变时，登记其它裁决一律拒绝（同一裁决的重复登记仍幂等）
TASK_REVIEW_SAME_DELIVERY = (
    "review refused: task %s already has a `%s` verdict on the current "
    "delivery; recording `%s` without new implementation would review "
    "the same delivery twice. Implement the fix, accept again "
    "(`validate %s passed`), then record the verdict of a new review.")

# —— 状态推进（set_status；终态只能经 complete / fail / cancel） ——

TASK_SET_STATUS_INVALID = "set_status: status %r is not in the allowed values (%s)"

# —— v3 唤醒武装 / 唤醒恢复记账 ——

TASK_ARM_ID_EMPTY = (
    "arm_wake: carrier_id must be a non-empty string, got %r")
TASK_ARM_WAKE_AT_EMPTY = (
    "arm_wake: wake_at must be a non-empty string, got %r")
TASK_ARM_MODE_INVALID = (
    "arm_wake: task %s has resume.mode=%r; arming a wake requires "
    "resume.mode \"auto\"")
TASK_ARM_WAITING_USER = (
    "arm_wake: task %s is waiting for the user (status "
    "\"waiting_user\"); automatic wake timers are not armed while "
    "the task waits — resume it first with `wake <task_id> "
    "--resume`")
TASK_WAKE_MODE_INVALID = (
    "record_wake_resumed: task %s has resume.mode=%r; recording a "
    "wake resume requires resume.mode \"auto\"")
TASK_WAKE_BUDGET_EXHAUSTED = (
    "record_wake_resumed: the resume budget of task %s is "
    "exhausted (resume.count=%d >= resume.max=%d); move the task "
    "to waiting_user for the user to handle")
TASK_WAKE_CARRIER_STALE = (
    "record_wake_resumed: carrier %r does not match the currently "
    "armed wake carrier of task %s (armed carrier=%r, wake_state=%r);"
    " an automatic resume only counts against the carrier the task "
    "currently has armed")
# record_wake_fired（自动计时器到点记账：计数档 / 巡视档）
TASK_WAKE_FIRED_COUNTED_INVALID = (
    "record_wake_fired: counted must be a bool, got %r")
TASK_WAKE_FIRED_CARRIER_REQUIRED = (
    "record_wake_fired: carrier_id must be a non-empty string, got %r")
TASK_WAKE_FIRED_MODE_INVALID = (
    "record_wake_fired: task %s has resume.mode=%r; recording an "
    "automatic wake requires resume.mode \"auto\"")
TASK_WAKE_FIRED_BUDGET_EXHAUSTED = (
    "record_wake_fired: the resume budget of task %s is exhausted "
    "(resume.count=%d >= resume.max=%d); move the task to waiting_user "
    "for the user to handle")
TASK_WAKE_FIRED_CARRIER_STALE = (
    "record_wake_fired: carrier %r does not match the currently armed "
    "wake carrier of task %s (armed carrier=%r, wake_state=%r); only the "
    "carrier the task armed records an automatic wake - zero count")

# —— 终态收尾 ——

TASK_FINISH_RUN_IN_FLIGHT = (
    "%s: task %s still has run %r in flight (batch %d, state=%r); "
    "the host workflow must be stopped and its terminal state "
    "recorded with record_result before finishing the task")
# 未知提交按「可能正在执行」对待：finish fail|cancel 先核实（有 run
# 就 launch 绑定并登记终态；确认没有 run 才释放预约）
TASK_FINISH_SUBMIT_UNKNOWN = (
    "finish %s refused: task %s has batches whose submission outcome "
    "is unknown (batches: %s) - a workflow may still be running for "
    "them. Verify on the host first: bind the run you find "
    "(`launch %s <run_id> --batch <k>`) and record its terminal state "
    "with `result`, or release the reservation only after confirming "
    "that no run was started (`reserve %s --batch <k> --release`); "
    "then finish again.")
TASK_FINISH_POST_COMMIT_MISMATCH = (
    "%s: after the state transaction committed, task %s is in "
    "%r, not the target terminal state %r; refusing to "
    "append events and release the guard")

# ============================================================
# —— runtime/state.py：盘面拒绝消息 ——
# ============================================================

# —— legacy 标识归一 ——

STATE_NORMALIZE_NOT_DICT = (
    "Task identity normalization failed: the input must be a "
    "JSON object")
STATE_NORMALIZE_MISSING_KEY = (
    "Task identity normalization failed: missing task identity "
    "key (%s)")
STATE_NORMALIZE_EMPTY_VALUE = (
    "Task identity normalization failed: the value of %s must be "
    "a non-empty string")

# —— 旧账本（pre-3.2）：只读可载入，写入口一律拒绝 ——

TASK_NEEDS_MIGRATION = (
    "task %s has a pre-3.2 ledger; export or verify it manually "
    "before continuing")

# —— 校验（validate_state 及其子校验器；路径前缀形如
#    repository.root） ——

STATE_ENUM_ERROR = "%s %r is not in the allowed values (%s)"
STATE_KEYS_MISMATCH = "%s must contain exactly the keys (%s)"
STATE_NOT_OBJECT_PATH = "%s must be a JSON object"
STATE_NONEMPTY_STRING_PATH = "%s must be a non-empty string"
STATE_STRING_OR_NULL_PATH = "%s must be a string or null"
STATE_REPOSITORY_NOT_OBJECT = "repository must be a JSON object"
STATE_REPOSITORY_ROOT_EMPTY = "repository.root must be a non-empty string"
STATE_BLOCKS_NOT_ARRAY = "blocks must be an array"
STATE_VALIDATION_NOT_OBJECT = "validation must be a JSON object"
STATE_VALIDATION_KEYS_MISMATCH = (
    "validation must contain exactly the keys (%s)")
STATE_REVIEW_NOT_OBJECT = "review must be a JSON object"
STATE_REVIEW_KEYS_MISMATCH = (
    "review must contain exactly the keys (%s)")
STATE_RESUME_NOT_OBJECT = "resume must be a JSON object"
STATE_RESUME_KEYS_MISMATCH = (
    "resume must contain exactly the keys (%s)")
STATE_RESUME_COUNT_INVALID = (
    "resume.%s must be an integer >= 0 (booleans are not integers)")
STATE_RESUME_BUDGET_INVARIANT = (
    "resume.count %d must not exceed resume.max %d "
    "(budget invariant: count <= max)")
STATE_RESUME_CARRIER_FIELD_INVALID = (
    "resume.%s must be a non-empty string or null")
STATE_REVIEW_ROUND_INVALID = (
    "review.round must be an integer >= 0 (booleans are not "
    "integers)")
STATE_NOT_OBJECT = "state must be a JSON object"
STATE_MISSING_REQUIRED_KEY = "Missing required top-level key %s"
STATE_TASK_ID_EMPTY = "task_id must be a non-empty string"
STATE_TASK_ID_FORMAT = (
    "task_id %r does not match format ^[A-Za-z0-9][A-Za-z0-9-]*\\Z"
    " (must start with an alphanumeric and contain only "
    "alphanumerics and hyphens)")
STATE_GOAL_EMPTY = "goal must be a non-empty string"
STATE_FIX_ROUNDS_INVALID = (
    "fix_rounds must be an integer >= 0 (booleans are not integers)")
STATE_ASSURE_STRICT_FINAL_REVIEW_REQUIRED = (
    "policy.assure \"strict\" requires policy.final_review=true "
    "(strict assurance mandates the final review)")
STATE_SCHEMA_VERSION_MISMATCH = (
    "schema must be the integer %d (found %r); a ledger whose "
    "schema key is missing or different is a pre-3.2 ledger and "
    "is never auto-upgraded")

# —— repository（恰五键：root / branch / start_head /
#    dirty_at_start / worktree） ——

STATE_REPOSITORY_KEYS_MISMATCH = (
    "repository must contain exactly the keys (%s)")
STATE_REPOSITORY_BRANCH_INVALID = (
    "repository.branch must be a string or null")
STATE_REPOSITORY_START_HEAD_INVALID = (
    "repository.start_head must be a string or null")
STATE_REPOSITORY_START_HEAD_NOT_OID = (
    "repository.start_head must be a full git object id (40 or 64 hex"
    " digits) or null, got %.80r")
STATE_REPOSITORY_DIRTY_NOT_ARRAY = (
    "repository.dirty_at_start must be an array")
STATE_REPOSITORY_DIRTY_ITEM_INVALID = (
    "repository.dirty_at_start[%d] must be a JSON object with a "
    "non-empty \"path\" string and a non-empty \"layer\" string")
STATE_REPOSITORY_DIRTY_LAYER_FORBIDDEN = (
    "repository.dirty_at_start[%d].layer must not be \"committed\""
    " (dirty_at_start only records index / worktree / untracked "
    "facts)")
STATE_REPOSITORY_WORKTREE_NOT_OBJECT = (
    "repository.worktree must be a JSON object or null")
STATE_REPOSITORY_WORKTREE_KEYS_MISMATCH = (
    "repository.worktree must contain exactly the keys (%s)")
STATE_REPOSITORY_WORKTREE_PATH_EMPTY = (
    "repository.worktree.path must be a non-empty string")
STATE_REPOSITORY_WORKTREE_BRANCH_INVALID = (
    "repository.worktree.branch must be a string or null")

# —— policy（十四键 + sources；与 config 合并后的冻结有效策略） ——

STATE_POLICY_NOT_OBJECT = "policy must be a JSON object"
STATE_POLICY_KEYS_MISMATCH = (
    "policy must contain exactly the keys (%s)")
STATE_POLICY_BOOL_INVALID = (
    "policy.%s must be a boolean (true or false)")
STATE_POLICY_NONNEG_INT_INVALID = (
    "policy.%s must be an integer >= 0 (booleans are not integers)")
STATE_POLICY_POSITIVE_INT_OR_NULL_INVALID = (
    "policy.%s must be null or an integer >= 1 (booleans are not "
    "integers)")
STATE_POLICY_SOURCES_NOT_OBJECT = (
    "policy.sources must be a JSON object")
STATE_POLICY_SOURCES_KEYS_MISMATCH = (
    "policy.sources must contain exactly the keys (%s)")
STATE_POLICY_SOURCES_VALUE_INVALID = (
    "policy.sources[%s] %r is not in the allowed values (%s)")

# —— roles（恰五键：worker_model / scout_model / reviewer_model /
#    effective / sources） ——

STATE_ROLES_NOT_OBJECT = "roles must be a JSON object"
STATE_ROLES_KEYS_MISMATCH = (
    "roles must contain exactly the keys (%s)")
STATE_ROLES_WORKER_MODEL_INVALID = (
    "roles.worker_model must be a non-empty string")
STATE_ROLES_OPTIONAL_MODEL_INVALID = (
    "roles.%s must be a non-empty string or null")
STATE_ROLES_EFFECTIVE_NOT_OBJECT = (
    "roles.effective must be a JSON object")
STATE_ROLES_EFFECTIVE_KEYS_MISMATCH = (
    "roles.effective must contain exactly the keys (%s)")
STATE_ROLES_EFFECTIVE_VALUE_INVALID = (
    "roles.effective.%s must be a non-empty string")
STATE_ROLES_SOURCES_NOT_OBJECT = (
    "roles.sources must be a JSON object")
STATE_ROLES_SOURCES_KEYS_MISMATCH = (
    "roles.sources must contain exactly the keys (%s)")
STATE_ROLES_SOURCES_VALUE_INVALID = (
    "roles.sources.%s %r is not in the allowed values (%s)")

# —— batches（批次 + 预约 / 提交 / run 事实） ——

STATE_BATCHES_NOT_ARRAY = "batches must be an array"
STATE_BATCH_ITEM_NOT_OBJECT = "batches[%d] must be a JSON object"
STATE_BATCH_KEYS_MISMATCH = (
    "batches[%d] must contain exactly the keys (%s)")
STATE_BATCH_NUMBER_INVALID = (
    "batches[%d].batch must be a positive integer (booleans are "
    "not integers)")
STATE_BATCH_NUMBER_NOT_INCREASING = (
    "batches[%d].batch %r does not strictly increase (previous "
    "batch number %r)")
STATE_BATCH_BLOCKS_NOT_ARRAY = (
    "batches[%d].blocks must be an array")
STATE_BATCH_BLOCKS_EMPTY = (
    "batches[%d].blocks must be a non-empty array")
STATE_BATCH_BLOCKS_ITEM_INVALID = (
    "batches[%d].blocks[%d] must be a non-empty string")
STATE_BATCH_BLOCKS_DUPLICATE = (
    "batches[%d].blocks must not contain duplicate block ids (%r "
    "appears more than once)")
STATE_BATCH_FIELD_EMPTY = (
    "batches[%d].%s must be a non-empty string")
STATE_BATCH_SCRIPT_SHA256_INVALID = (
    "batches[%d].script_sha256 must be null or a 64-digit lowercase hex digest")
STATE_BATCH_DEPS_NOT_ARRAY = (
    "batches[%d].depends_on_batches must be an array")
STATE_BATCH_DEP_INVALID = (
    "batches[%d].depends_on_batches[%d] must be a positive integer"
    " less than this batch number (%d)")
STATE_BATCH_RUN_REQUIRES_ACCEPTED_SUBMIT = (
    "batches[%d]: a batch with a bound run must have"
    " submit=\"accepted\" (submit=%r)")
STATE_BATCH_RELEASED_WITH_UNKNOWN_SUBMIT = (
    "batches[%d] is released but its submit is unknown; a released batch's submission"
    " outcome is not_submitted or rejected")
STATE_BATCH_ACTIVE_RESERVATION_CONFLICT = (
    "at most one batch may hold an active reservation"
    " (reservation=\"reserved\" with run null or state"
    " running/unknown); conflicting batches: %s")
STATE_BATCH_RUN_ID_DUPLICATE = (
    "run_id %r is bound to both batch %d and batch %d; run ids "
    "must be unique within the task")

# —— run（恰七键；宿主词汇 + 证据来源） ——

STATE_RUN_NOT_OBJECT = "%s must be a JSON object"
STATE_RUN_KEYS_MISMATCH = (
    "%s must contain exactly the keys (%s)")
STATE_RUN_FIELD_EMPTY = (
    "%s.%s must be a non-empty string")
STATE_RUN_STOP_REASON_NULL_REQUIRED = (
    "%s.stop_reason must be null unless run.state is \"stopped\""
    " (state=%r, stop_reason=%r)")
STATE_RUN_STOP_REASON_REQUIRED = (
    "%s.stop_reason must be set when run.state is \"stopped\""
    " (got null)")
STATE_RUN_BLOCKS_NOT_DICT = "%s.blocks must be a JSON object"
STATE_RUN_BLOCK_ENTRY_KEYS_MISMATCH = (
    "%s.blocks[%s] must contain exactly the keys (status, gate)")
STATE_RUN_BLOCK_KEY_NOT_IN_BATCH = (
    "%s.blocks key %r does not belong to this batch's blocks (%s)")

# —— delivery（交付身份：Git 事实清单） ——

STATE_DELIVERY_HEAD_INVALID = "%s.head must be a string or null"
STATE_DELIVERY_BRANCH_INVALID = "%s.branch must be a string or null"
STATE_DELIVERY_FACTS_NOT_ARRAY = "%s.facts must be an array"
STATE_DELIVERY_FACT_ITEM_INVALID = (
    "%s.facts[%d] must be a JSON object with a non-empty \"path\""
    " string")
STATE_DELIVERY_OBSERVED_AT_EMPTY = (
    "%s.observed_at must be a non-empty string")

# —— validation（恰七键：status / delivery / checks / evidence /
#    batches / summary / recorded_at） ——

STATE_VALIDATION_STATUS_INVALID = (
    "validation.status %r is not in the allowed values (%s)")
STATE_VALIDATION_DELIVERY_REQUIRED = (
    "validation.delivery must not be null (validation must be "
    "anchored to an observed delivery identity)")
STATE_VALIDATION_CHECKS_NOT_ARRAY = (
    "validation.checks must be an array")
STATE_VALIDATION_CHECK_ITEM_INVALID = (
    "validation.checks[%d] must be a JSON object")
STATE_VALIDATION_CHECK_EXIT_CODE_INVALID = (
    "validation.checks[%d].exit_code must be an integer or null"
    " (booleans are not integers)")
STATE_VALIDATION_CHECK_NOTE_INVALID = (
    "validation.checks[%d].note must be a string or null")
STATE_VALIDATION_EVIDENCE_INVALID = (
    "validation.evidence %r is not in the allowed values (%s)")
STATE_VALIDATION_BATCHES_NOT_ARRAY = (
    "validation.batches must be an array")
STATE_VALIDATION_BATCHES_ITEM_INVALID = (
    "validation.batches[%d] must be a positive integer (booleans "
    "are not integers)")
STATE_VALIDATION_BATCHES_DUPLICATE = (
    "validation.batches must not contain duplicates (%d appears "
    "more than once)")
STATE_VALIDATION_SUMMARY_INVALID = (
    "validation.summary must be a string or null")
STATE_VALIDATION_RECORDED_AT_EMPTY = (
    "validation.recorded_at must be a non-empty string")

# —— review（恰七键：reviewer / verdict / delivery / findings /
#    round / dispatch / recorded_at） ——

STATE_REVIEW_REVIEWER_EMPTY = (
    "review.reviewer must be a non-empty string")
STATE_REVIEW_VERDICT_INVALID = (
    "review.verdict %r is not in the allowed values (%s)")
STATE_REVIEW_DELIVERY_REQUIRED = (
    "review.delivery must not be null (the review verdict must be "
    "anchored to an observed delivery identity)")
STATE_REVIEW_FINDINGS_INVALID = (
    "review.findings must be a string or null")
STATE_REVIEW_DISPATCH_NOT_OBJECT = (
    "review.dispatch must be a JSON object")
STATE_REVIEW_DISPATCH_KEYS_MISMATCH = (
    "review.dispatch must contain exactly the keys (%s)")
STATE_REVIEW_DISPATCH_AGENT_ID_INVALID = (
    "review.dispatch.agent_id must be a string or null")
STATE_REVIEW_RECORDED_AT_EMPTY = (
    "review.recorded_at must be a non-empty string")

# —— cancel（恰两键：requested_at / confirmed_at） ——

STATE_CANCEL_NOT_OBJECT = "cancel must be a JSON object"
STATE_CANCEL_KEYS_MISMATCH = (
    "cancel must contain exactly the keys (%s)")
STATE_CANCEL_REQUESTED_AT_EMPTY = (
    "cancel.requested_at must be a non-empty string")
STATE_CANCEL_CONFIRMED_AT_INVALID = (
    "cancel.confirmed_at must be a string or null")

# —— 状态迁移门 ——

STATE_TRANSITION_NO_TARGETS = (
    "none (terminal states accept no transitions)")
STATE_TRANSITION_DISALLOWED = (
    "status transition refused: %r → %r is not allowed "
    "(allowed targets of %s: %s; "
    "see TASK_TRANSITIONS for the full transition table)")

# —— per-task 状态事务（结构性拒绝，消息即契约文案） ——

STATE_TX_TASK_MISSING = (
    "state transaction: task %s does not exist (no state.json); "
    "refusing to read or write")
STATE_TX_ID_MISMATCH = (
    "state transaction: on-disk state.json normalized task id "
    "%r does not match target %r"
    "; refusing to write to a misaligned ledger")
STATE_TX_SCHEMA_INVALID = (
    "state transaction: on-disk state.json schema is invalid; "
    "refusing to write on top of it "
    "(corruption is never overwritten): %s")
STATE_SAVE_INVALID = "state is invalid and cannot be saved: %s"
STATE_TX_NEW_TASK_ID_MISMATCH = (
    "state transaction: new state.task_id %r does not match the "
    "transaction target %r; refusing "
    "to commit because the directory and content task ids must agree")
STATE_TX_MUTATE_RETURN_INVALID = (
    "update_task_state: mutate must return the complete state "
    "dict, got %s")
STATE_TX_LOCK_TIMEOUT_INVALID = (
    "update_task_state: lock_timeout_seconds must be None or a "
    "non-negative number of seconds (bool is not a number here), "
    "got %.80r")
STATE_SAVE_DIR_ID_MISMATCH = (
    "save_state: directory task_id %r does not match "
    "state.task_id %r "
    "(the directory and content task ids must agree; to "
    "migrate, rebuild the directory under the content ID "
    ")")
STATE_LOAD_CORRUPT = "state.json is corrupt and cannot be parsed (%s): %s"

# —— 仓库根绑定 / 构造 ——

STATE_BIND_REPO_ROOT_INVALID = (
    "bind_repository_root: repo_root must be a non-empty string "
    "path, got %r")
STATE_NEW_TASK_BLOCKS_TYPE = (
    "new_task_state: blocks must be a list or tuple, got %s")
STATE_NEW_TASK_RESUME_TYPE = (
    "new_task_state: resume must be a dict or None, got %s")
STATE_NEW_TASK_REPOSITORY_TYPE = (
    "new_task_state: repository must be a dict, got %s")
STATE_NEW_TASK_POLICY_TYPE = (
    "new_task_state: policy must be a dict, got %s")
STATE_NEW_TASK_ROLES_TYPE = (
    "new_task_state: roles must be a dict, got %s")

# —— 发现（corrupt / orphaned 桶 reason） ——

STATE_DISCOVER_CORRUPT = "state.json is corrupt: %s"
STATE_DISCOVER_UNREADABLE = "state.json is unreadable: %s"
STATE_DISCOVER_NO_STATE = "no state.json"
STATE_DISCOVER_UNKNOWN_STATUS = "unknown status: %s"
STATE_DISCOVER_NEEDS_MIGRATION = (
    "pre-3.2 ledger (schema key missing or not %d); export or "
    "verify it manually before continuing")

# ============================================================
# —— runtime/writer_guard.py：结构校验消息 ——
# ============================================================

WRITER_GUARD_TASK_ID_INVALID = (
    "writer_guard: task_id must be a non-empty string (supplied "
    "by the caller), got %r")

# ============================================================
# —— runtime/worktree.py：可选独立工作区（create-only） ——
# ============================================================

WORKTREE_TASK_ID_INVALID = (
    "worktree.create: task_id must start with a letter or digit and contain"
    " only letters, digits, dots, underscores and hyphens (no path"
    " separators, no \"..\"), got %.80r")
WORKTREE_NAME_INVALID = (
    "worktree.create: name must start with a letter or digit and contain"
    " only letters, digits, dots, underscores and hyphens (no path"
    " separators, no \"..\"), got %.80r")
WORKTREE_PATH_EXISTS = (
    "worktree.create: the worktree path already exists; refusing"
    " to overwrite or reuse it: %s")
WORKTREE_BRANCH_EXISTS = (
    "worktree.create: the branch %s already exists; refusing to"
    " overwrite or reuse it (path %s)")
WORKTREE_CREATE_FAILED = (
    "worktree.create: `git worktree add %s -b %s` returned"
    " returncode=%d (repo=%s); stderr: %s")
