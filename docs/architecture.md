# Architecture

GLM Conductor is a ZCode plugin with three parts: the **skill behind the `/glm-conductor` command** that tells the main session what to do, a **Python runtime** the main session drives through one CLI, and **three hooks** that turn two rules into deterministic checks. All state is local: files under `<repo>/.glm-conductor/`. There is no server, no daemon and no third-party dependency.

In this document, `conductor` stands for `python3 <plugin>/runtime/cli.py`.

## The lifecycle of one delivery

The main session drives these steps through the CLI; each step records exactly the facts listed.

| Step | Who | Command | Facts written |
|---|---|---|---|
| 1 start | main session, `conductor-scout` | `conductor start` | `state.json` with the frozen `policy`, `roles` and `resume` block; journal `task_started` |
| 2 compile | main session | `conductor compile` | a batch appended to `batches` (its blocks, the script path, `compiled_at`, `kind`); journal `batch_compiled` |
| 3 reserve | main session | `conductor reserve --batch <k>` | `reservation: "reserved"` on the batch and the repository write reservation; journal `batch_reserved` |
| 4 submit | host | `CreateWorkflow(path=<script>)` | refused by the host or the user → `conductor reserve --rejected` records `submit: "rejected"` and releases the reservation; never submitted → `reserve --release` releases the reservation and returns `submit` to `not_submitted`; outcome unknown → `reserve --unknown` keeps the reservation until verified |
| 5 launch | main session | `conductor launch <run_id> --batch <k>` | the run bound to the batch with `submit: "accepted"` and an initial run fact (`state: "running"`, source `agent_attested`); journal `run_bound` |
| 6 result | main session | `conductor result --state <s> --source <src>` | the run's state, `stop_reason`, evidence source and per-block `status`/`gate`; journal `run_recorded` |
| 7 validate | main session | `conductor validate passed\|failed` | the acceptance record with the observed delivery identity, checks and evidence; journal `validation_recorded` |
| 8 review | `glm-reviewer`, once | `conductor review <verdict>` | the review record with the delivery identity it reviewed; journal `review_recorded` |
| 9 finish | Stop guard or main session | `conductor finish`, or automatic completion | `status: "completed"`, reservation released; journal `task_finished` |

Conductor owns this semantic loop. ZCode owns execution: workflow runs, subagents, scheduling. Conductor never mirrors the host's execution state — it records what the main session observed, with an evidence level.

## Evidence levels

Every run fact carries `source`:

- `host_observed` — the main session read the state from a host tool (`GetWorkflowRun`, `ListWorkflowRuns`, the completion notification's terminal state);
- `workflow_reported` — the workflow returned a structured result;
- `agent_attested` — the main session's own registration;
- `unknown` — there is no fact at all. Nothing is presumed: a run recorded as `state: "unknown"` never passes the guard, and a `stopped` run must carry its real stop reason (`user`, `model`, `provider`, `interrupted`, `superseded`).

Run states are the host's vocabulary: `running`, `completed`, `errored`, `stopped`, `unknown`. Block results have two layers: `status` (`complete`, `partial`, `blocked`, `failed`, `skipped_dependency`) and `gate` (`passed`, `failed`, `error`, `not_applicable`).

## Layout

```
plugins/glm-conductor/
  skills/conductor/            SKILL.md, references/contracts.md, references/runbook.md
  commands/glm-conductor.md    /glm-conductor, the single entry
  agents/                      glm-reviewer, conductor-scout
  hooks/hooks.json             SessionStart, Stop, PermissionRequest
  hooks/stop_gate.py           completion guard
  hooks/session_start.py       resume context at session start
  hooks/permission_request_workflow.py   tiered approval for CreateWorkflow
  runtime/cli.py               the thirteen verbs
  runtime/...                  the modules below
  .zcode-plugin/plugin.json
```

## Runtime modules

| Module | Responsibility |
|---|---|
| `cli.py` | Thirteen verbs: argument parsing, one JSON line, exit codes 0 / 2 / 1 |
| `config.py` | `DEFAULTS`, the single source of defaults; merges user, project and task parameters with a sources table; `ConfigError` on any invalid file; the trust list (`trusted_workspaces`, user-level) |
| `delivery.py` | One shared read-only Git observation: the delivery identity as Git-native facts, compared by list equality |
| `state.py` | The task schema (fifteen keys), the five states, `update_task_state`: a single-lock read-modify-write transaction |
| `task.py` | Lifecycle operations on top of `state.py`: start, batch compile, reserve/release/submit-marks, run binding, result facts, validate, review, wake, finish |
| `completion.py` | The completion decision of the Stop guard, `evaluate(repo_root, task_id)`, shared with `conductor finish <task> complete` |
| `writer_guard.py` | One write reservation per repository |
| `recovery.py` | The recovery summary, the eleven-value `next_action` and the session-start resume context |
| `resume.py` | Pure functions of the resume carrier: wake planning with peak-hour skipping, the wake line with its carrier id, the pre-task timer plan, the registration command, the re-arm decision |
| `continuity.py` | The continuity verdict - armed, unarmed, waived, off or not applicable - with the plan helper, the pre-task timer record and the probe deadline; `WORK_ACTIONS` names the wakes that count |
| `timer_probe.py` | Process liveness of a resume timer: reads the process table once (Windows CIM, Linux `/proc`, macOS `ps`) and looks for the carrier id in the command lines |
| `ownership.py` | Path-scope matching; `scope_report` sorts the observed facts into `in_scope` / `out_of_scope` / `pre_existing` |
| `work_unit.py`, `dependency.py` | Block shape and DAG validation |
| `durable_io.py` | Atomic writes and exclusive locks |
| `journal.py` | Append-only `events.jsonl` with a closed vocabulary of thirteen events |
| `messages.py` | Every English message string |
| `workflow/compiler.py` | Block list to deterministic workflow script |
| `workflow/persona.py` | The worker persona and the ask text |
| `quota/` | Quota window observation: `{status, remaining_percent, reset_at}` |

## Task state

`.glm-conductor/tasks/<task_id>/state.json` has exactly fifteen top-level keys. A ledger written by 3.1 or earlier has no `schema` key: it is shown read-only as `needs_migration`, every write refuses it, and nothing is upgraded automatically.

| Key | Content |
|---|---|
| `schema` | always `3` |
| `task_id`, `goal` | identity |
| `repository` | `{root, branch, start_head, dirty_at_start, worktree}` — the real baseline recorded at start; `dirty_at_start` lists the changes that already existed, so the task is not blamed for them; `worktree` is `null` unless the delivery is isolated in a Git worktree (`{path, branch}`, and `root` then points at that worktree) |
| `policy` | the effective configuration and budgets frozen at start, each value with its source (`default`, `user`, `project`, `task`) |
| `roles` | per role: requested model, effective model, and where the effective one came from |
| `blocks` | the static block list, the same shape as the block file |
| `status` | `active`, `waiting_user`, `completed`, `cancelled`, `failed` |
| `fix_rounds` | fix rounds consumed so far |
| `batches[]` | one record per delivery, see below |
| `delivery` | the latest observed delivery identity (Git fact list) or `null` |
| `validation` | `{status, delivery, checks, evidence, batches, summary, recorded_at}` — acceptance bound to Git facts |
| `review` | `{reviewer, verdict, delivery, findings, round, dispatch, recorded_at}` — bound the same way |
| `cancel` | `null` or `{requested_at, confirmed_at}`: a cancellation waits for the user's confirmation |
| `resume` | `{mode, max, count, carrier_id, wake_at, armed_at, wake_state}` |

A batch record has `batch` (a local ordinal, monotonic, never reused), `kind` (`implement` or `fix`), `blocks`, `script` (the compiled workflow script's absolute path), `script_sha256` (the SHA-256 of that file when the batch was registered, `null` when it could not be read; ledgers from earlier versions omit the key), `compiled_at`, `depends_on_batches` (cross-batch success dependencies), `reservation` (`none`, `reserved`, `released`), `submit` (`not_submitted`, `accepted`, `rejected`, `unknown`) and `run` — `{run_id, bound_at, state, stop_reason, source, observed_at, blocks}`. Invariants: at most one reserved batch per task; one `run_id` binds to one batch (a repeated registration is idempotent, binding it elsewhere is refused).

`active` and `waiting_user` lead to each other and to any terminal state; a terminal state never reopens. Every write goes through `state.update_task_state`: take the task's exclusive lock, re-read the file strictly (a corrupt or incomplete file is never used as a base), apply the change, validate, replace atomically. Slow observations such as git happen outside the lock. Journal events are appended after the commit, so state and journal agree in normal operation but are not atomic together. The repository write reservation is the one exception: `reserve` confirms it inside the transaction that records `reserved`, and it is released inside the transaction that gives up the last reserved batch, so two processes on one task cannot clear a reservation the other has just taken - the repository root is resolved before the lock, and only the reservation record is touched under it.

## Delivery identity

`delivery.observe(repo_root, base_head)` is one read-only Git observation shared by acceptance, the final review and the completion guard. It produces Git-native facts — object ids, modes, paths, status codes — never a hash over file bytes. Four layers:

- `committed`: start HEAD → current HEAD;
- `index`: HEAD → staged entries;
- `worktree`: index → working tree;
- `untracked`: non-ignored untracked files (worktree side only).

One record per path per layer with status, `orig_path` for renames and copies, and both sides' mode and object id. The identity is `head + branch + facts`, compared by list equality: any Git-visible change — a commit, a mode flip, a rename — changes it. `git hash-object` runs without `-w`; nothing is written to the object store. Unsupported Git states (unmerged entries, unreadable submodules) raise `DeliveryError` instead of being ignored.

`ownership.scope_report` sorts the observed facts into three buckets: `in_scope` (inside the blocks' ownership union), `out_of_scope` (blocks the guard), and `pre_existing` (identical to the `dirty_at_start` baseline recorded when the task started, exempt). A path under `.glm-conductor/` is in none of the three buckets, whichever side of a rename it is on. On Windows the scope patterns match case-insensitively.

## Journal

`events.jsonl` accepts exactly thirteen events: `task_started`, `batch_compiled`, `batch_reserved`, `run_bound`, `run_recorded`, `validation_recorded`, `review_recorded`, `wake_armed`, `wake_resumed`, `wake_patrol`, `waiting_user`, `cancel_requested`, `task_finished` (with `outcome`). Anything else is rejected before any I/O.

## Hooks

| Event | Script | Role |
|---|---|---|
| `Stop` | `stop_gate.py` | Completion guard: block the turn or complete the task |
| `SessionStart` | `session_start.py` | Injects the recovery context for unfinished tasks |
| `PermissionRequest` (`CreateWorkflow`) | `permission_request_workflow.py` | Applies the `auto_approve_workflow` tier when the host raises a confirmation card |

The hooks fail open: a hook that cannot evaluate passes the turn and says so on stderr (`ENFORCEMENT DEGRADED`).

## Completion guard

For every task with `status == "active"`, in this order; the first failure blocks the turn with one reason:

1. **Write reservation.** Held by another task: block. The task still holds live reserved batches but nobody holds the reservation: block.
2. **Cancellation.** A cancellation was requested and not confirmed while batches are still out (in flight, unsubmitted, or unknown outcome): block until the user confirms.
3. **No-state-fact runs.** A run recorded as `unknown`: block — without evidence nothing is presumed finished.
4. **In flight: pass without completing.** A batch whose run has no terminal state yet means the workflow is still running; the turn ends and the host wakes the session with the completion notification.
5. **Submission facts.** A reserved batch that was never submitted, or one whose `submit` is `unknown`: block — verify first, do not re-dispatch.
6. **Ownership.** Every fact outside `pre_existing` must fall in the `in_scope` bucket; any `out_of_scope` path blocks.
7. **No run.** No batch carries a run: block — implementation must go through a workflow.
8. **Acceptance.** `validation.status == "passed"`, every run-carrying batch is covered by `validation.batches`, and the delivery identity observed now equals the one recorded: otherwise block (`stale`).
9. **Final review.** When `policy.final_review` is on: a `ship` verdict over the same delivery identity passes; a fresh `pending` whose dispatch is alive passes without completing (the reviewer is still running); an interrupted `pending`, `fix-first` or `rethink` blocks. An interrupted `pending` goes back in flight when `conductor review <task> <reviewer> pending --dispatch <agent id>` is recorded again.

Before a turn ends with work outstanding - step 4, or the pending review of step 9 - one more question for a task that resumes automatically: is its resume timer armed, and is the timer's process running? No, and a timer can be planned: block (`continuity`) with the command that arms it. No timer can be planned (`budget_exhausted`, `no_reset_at`, `reset_too_far`), or a question the gate cannot evaluate: the turn ends, and stderr says so. A manual task asks none of this: its turn ends with no timer note on stderr. The process is probed only while the hook's budget still fits the probe's timeout plus a one-second reserve; otherwise the guard judges by the ledger.

All pass: `task.complete` runs and the turn is allowed.

The decision lives in `runtime.completion.evaluate(repo_root, task_id)`. `hooks/stop_gate.py` is only the process shell (budget, stdin, stderr, fail-open), and `conductor finish <task> complete` calls the same function. Timestamps are used for display and diagnostics only — the decisions are derived from facts.

## The next step

`recovery.next_action(task_state)` derives one of exactly eleven values from the recorded facts, and `SessionStart`, `status`, `doctor` and `wake` all show it: `await_submit`, `verify_submit`, `running`, `unknown`, `await_accept`, `await_review`, `review_pending`, `review_verify`, `waiting_user`, `ready_to_finish`, `terminal`. Each value carries an actionable hint.

## Ordering rules in the task layer

- `record_validation` observes the delivery identity at record time and covers the run-carrying batches; the final review can only be recorded after all implementation.
- A verdict recorded on the same delivery as an earlier `fix-first` / `rethink` verdict is refused: without new implementation the same delivery is not reviewed again. Re-recording the same verdict stays idempotent.
- `fix-first` and `rethink` both increment `fix_rounds` — redoing the analysis is not free. Past `policy.max_fix_rounds` the verdict is **not** recorded: the task is parked in `waiting_user` first, and the record is refused; only an explicit user authorization (`conductor review ... --extra-round`) records that round and returns the task to `active` in the same transaction — no `wake --resume` needed afterwards. `pending` records that the reviewer was dispatched: it is not a verdict, never completes the task, and lets the guard pass the turn.
- A task in `waiting_user` (paused or parked) dispatches nothing: `conductor reserve` refuses it until it is resumed, and the permission hook does not approve its reserved scripts. A task that resumes automatically dispatches nothing without an armed timer either: `conductor reserve` refuses it and hands the timer over.
- `conductor finish fail|cancel` is refused while a batch's run is in flight or its submission outcome is unknown — verify the unknown outcome first.
- Terminal tasks are frozen: no run, validation, review or resume is recorded on them.

## Resume carrier

The host allows one automation per session for its whole lifetime, so a chain of scheduled wakes cannot work. The carrier is a background command, and it is armed by default: the skill starts one before it analyzes (`conductor wake --pre-task`); `conductor start` takes that timer over as the task's carrier (`wake.action` `adopted`) or plans a fresh one - `{"action": "background", "carrier_id", "delay_seconds", "wake_at", "command": "sleep N; echo '<wake line>'"}` - and the main session runs the command in the background and registers it with `conductor wake <task> --armed <carrier_id> --wake-at <iso>`. The registration checks that the carrier's process is running (`timer_probe.py`, `verify_carrier`). `reserve` and the completion guard ask the same question through `continuity.py`: an automatic-resume task with work outstanding and no armed timer dispatches nothing and ends no turn, unless the plugin itself cannot plan a timer.

The wake line is a full command: `conductor wake <task> --resume --carrier <id> --repo <path>`. It is recorded only for the carrier the task armed (`record_wake_fired`), and it counts against `max_resumes` only when it hands the main session work - a `next_action` in `continuity.WORK_ACTIONS`; a wake that finds a run in flight or the review pending is a `patrol` (journal `wake_patrol`) and costs nothing. Either way the answer carries the next timer as `rearm`. The pre-task timer's wake line names no task: `conductor wake --pre-task --carrier <id>` removes the record (`.glm-conductor/pre-task-timer.json`) and lists the unfinished tasks - until `conductor start` takes that timer over; from then on the same line is answered as the task's wake, booked like `--resume --carrier` and carrying the next timer as `rearm`. Without a carrier, `conductor wake <task> --resume` counts the same way on an active automatic task (`record_wake_resumed`); on a task in `waiting_user` it only moves the task back to `active` and never counts.

The limits: an application restart kills the process while the ledger still says `armed` - the completion guard checks the process at the end of the first turn and holds it until a new timer is armed - while a timer can still be planned; the session-start hook lists the task, and the main session re-arms from the read-only decision's `rearm`. A timer that fires while the task is in `waiting_user` finds no armed carrier and changes nothing. Peak hours: by default the timer never fires from Monday to Friday, 14:00 to 18:00 (UTC+8), when the provider counts usage twice. `plan_wake` moves a wake that would land inside a peak window to the end of that window plus the grace minutes; `skip_peak_hours`, `peak_days` and `peak_windows` configure it. A task in `waiting_user` is never armed.

## Workflow script

`workflow.compiler.compile_workflow(nodes, task_context)` is deterministic: the same input gives the same bytes. The script declares `NodeResult` (`node_id`, `status`, `gate`, `gate_attempts`, `changes`, `local_checks`, `reassessment`, `gaps`), embeds the worker persona, and per stage emits `phase("<labels>")`, one `agent` per block and a `Promise.all` of asks whose results are stored and passed to `report(result)`. A downstream block runs only when all its `depends_on` upstreams finished `complete` with the gate `passed` or `not_applicable`; otherwise its own result is `skipped_dependency` (gate `not_applicable`), propagated along the transitive dependencies, while unrelated branches run normally. Each gated block gets a bounded `for` loop around `world.run(cmd, args)` that hands a failed gate's output back to the same worker, up to the block's `max_attempts` capped by `policy.max_gate_attempts`; a gate whose `world.run` throws (spawn failure, timeout) yields `gate: "error"` and a `failed` block — never a fake success. The script ends with `artifact.markdown("report", ..., { primary: true })` and returns `{ nodes, gate_failures }`. A gate's command name must be a compile-time string literal in the script, so the compiler checks it: a plain executable, no shell, no shell metacharacters.

## Configuration and the permission hook

Merging: `DEFAULTS` ← user file ← project file ← the task's explicit `start` parameters, with a source recorded per key. The exceptions: `auto_approve_workflow` — the user level is the ceiling, a project file may only lower the tier on the order `off < conductor < path < all`, and an explicit user `off` always asks; the six authorization keys (`allow_real_execution`, `allow_downloads`, `allow_hpc_submit`, `git_commit`, `git_push`, `git_merge`) — the user level is the ceiling, a project file may only turn them off; `final_review` — the user level is the floor, a project file may only turn it on; `assure` — a project file may only raise it to `strict`; `trusted_workspaces` — read from the user file only, a project file carrying it is rejected as an unknown key. A file that exists but cannot be parsed, is not an object, carries an unknown key or an invalid value raises `ConfigError`, and the permission hook abstains for the same reason. A project value that asks for more is ignored and `conductor doctor` names the keys; the task's explicit `start` parameters are the user's own instruction and are not limited.

When the host raises a `CreateWorkflow` confirmation card, the `PermissionRequest` hook decides, in this order: invalid payload, event or tool → abstain; configuration via `runtime.config` (import failure → abstain with `ENFORCEMENT DEGRADED`); `mode == off` → abstain; `mode == all` → allow; `mode == path` → allow a script whose real path lies strictly inside the repository (neither `path` nor `all` consults the trust list or the ledger); `mode == conductor` (the default) → allow only in a workspace on the user-level trust list, only for an absolute path, and only when the script's real path equals the script recorded by a reserved batch of an unfinished task — one whose run is not in flight, whose submission outcome is not unknown, and whose task is not waiting for the user — in this repository's ledger, and the file's SHA-256 equals the digest the batch recorded. Everything else abstains, and the normal confirmation card is shown. The hook only ever outputs `allow` — never `deny` — is read-only, does no git, and finishes inside the 5000 ms hook budget. It is not a sandbox and not a replacement for the card: it only shortcuts the card the host would otherwise show.

## Host surface

Verified on ZCode 4.2.1: dynamic workflows (`CreateWorkflow` by `path`, `report`, `artifact`, `world.run` with a literal command name, workflow states queryable and stoppable, and the automatic resume of a workflow after a usage cap), background commands that wake an idle session when they exit, the `Stop`, `SessionStart` and `PermissionRequest` hooks, "always allow in this session" silencing the hook for the rest of the session, no per-dispatch model parameter for agent dispatches (the task card reads the model resolution in this order: a same-name agent file in the workspace `.zcode/agents/` directory, which on bare-name dispatch replaces the plugin's same-name agent, then the host agent-settings override, then the plugin agent's frontmatter, then the session model — a pinned `model` requires a reasoning level; when a host override and a workspace copy coexist, which one wins was not verified on a real host, and the task card reports the one it can see), and `max_concurrency` not being passed by default. The command line of a background command is visible in the Windows process table (`Win32_Process.CommandLine`; one probe took about 0.4 s with about 450 processes; seen live on 2026-12-20). On Linux and macOS the probe reads `/proc` and `ps`; that was not exercised on a live host.

The workflow tools are not guaranteed to be in a session. On a host whose `dynamicWorkflowMode` is `onDemand`, the host registers them only when the user sends a message that starts with `/workflow`, and a ZCode Source Server (WSL, SSH) reads that key from its own settings file alone. The skill therefore looks for `CreateWorkflow` before it analyzes and again before it dispatches. When the tools are missing, an active task is parked in `waiting_user` first; on an on-demand host the user then gets one line to send - `/workflow /glm-conductor <request>` - and on a host with workflows disabled the reply names the setting instead, because no line would help. Seen in a live Source Server session on 2026-12-20: the session without the tools, the host's note, and a plugin reply that asked for a message starting with `/workflow`. Read in the host's 4.2.1 code: the registration of the tools before the main session reads that message, and the text after `/workflow` carried verbatim into the host's own prompt. Not verified on a live host: that the main session then routes the request through the skill - the text the host writes for that message asks for a hand-written workflow script, and the plugin's rule to the contrary is in play only when the skill is loaded - and setting the key on a server. The plugin never activates workflows itself and never changes a host setting.

## Scale

The runtime and hooks are about fifteen thousand lines of Python. The prompt surface is one skill and its size is bounded by `tests/test_prompt_surface.py`; the agents are `glm-reviewer` and `conductor-scout`. The suite under `tests/` covers every module, the hooks as real processes, and the published files as contracts.
