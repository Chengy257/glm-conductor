#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor runtime 用户可见消息常量（v2.6.1 W3a 单源集中面）。

职责：
    CLI 面用户可见字符串的单一常量源：runtime/cli.py 的 USAGE 与全部
    用户可见消息（缺子命令 / 未知子命令 / 用法错误 / 退出码映射消息 /
    模型选型拒绝）、runtime/task.py 的生命周期拒绝与决策 reason 文案、
    runtime/state.py 的盘面拒绝消息（含 LEGACY_STATE_GUIDANCE）、
    runtime/writer_guard.py 的持有人 / 冲突结构校验消息。

纪律（v2.6.1 W3a，行为零变）：
    本模块只做搬移不做改写——每个常量值与抽取自原模块的字符串字面量
    逐字节一致（同一中文文案、同一 %s/%r/%d 占位符、同一标点）；格式
    化仍在原调用点原样执行，消费模块仅经 import 接线。结构性消息
    （STATE_TX_* / STATE_SAVE_* / STATE_LOAD_CORRUPT）与分类锚
    STRUCTURAL_STATE_ERROR_PREFIXES（cli._is_structural_state_rejection
    的识别前缀表）同置本模块——后者必须与 state 层消息逐字同步，W3b
    英文化时同文件一并翻转，单源防漂移。

依赖：
    零 import（叶子模块，仅常量）；3.7 兼容语法；仅 Python 3 标准库。
"""

# ============================================================
# —— 共享：legacy 指引与结构性分类锚 ——
# ============================================================

# v2.3 遗留任务的一行处置指引（cli.py / hooks / recovery.py 尚在引用
# 该语义面，本块先保留；v3 后续块重写消费方时再行退役）
LEGACY_STATE_GUIDANCE = (
    "v2.3 legacy task: wrap up or explicitly abandon it under 2.3.x"
    " (v2.4 does not auto-migrate and never fabricates v2.4"
    " completion evidence)")

# 盘上 state 结构性 ValueError 的稳定消息前缀（cli.
# _is_structural_state_rejection 的分类锚——state 层消息即契约文案，
# 改动须同步本表；锚定 state.load_state 的损坏解析拒绝与
# _transaction_state / _transaction_commit 的严格读写闸）。
STRUCTURAL_STATE_ERROR_PREFIXES = (
    "state.json is corrupt and cannot be parsed",
    "state transaction: on-disk state.json normalized task id",
    "state transaction: on-disk state.json schema is invalid",
    "state is invalid and cannot be saved",
    "state transaction: new state.task_id",
)

# ============================================================
# —— runtime/cli.py：USAGE 与用户可见消息 ——
# ============================================================

# USAGE 帮助块（缺子命令 / 未知子命令 / 参数个数错误统一追加）
CLI_USAGE = (
    "Usage: python3 plugins/glm-conductor/runtime/cli.py "
    "review-record <repo_root> <task_id> <reviewer> <verdict> [note] | "
    "quota-resolve <repo_root> [--force-refresh] | "
    "quota-wait <repo_root> <task_id> [--force-refresh] | "
    "quota-resume-authorize <repo_root> <task_id> <max_resumes> | "
    "quota-resume-decision <repo_root> <task_id> [--force-refresh] | "
    "quota-resume-confirm <repo_root> <task_id> | "
    "v24-compile <dag-json> [--task-ref <id>] [--out <path>] | "
    "writer-acquire <repo_root> <task_id> [--run-id <id>] | "
    "writer-release <repo_root> <task_id> [--run-id <id>] [--force] | "
    "writer-show <repo_root> | "
    "[legacy low-level shell] v24-record-run <task_ref> <run-id> "
    "[--artifact <path>] | "
    "workflow-model-select <models-json> [--model <exact-id>] "
    "[--task-ref <task_id>] [--repo-root <path>] | "
    "worker-model-pin <repo_root> <task_id> <exact-id> | "
    "quota-automation-bind <repo_root> <task_id> <automation_id> | "
    "quota-automation-clear <repo_root> <task_id> [automation_id] | "
    "quota-continuity-preflight <repo_root> <task_id> | "
    "task-create <repo_root> <task_id> <goal> <mode> <assurance> "
    "[--dag <path>] [--auto-approve-workflow] | "
    "record-validation <repo_root> <task_id> <passed|failed> "
    "[--summary <s>] [--commands <s>] ... | "
    "task-complete <repo_root> <task_id> | "
    "task-fail <repo_root> <task_id> | "
    "task-cancel <repo_root> <task_id> | "
    "exit-waiting <repo_root> <task_id> | "
    "task-record-workflow-run <repo_root> <task_id> <run-id> | "
    "chain-block-record <repo_root> <task_id> <block_id> "
    "<impl|impl-flash> [--ownership <s>]")

# —— 用法错误（_dispatch；调用点统一 + CLI_USAGE）——

CLI_USAGE_MISSING_SUBCOMMAND = "Missing subcommand."
CLI_USAGE_REVIEW_RECORD = (
    "review-record requires <repo_root> <task_id> <reviewer> "
    "<verdict> [note]: four or five arguments.")
CLI_USAGE_QUOTA_RESOLVE = (
    "quota-resolve requires <repo_root> [--force-refresh]: "
    "one or two arguments.")
CLI_USAGE_QUOTA_RESOLVE_FLAG = (
    "quota-resolve accepts only --force-refresh as an optional "
    "argument.")
CLI_USAGE_QUOTA_WAIT = (
    "quota-wait requires <repo_root> <task_id> "
    "[--force-refresh]: two or three arguments.")
CLI_USAGE_QUOTA_WAIT_FLAG = (
    "quota-wait accepts only --force-refresh as an optional "
    "argument.")
CLI_USAGE_QUOTA_RESUME_AUTHORIZE = (
    "quota-resume-authorize requires <repo_root> <task_id> "
    "<max_resumes>: three arguments.")
CLI_USAGE_QUOTA_RESUME_DECISION = (
    "quota-resume-decision requires <repo_root> <task_id> "
    "[--force-refresh]: two or three arguments.")
CLI_USAGE_QUOTA_RESUME_DECISION_FLAG = (
    "quota-resume-decision accepts only "
    "--force-refresh as an optional argument.")
CLI_USAGE_QUOTA_RESUME_CONFIRM = (
    "quota-resume-confirm requires <repo_root> <task_id>: "
    "two arguments.")
CLI_USAGE_V24_COMPILE = (
    "v24-compile requires <dag-json> [--task-ref <id>] "
    "[--out <path>]: one, three, or five arguments.")
CLI_USAGE_V24_COMPILE_FLAG_VALUE = "v24-compile: flag %r is missing a value."
CLI_USAGE_V24_COMPILE_FLAGS = (
    "v24-compile accepts only --task-ref <id> and "
    "--out <path> as optional arguments (each at most once).")
CLI_USAGE_WRITER_ACQUIRE = (
    "writer-acquire requires <repo_root> <task_id> "
    "[--run-id <id>]: two or four arguments.")
CLI_USAGE_WRITER_ACQUIRE_FLAG = (
    "writer-acquire accepts only --run-id <id> as an optional "
    "argument.")
CLI_USAGE_WRITER_RELEASE = (
    "writer-release requires <repo_root> <task_id> "
    "[--run-id <id>] [--force]: two to five arguments.")
CLI_USAGE_WRITER_RELEASE_FORCE_ONCE = "writer-release accepts --force at most once."
CLI_USAGE_WRITER_RELEASE_RUN_ID_VALUE = "writer-release: --run-id requires exactly one value."
CLI_USAGE_WRITER_RELEASE_RUN_ID_ONCE = "writer-release accepts --run-id at most once."
CLI_USAGE_WRITER_RELEASE_FLAGS = (
    "writer-release accepts only --run-id <id> and "
    "--force as optional arguments.")
CLI_USAGE_WRITER_SHOW = "writer-show requires exactly one argument: <repo_root>."
CLI_USAGE_V24_RECORD_RUN = (
    "v24-record-run requires <task_ref> <run-id> "
    "[--artifact <path>]: two or four arguments.")
CLI_USAGE_V24_RECORD_RUN_FLAG = (
    "v24-record-run accepts only --artifact <path> as an "
    "optional argument.")
CLI_USAGE_WORKFLOW_MODEL_SELECT = (
    "workflow-model-select requires <models-json> "
    "[--model <exact-id>] [--task-ref <task_id>] "
    "[--repo-root <path>]: one, three, five, or seven arguments.")
CLI_USAGE_WORKFLOW_MODEL_SELECT_FLAG_VALUE = (
    "workflow-model-select: flag %r is missing a value.")
CLI_USAGE_WORKFLOW_MODEL_SELECT_FLAGS = (
    "workflow-model-select accepts only "
    "--model <exact-id>, --task-ref <task_id>, and "
    "--repo-root <path> as optional arguments (each at most "
    "once).")
CLI_USAGE_WORKER_MODEL_PIN = (
    "worker-model-pin requires <repo_root> <task_id> "
    "<exact-id>: three arguments.")
CLI_USAGE_QUOTA_AUTOMATION_BIND = (
    "quota-automation-bind requires <repo_root> <task_id> "
    "<automation_id>: three arguments.")
CLI_USAGE_QUOTA_AUTOMATION_CLEAR = (
    "quota-automation-clear requires <repo_root> <task_id> "
    "[automation_id]: two or three arguments.")
CLI_USAGE_QUOTA_CONTINUITY_PREFLIGHT = (
    "quota-continuity-preflight requires <repo_root> <task_id>: "
    "two arguments.")
CLI_USAGE_TASK_CREATE = (
    "task-create requires <repo_root> <task_id> <goal> <mode> "
    "<assurance> [--dag <path>] [--auto-approve-workflow]: five, six, "
    "seven, or eight arguments.")
CLI_USAGE_TASK_CREATE_FLAG = (
    "task-create accepts only --dag <path> and "
    "--auto-approve-workflow as optional arguments.")
CLI_USAGE_TASK_CREATE_AUTO_APPROVE_ONCE = (
    "task-create accepts --auto-approve-workflow at most once.")
CLI_USAGE_RECORD_VALIDATION = (
    "record-validation requires <repo_root> <task_id> "
    "<passed|failed> [--summary <s>] [--commands <s>] ..."
    " (flags come in pairs).")
CLI_USAGE_RECORD_VALIDATION_FLAGS = (
    "record-validation accepts only --summary <s>"
    " (at most once) and --commands <s> (repeatable, exactly one "
    "command each time) as optional arguments.")
CLI_USAGE_TASK_COMPLETE = "task-complete requires <repo_root> <task_id>: two arguments."
CLI_USAGE_TASK_FAIL = "task-fail requires <repo_root> <task_id>: two arguments."
CLI_USAGE_TASK_CANCEL = "task-cancel requires <repo_root> <task_id>: two arguments."
CLI_USAGE_EXIT_WAITING = "exit-waiting requires <repo_root> <task_id>: two arguments."
CLI_USAGE_TASK_RECORD_WORKFLOW_RUN = (
    "task-record-workflow-run requires <repo_root> <task_id> "
    "<run-id>: three arguments.")
CLI_USAGE_CHAIN_BLOCK_RECORD = (
    "chain-block-record requires <repo_root> <task_id> <block_id> "
    "<impl|impl-flash> [--ownership <s>]: four or six arguments.")
CLI_USAGE_CHAIN_BLOCK_RECORD_FLAG = (
    "chain-block-record accepts only --ownership <s> as an optional "
    "argument.")
CLI_USAGE_UNKNOWN_SUBCOMMAND = "Unknown subcommand %r."

# —— review-record / quota 生命周期薄壳 ——

CLI_TASK_MISSING_REVIEW = (
    "Task %s does not exist (no state.json under %s); "
    "cannot record the review")
CLI_VERDICT_NOT_IN_REVIEW_VERDICTS = (
    "%s: verdict %r is not in state.REVIEW_VERDICTS (%s)")
CLI_QUOTA_RESUME_AUTHORIZE_MAX_RESUMES = (
    "quota-resume-authorize: max_resumes must be an integer "
    ">= 0, got %r")

# —— v24-compile ——

CLI_V24_COMPILE_READ_ERROR = "v24-compile: cannot read DAG JSON %r: %s"
CLI_V24_COMPILE_PARSE_ERROR = "v24-compile: DAG JSON parse failed (%s): %s"
CLI_V24_COMPILE_TOP_NOT_OBJECT = (
    "v24-compile: DAG JSON top level must be a JSON object, "
    "got %s")
CLI_V24_COMPILE_NODES_NOT_ARRAY = "v24-compile: nodes must be an array, got %s"
CLI_V24_COMPILE_OWNERSHIP_REJECTED = "v24-compile: ownership stage planning rejected: %s"
CLI_V24_COMPILE_REJECTED = "v24-compile: %s"

# —— writer-* / v24-record-run 包装 ——

CLI_WRITER_ACQUIRE_REJECTED = "writer-acquire: %s"
CLI_WRITER_RELEASE_REJECTED = "writer-release: %s"
CLI_V24_RECORD_RUN_REJECTED = "v24-record-run: %s"

# —— workflow-model-select ——

CLI_WORKFLOW_MODEL_SELECT_PARAM_NOT_JSON = (
    "workflow-model-select: argument %r is neither an inline JSON "
    "array nor readable as a JSON file path: %s")
CLI_WORKFLOW_MODEL_SELECT_FILE_NOT_JSON = (
    "workflow-model-select: model manifest file %r is not valid "
    "JSON: %s")
CLI_WORKFLOW_MODEL_SELECT_NOT_ARRAY = (
    "workflow-model-select: model manifest must be a JSON array "
    "(a set of model id strings); top level of %r is %s")
CLI_WORKFLOW_MODEL_SELECT_TASK_MISSING = (
    "workflow-model-select: task %s does not exist (no "
    "state.json under %s); cannot consume the task pin")
CLI_WORKFLOW_MODEL_SELECT_TASK_LEGACY = (
    "workflow-model-select: task %s is a v2.3 legacy task; "
    "cannot consume the task pin: %s")
CLI_WORKFLOW_MODEL_SELECT_PIN_DRIFT = (
    "workflow-model-select: the worker_model pin of task %s has "
    "an invalid shape (ledger drift: %r)"
    " — the task pin is void; re-run the launch interview for "
    "authorization")
CLI_WORKFLOW_MODEL_SELECT_PIN_INVALID = (
    "workflow-model-select: the worker_model "
    "pin of task %s has an invalid shape — the task pin is void; "
    "re-run the launch interview for authorization"
    " (%s)")
CLI_WORKFLOW_MODEL_SELECT_PIN_NOT_CONFIGURED = (
    "workflow-model-select: the worker_model "
    "pin of task %s, %r, is not in this run's configured set "
    "(%d models in total)"
    " — the task pin is void; re-run the launch interview for "
    "authorization; never fall back to automatic selection, "
    "never switch models silently")
CLI_WORKFLOW_MODEL_SELECT_MODEL_PIN_MISMATCH = (
    "workflow-model-select: --model %r does not match the "
    "worker_model pin of task %s, %r"
    " — for pinned tasks the explicit --model value must equal "
    "the pin"
    " (a plain --model must not bypass the task pin); to change "
    "the authorization, re-authorize through the interactive "
    "interview and update the task pin with worker-model-pin")
CLI_WORKFLOW_MODEL_SELECT_NO_PIN_NO_MODEL = (
    "workflow-model-select: task %s has no worker_model pin and "
    "no explicit --model value was given — task-level worker "
    "selection must be explicitly authorized through the launch "
    "interview (orchestration §6.0, question 2) and persisted "
    "with worker-model-pin; "
    "never select automatically, never treat a single candidate "
    "as implicit authorization")

# —— worker-model-pin / task-create / record-validation ——

CLI_WORKER_MODEL_PIN_REJECTED = "worker-model-pin: %s"
CLI_TASK_MISSING_WORKER_MODEL_PIN = (
    "Task %s does not exist (no state.json under %s); cannot "
    "write the worker model pin")
CLI_TASK_CREATE_GOAL_EMPTY = "task-create: goal must be a non-empty string, got %r"
CLI_TASK_CREATE_MODE_INVALID = "task-create: mode %r is not in the allowed values (%s)"
CLI_TASK_CREATE_ASSURANCE_INVALID = "task-create: assurance %r is not in the allowed values (%s)"
CLI_TASK_CREATE_DAG_READ_ERROR = "task-create: cannot read DAG JSON %r: %s"
CLI_TASK_CREATE_DAG_PARSE_ERROR = "task-create: DAG JSON parse failed (%s): %s"
CLI_TASK_CREATE_DAG_TOP_INVALID = (
    "task-create: DAG JSON top level must be a node array or a "
    "JSON object containing a nodes array; top level of %r is %s")
CLI_TASK_CREATE_DAG_ERRORS = "task-create: %s"
CLI_RECORD_VALIDATION_STATUS_INVALID = (
    "record-validation: status %r is not in the allowed values (%s)")
CLI_RECORD_VALIDATION_SUMMARY_EMPTY = (
    "record-validation: summary must be a non-empty string "
    "(omit for None)")
CLI_RECORD_VALIDATION_COMMANDS_EMPTY = (
    "record-validation: every item of commands must be a "
    "non-empty string"
    " (--commands takes exactly one command each time)")

# —— 终态薄壳包装与意外兜底 / 规范 run 注册 ——

CLI_TASK_REJECTED_WRAP = "%s: %s"
CLI_TASK_RECORD_WORKFLOW_RUN_RUN_ID_EMPTY = (
    "task-record-workflow-run: run-id must be a non-empty "
    "string, got %r")
CLI_CHAIN_BLOCK_RECORD_BLOCK_ID_EMPTY = (
    "chain-block-record: block_id must be a non-empty string, got %r")
CLI_CHAIN_BLOCK_RECORD_ROLE_INVALID = (
    "chain-block-record: role %r is not in the allowed values (%s)")
CLI_CHAIN_BLOCK_RECORD_OWNERSHIP_EMPTY = (
    "chain-block-record: ownership must be a non-empty string "
    "(omit the flag for None)")
CLI_UNEXPECTED_ERROR = "%s: %s"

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

# 保留说明：TASK_CREATE_ALREADY_EXISTS 仍被存续测试（test_cli_lifecycle /
# test_cli_error_classification）引用，按规格 §4 零引用才删的纪律保留；
# v3 创建入口 start_task 用 TASK_START_* 新常量。
TASK_CREATE_ALREADY_EXISTS = (
    "create_task: task %s already exists (state.json already on "
    "disk); refusing to recreate (an existing ledger is never "
    "overwritten)")

# —— v3 启动（start_task） ——

TASK_START_ALREADY_EXISTS = (
    "start_task: task %s already exists (state.json already on "
    "disk); refusing to recreate (an existing ledger is never "
    "overwritten)")
TASK_START_STATE_INVALID = (
    "start_task: task state is invalid; refusing to persist: %s")
TASK_START_OPTIONS_TYPE = "start_task: options must be a dict, got %s"
TASK_START_WORKER_MODEL_REQUIRED = (
    "start_task: options must include a \"worker_model\" key "
    "(required)")

# —— 实施 run 记账（record_launch） ——

TASK_LAUNCH_RUN_ID_EMPTY = (
    "record_launch: run_id must be a non-empty string, got %r")
TASK_LAUNCH_KIND_INVALID = (
    "record_launch: kind %r is not in the allowed values (%s)")
TASK_LAUNCH_RESUMED_FROM_INVALID = (
    "record_launch: resumed_from must be None or a non-empty "
    "string, got %r")
TASK_LAUNCH_GUARD_CONFLICT = (
    "record_launch: this repository's writer guard is currently "
    "held by another task "
    "(task_id=%r, workflow_run_id=%r); task %s must not launch")

# —— 任务级验证 / 审查 ——

TASK_REVIEW_NO_VALIDATION = (
    "record_review: task %s has no validation record yet; "
    "refusing to record the review "
    "(validate before review; run record_validation first)")
TASK_RECORD_VALIDATION_STATUS_INVALID = (
    "record_validation: status %r is not in the allowed values (%s)")
TASK_RECORD_VALIDATION_SUMMARY_INVALID = (
    "record_validation: summary must be a non-empty string or "
    "None, got %r")
TASK_RECORD_VALIDATION_COMMANDS_TYPE = (
    "record_validation: commands must be an array of strings or "
    "None, "
    "got %s")
TASK_RECORD_VALIDATION_COMMAND_ITEM_EMPTY = (
    "record_validation: every item of commands must be a "
    "non-empty string")

# —— 终审顺序闸与修复轮上限（v3） ——

TASK_REVIEW_MAX_FIX_ROUNDS_INVALID = (
    "record_review: max_fix_rounds must be an integer >= 0 "
    "(booleans are not integers), got %r")
TASK_REVIEW_FIX_ROUND_CAP = (
    "record_review: the fix-round cap is reached (fix_rounds=%d "
    ">= max_fix_rounds=%d); return to the analysis phase instead "
    "of recording another fix-first verdict")
TASK_REVIEW_STALE_AFTER_LAUNCH = (
    "record_review: an implementation run was launched after the "
    "last validation "
    "(last workflow_run recorded_at=%s > validation.recorded_at=%s)"
    "; task %s must finish all implementation runs and re-validate "
    "before the review")
TASK_RECORD_REVIEW_REVIEWER_EMPTY = (
    "record_review: reviewer must be a non-empty string, got %r")
TASK_RECORD_REVIEW_VERDICT_INVALID = (
    "record_review: verdict %r is not in the allowed values (%s)")
TASK_RECORD_REVIEW_FINDINGS_INVALID = (
    "record_review: findings must be a non-empty string or None, "
    "got %r")

# —— 状态推进（set_status；终态只能经 complete / fail / cancel） ——

TASK_SET_STATUS_INVALID = "set_status: status %r is not in the allowed values (%s)"

# —— v3 唤醒武装 / 唤醒恢复记账 ——

# 保留说明：TASK_DECISION_EXHAUSTED / TASK_DECISION_BUDGET_EXHAUSTED
# 仍被存续测试（test_cli_v24）引用，按规格 §4 零引用才删的纪律保留；
# v2 决策原语已随本块退役，v3 后续块重写消费方时再行退役。
TASK_DECISION_EXHAUSTED = "Quota observation is %s; keep waiting"
TASK_DECISION_BUDGET_EXHAUSTED = (
    "Automatic resume budget is exhausted (resume_count=%d >= "
    "max_resumes=%d); the task moves to waiting_user for the "
    "user to handle")
TASK_ARM_ID_EMPTY = (
    "arm_wake: automation_id must be a non-empty string, got %r")
TASK_ARM_WAKE_AT_EMPTY = (
    "arm_wake: wake_at must be a non-empty string, got %r")
TASK_ARM_MODE_INVALID = (
    "arm_wake: task %s has resume.mode=%r; arming a wake requires "
    "resume.mode \"auto\"")
TASK_WAKE_MODE_INVALID = (
    "record_wake_resumed: task %s has resume.mode=%r; recording a "
    "wake resume requires resume.mode \"auto\"")
TASK_WAKE_BUDGET_EXHAUSTED = (
    "record_wake_resumed: the resume budget of task %s is "
    "exhausted (resume.count=%d >= resume.max=%d); move the task "
    "to waiting_user for the user to handle")

# —— worker 模型 pin（v2 面已退役）/ 终态收尾 ——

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

# —— 校验（validate_state 及其子校验器） ——

STATE_ENUM_ERROR = "%s %r is not in the allowed values (%s)"
STATE_STR_LIST_NOT_ARRAY = "%s must be an array"
STATE_STR_LIST_ITEM_EMPTY = "%s[%d] must be a non-empty string"
STATE_REPOSITORY_NOT_OBJECT = "repository must be a JSON object"
STATE_REPOSITORY_ROOT_EMPTY = "repository.root must be a non-empty string"
STATE_BLOCKS_NOT_ARRAY = "blocks must be an array"
STATE_VALIDATION_NOT_OBJECT = "validation must be a JSON object"
STATE_VALIDATION_FIELD_INVALID = "validation.%s must be a non-empty string or null"
STATE_VALIDATION_KEYS_MISMATCH = (
    "validation must contain exactly the keys (%s)")
STATE_REVIEW_NOT_OBJECT = "review must be a JSON object"
STATE_REVIEW_FIELD_INVALID = "review.%s must be a non-empty string or null"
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
STATE_RESUME_AUTOMATION_FIELD_INVALID = (
    "resume.%s must be a non-empty string or null")
STATE_WORKER_MODEL_INVALID = (
    "worker_model must be a non-empty provider-qualified model id"
    " (no whitespace, must contain '/')")
STATE_REVIEW_ROUND_INVALID = (
    "review.round must be an integer >= 0 or null (booleans are "
    "not integers)")
STATE_AUTO_APPROVE_INVALID = (
    "auto_approve_workflow must be a boolean (true or false)")
STATE_NOT_OBJECT = "state must be a JSON object"
STATE_MISSING_REQUIRED_KEY = "Missing required top-level key %s"
STATE_TASK_ID_EMPTY = "task_id must be a non-empty string"
STATE_TASK_ID_FORMAT = (
    "task_id %r does not match format ^[A-Za-z0-9][A-Za-z0-9-]*$"
    " (must start with an alphanumeric and contain only "
    "alphanumerics and hyphens)")
STATE_GOAL_EMPTY = "goal must be a non-empty string"

# —— v3 顶层新增键（blocks / assure / final_review / fix_rounds /
#    workflow_runs） ——

STATE_FINAL_REVIEW_INVALID = (
    "final_review must be a boolean (true or false)")
STATE_FIX_ROUNDS_INVALID = (
    "fix_rounds must be an integer >= 0 (booleans are not integers)")
STATE_ASSURE_STRICT_FINAL_REVIEW_REQUIRED = (
    "assure \"strict\" requires final_review=True (strict "
    "assurance mandates the final review)")
STATE_WORKFLOW_RUNS_NOT_ARRAY = "workflow_runs must be an array"
STATE_WORKFLOW_RUNS_ENTRY_INVALID = (
    "workflow_runs[%d] must be a JSON object")
STATE_WORKFLOW_RUNS_ENTRY_KEYS = (
    "workflow_runs[%d] must contain exactly the keys (%s)")
STATE_WORKFLOW_RUNS_FIELD_EMPTY = (
    "workflow_runs[%d].%s must be a non-empty string")
STATE_WORKFLOW_RUNS_FIELD_NULLABLE = (
    "workflow_runs[%d].%s must be a non-empty string or null")

# —— 状态迁移门 ——

STATE_TRANSITION_NO_TARGETS = (
    "none (terminal states accept no transitions)")
STATE_TRANSITION_DISALLOWED = (
    "status transition refused: %r → %r is not allowed "
    "(allowed targets of %s: %s; "
    "see TASK_TRANSITIONS for the full transition table)")

# —— per-task 状态事务（结构性拒绝——分类锚见
#     STRUCTURAL_STATE_ERROR_PREFIXES，两处必须逐字同步） ——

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
    "to commit (P1-9: directory and content task ids must agree)")
STATE_TX_MUTATE_RETURN_INVALID = (
    "update_task_state: mutate must return the complete state "
    "dict, got %s")
STATE_SAVE_DIR_ID_MISMATCH = (
    "save_state: directory task_id %r does not match "
    "state.task_id %r "
    "(P1-9: directory and content task ids must agree; to "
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

# —— 发现（corrupt / orphaned 桶 reason） ——

STATE_DISCOVER_CORRUPT = "state.json is corrupt: %s"
STATE_DISCOVER_UNREADABLE = "state.json is unreadable: %s"
STATE_DISCOVER_NO_STATE = "no state.json"
STATE_DISCOVER_UNKNOWN_STATUS = "unknown status: %s"

# ============================================================
# —— runtime/writer_guard.py：结构校验消息 ——
# ============================================================

WRITER_GUARD_TASK_ID_INVALID = (
    "writer_guard: task_id must be a non-empty string (supplied "
    "by the caller), got %r")
WRITER_GUARD_RUN_ID_INVALID = (
    "writer_guard: workflow_run_id must be None or a non-empty "
    "string, got %r")


# ============================================================
# —— v2.7.0 W1/W2：唤醒载体四级降级 + 免确认面单源常量 ——
# ============================================================

# carrier 三子命令 USAGE 段（CLI_USAGE 主串缀尾，cli.py USAGE 直读单源）
CLI_USAGE_CARRIER_EXTENSION = (
    " | os-carrier-install <repo_root> <task_id> "
    "[--session <id>] [--interval <hours>] [--prompt <s>] | "
    "os-carrier-remove <repo_root> <task_id> | "
    "wake-carrier-probe <repo_root>")

CLI_USAGE_OS_CARRIER_INSTALL = (
    "os-carrier-install requires <repo_root> <task_id> [--session <id>] "
    "[--interval <hours>] [--prompt <s>]: two to eight arguments "
    "(flags come in pairs).")
CLI_USAGE_OS_CARRIER_INSTALL_FLAGS = (
    "os-carrier-install accepts only --session <id>, --interval <hours>, "
    "and --prompt <s> as optional arguments (each at most once).")
CLI_USAGE_OS_CARRIER_REMOVE = (
    "os-carrier-remove requires <repo_root> <task_id>: two arguments.")
CLI_USAGE_WAKE_CARRIER_PROBE = (
    "wake-carrier-probe requires exactly one argument: <repo_root>")
CLI_OS_CARRIER_TASK_ID_EMPTY = (
    "os-carrier: task_id must be a non-empty string, got %r")
CLI_OS_CARRIER_SESSION_EMPTY = (
    "os-carrier-install: --session must be a non-empty string, got %r")
CLI_OS_CARRIER_SESSION_MISSING = (
    "os-carrier-install: no session id available; pass --session <id> "
    "or ensure %s exists (written by the SessionStart hook)")
CLI_OS_CARRIER_INTERVAL_INVALID = (
    "os-carrier-install: interval hours must be an integer >= 1, "
    "got %r")
