#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLM Conductor runtime 用户可见消息常量（v2.6.1 W3a 单源集中面）。

职责：
    CLI 面用户可见字符串的单一常量源：runtime/cli.py 的 USAGE 与全部
    用户可见消息（v3 P1-C：缺命令 / 未知命令 / 用法错误 / 各命令参数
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

# USAGE 帮助块（v3 P1-C：10 个动词命令的调用形态；未知命令 / 无参数
# 时打到 stderr，stdout 恒为单行 JSON 错误对象）
CLI_USAGE = (
    "Usage: python3 plugins/glm-conductor/runtime/cli.py "
    "<command> [args] [--repo <path>]\n"
    "  start <task_id> <goal> --blocks <blocks.json>"
    " [--assure standard|strict] [--no-review] [--model <id>]"
    " [--models <path>] [--max-resumes N] [--no-resume]"
    " [--repo <path>]\n"
    "  compile <blocks.json> --task <task_id> [--out <path>]"
    " [--repo <path>]\n"
    "  launch <task_id> <run_id> [--kind implement|fix]"
    " [--resumed-from <run_id>] [--repo <path>]\n"
    "  validate <task_id> <passed|failed> [--summary <s>]"
    " [--commands <c>]... [--repo <path>]\n"
    "  review <task_id> <reviewer> <verdict> [--findings <s>]"
    " [--repo <path>]\n"
    "  finish <task_id> <complete|fail|cancel> [--note <s>]"
    " [--repo <path>]"
    " (complete succeeds only when every completion check passes)\n"
    "  status [<task_id>] [--repo <path>]\n"
    "  wake <task_id> [--resume | --wait |"
    " --armed <carrier_id> --wake-at <iso>] [--repo <path>]\n"
    "  config <get|set|list> [args] [--user] [--repo <path>]\n"
    "  doctor [--repo <path>]")

# —— 用法 / 命令级错误（_dispatch；stdout 恒为单行 JSON 错误对象）——

CLI_USAGE_MISSING_COMMAND = "Missing command."
CLI_USAGE_UNKNOWN_COMMAND = "Unknown command %r."
CLI_USAGE_FLAG_MISSING_VALUE = "%s: flag %r is missing a value."
CLI_USAGE_FLAG_ONCE = "%s: flag %r may be given at most once."
CLI_USAGE_UNKNOWN_FLAG = "%s: unknown flag %r."

CLI_USAGE_START = (
    "start requires <task_id> <goal> --blocks <blocks.json>"
    " and accepts only --assure <standard|strict>, --no-review,"
    " --model <id>, --models <path>, --max-resumes <N>,"
    " --no-resume, and --repo <path> as optional arguments"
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

CLI_USAGE_COMPILE = (
    "compile requires <blocks.json> --task <task_id>"
    " and accepts only --out <path> and --repo <path> as optional"
    " arguments.")
CLI_USAGE_COMPILE_TASK_REQUIRED = "compile: --task <task_id> is required."
CLI_COMPILE_REJECTED = "compile: %s"
CLI_COMPILE_BLOCKS_EMPTY = "compile: the blocks file contains no nodes."

CLI_USAGE_LAUNCH = (
    "launch requires <task_id> <run_id>"
    " and accepts only --kind <implement|fix>,"
    " --resumed-from <run_id>, and --repo <path> as optional"
    " arguments.")
CLI_USAGE_VALIDATE = (
    "validate requires <task_id> <passed|failed>"
    " and accepts only --summary <s> (at most once),"
    " --commands <c> (repeatable, one command each time), and"
    " --repo <path> as optional arguments.")
CLI_USAGE_REVIEW = (
    "review requires <task_id> <reviewer> <verdict>"
    " and accepts only --findings <s> and --repo <path> as"
    " optional arguments."
    " verdict \"pending\" takes no --findings.")
CLI_REVIEW_PENDING_FINDINGS = (
    "review: verdict \"pending\" takes no --findings; record them"
    " later with the final verdict (ship / fix-first / rethink).")
CLI_USAGE_FINISH = (
    "finish requires <task_id> <complete|fail|cancel>"
    " and accepts only --note <s> and --repo <path> as optional"
    " arguments."
    " complete succeeds only when every completion check passes.")
CLI_FINISH_OUTCOME_INVALID = (
    "finish: outcome %r is not in the allowed values"
    " (complete, fail, cancel).")
CLI_FINISH_NOT_READY = "task is not ready to complete: %s"

CLI_USAGE_STATUS = (
    "status accepts at most one <task_id>"
    " and only --repo <path> as an optional argument.")
CLI_USAGE_WAKE = (
    "wake requires <task_id>"
    " and accepts only --resume, --wait,"
    " --armed <carrier_id>, --wake-at <iso>, and --repo <path>"
    " as optional arguments.")
CLI_WAKE_FLAGS_EXCLUSIVE = (
    "wake: --resume, --wait, and --armed <carrier_id> are"
    " mutually exclusive; give at most one.")
CLI_WAKE_ARMED_REQUIRES_WAKE_AT = (
    "wake: --armed <carrier_id> requires --wake-at <iso>.")
CLI_WAKE_AT_REQUIRES_ARMED = (
    "wake: --wake-at <iso> is only valid together with"
    " --armed <carrier_id>.")
CLI_WAKE_RESUME_TERMINAL = (
    "wake --resume: task %s is already in terminal state %r;"
    " a terminal task cannot resume.")

CLI_USAGE_CONFIG = (
    "config requires get|set|list as its first argument"
    " (get takes <key>, set takes <key> <value>, list takes"
    " none); --user targets the user-level config file,"
    " otherwise the project file"
    " <repo>/.glm-conductor/config.json.")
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

CLI_TASK_MISSING = (
    "Task %s does not exist (no state.json under %s).")

# —— 块文件读取（start 第 3 步与 compile 第 1 步共用）——

CLI_BLOCKS_FILE_READ_ERROR = "cannot read the blocks file %r: %s"
CLI_BLOCKS_FILE_PARSE_ERROR = (
    "cannot parse the blocks file %r as JSON: %s")
CLI_BLOCKS_FILE_SHAPE_INVALID = (
    "the blocks file must be a node array or a JSON object"
    " containing a nodes array; top level of %r is %s")
CLI_BLOCKS_FILE_INVALID = "invalid blocks file: %s"

# —— config set 的取值校验拒绝 ——

CLI_CONFIG_SET_INVALID = "config set: %s"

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

# 零 run 拦截（record_validation / record_review 共用；op = 入口名）：
# 任务还没有任何实施 run——实施必须交给工作流（compile、
# CreateWorkflow、launch），主会话不得自施验收 / 终审
TASK_NO_WORKFLOW_RUN = (
    "%s: task %s has no workflow run yet; implementation must be "
    "delegated to a workflow first (compile, CreateWorkflow, then "
    "`launch <task_id> <run_id>`)")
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

# —— 终审顺序闸与修复轮上限（v3；R1 §8 新增上限停泊口径） ——

TASK_REVIEW_MAX_FIX_ROUNDS_INVALID = (
    "record_review: max_fix_rounds must be an integer >= 0 "
    "(booleans are not integers), got %r")
# 锁内权威复核命中上限（预检与提交之间的并发改写路径，无法在锁内
# 停泊——消息不承诺停泊）
TASK_REVIEW_FIX_ROUND_CAP = (
    "record_review: the fix-round cap is reached (fix_rounds=%d "
    ">= max_fix_rounds=%d); return to the analysis phase instead "
    "of recording another fix-first verdict")
# 预检命中上限（常态路径）：不记录评审，任务停泊 waiting_user 后拒绝
TASK_REVIEW_FIX_ROUND_CAP_PARKED = (
    "record_review: fix round cap (%d) reached; the task is parked "
    "in waiting_user for the user")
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
# pending（终审进行中）只登记事实、不带发现：findings 归最终裁决
TASK_REVIEW_PENDING_FINDINGS_INVALID = (
    "record_review: a pending verdict records no findings; pass "
    "them later with the final verdict (ship / fix-first / rethink)")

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
STATE_RESUME_CARRIER_FIELD_INVALID = (
    "resume.%s must be a non-empty string or null")
STATE_WORKER_MODEL_INVALID = (
    "worker_model must be a non-empty provider-qualified model id"
    " (no whitespace, must contain '/')")
STATE_REVIEW_ROUND_INVALID = (
    "review.round must be an integer >= 0 or null (booleans are "
    "not integers)")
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
