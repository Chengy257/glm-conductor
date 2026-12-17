# Architecture

GLM Conductor 3.0 is a ZCode plugin with three parts: a **skill and two commands** that tell the main session what to do, a **Python runtime** the main session drives through one CLI, and **three hooks** that turn two rules into deterministic checks. All state is local: files under `<repo>/.glm-conductor/`. There is no server, no daemon and no third-party dependency.

## The loop

| Step | Who | Command |
|---|---|---|
| 1 analyze | main session, `conductor-scout` | reads the code; the scout for wide read-only investigation |
| 2 decide | main session | writes the block specs and the block list, `conductor start` |
| 3 implement | Flash workflow | `conductor compile`, `CreateWorkflow(path)`, `conductor launch` |
| 4 accept | main session | reads the diff, re-runs the verification, `conductor validate` |
| 5 review | `glm-reviewer` | one final review, `conductor review` |
| 6 close | Stop guard | `conductor finish`, or automatic completion |

Conductor owns this semantic loop. ZCode owns execution: workflow runs, subagents, scheduling. Conductor never mirrors the host's execution state. In this document, `conductor` stands for `python3 <plugin>/runtime/cli.py`.

## Layout

```
plugins/glm-conductor/
  skills/conductor/            SKILL.md, references/contracts.md, references/runbook.md
  commands/run.md, status.md   /glm-conductor:run, /glm-conductor:status
  agents/                      glm-reviewer, conductor-scout
  hooks/hooks.json             SessionStart, Stop, PermissionRequest
  hooks/stop_gate.py           completion guard
  hooks/session_start.py       resume context at session start
  hooks/permission_request_workflow.py   confirmation-free CreateWorkflow
  runtime/cli.py               the ten commands
  runtime/...                  the modules below
  .zcode-plugin/plugin.json
```

## Runtime modules

| Module | Responsibility |
|---|---|---|
| `cli.py` | Ten commands: argument parsing, one JSON line, exit codes 0 / 2 / 1 |
| `config.py` | `DEFAULTS`, the single source of defaults; merges user and project files; validation |
| `resume.py` | Pure functions of the resume carrier: wake planning with peak-hour skipping, the wake line, the re-arm decision |
| `state.py` | The task schema, the five states, `update_task_state`: a single-lock read-modify-write transaction |
| `task.py` | Lifecycle operations on top of `state.py`: start, launch, validate, review, wake, finish |
| `completion.py` | The completion decision of the Stop guard, `evaluate(repo_root, task_id)`, shared with `conductor finish <task> complete` |
| `journal.py` | Append-only `events.jsonl` with a closed vocabulary of eight events |
| `recovery.py` | Recovery summary and `next_action` for the session-start hook |
| `writer_guard.py` | One write reservation per repository |
| `change_id.py` | Identity of a change: baseline revision plus the content of the relevant files |
| `ownership.py` | Path-scope matching and compile-time stage planning |
| `work_unit.py`, `dependency.py` | Block shape and DAG validation |
| `durable_io.py` | Atomic writes and exclusive locks |
| `messages.py` | Every English message string |
| `workflow/compiler.py` | Block list to workflow script |
| `workflow/persona.py` | The worker persona and the ask text |
| `workflow/adapter.py` | Run-id association documents |
| `quota/` | Quota window observation: `{status, remaining_percent, reset_at}` |

## Task state

`.glm-conductor/tasks/<task_id>/state.json` has exactly thirteen top-level keys:

| Key | Content |
|---|---|
| `task_id`, `goal` | identity |
| `repository.root` | the repository the task writes to |
| `blocks` | the static block list, the same shape as the block file |
| `status` | `active`, `waiting_user`, `completed`, `cancelled`, `failed` |
| `assure`, `final_review` | `standard` or `strict` (`strict` requires `final_review`); whether a review is required |
| `fix_rounds` | fix rounds consumed so far |
| `workflow_runs[]` | `{run_id, kind, resumed_from, recorded_at}` per launch |
| `validation` | `{status, change_id, summary, commands, recorded_at}` |
| `review` | `{reviewer, verdict, change_id, findings, round}`; the verdict is `pending` while the reviewer runs, then `ship`, `fix-first` or `rethink` |
| `resume` | `{mode, max, count, carrier_id, wake_at, armed_at, wake_state}` |
| `worker_model` | the model the workflow runs on |

`active` and `waiting_user` lead to each other and to any terminal state; a terminal state never reopens. Every write goes through `state.update_task_state`: take the task's exclusive lock, re-read the file strictly (a corrupt or incomplete file is never used as a base), apply the change to the fresh state, validate, replace atomically. Slow observations such as git happen outside the lock. Journal events are appended after the commit, so state and journal agree in normal operation but are not atomic together.

## Journal

`events.jsonl` accepts exactly eight events: `task_started`, `workflow_started`, `validation_recorded`, `review_recorded`, `wake_armed`, `wake_resumed`, `waiting_user`, `task_finished` (with `outcome`). Anything else is rejected before any I/O.

## Hooks

| Event | Script | Role |
|---|---|---|
| `Stop` | `stop_gate.py` | Completion guard: block the turn or complete the task |
| `SessionStart` | `session_start.py` | Injects the recovery context for unfinished tasks |
| `PermissionRequest` (`CreateWorkflow`) | `permission_request_workflow.py` | Approves the submission according to `auto_approve_workflow` |

The hooks fail open: a hook that cannot evaluate passes the turn and says so on stderr (`ENFORCEMENT DEGRADED`).

## Stop guard

For every task with `status == "active"`, in this order; the first failure blocks the turn with one reason:

1. **Write reservation.** Held by another task: block. Runs were launched but nobody holds the reservation: block.
2. **In flight.** The last run is newer than the acceptance record: allow without completing, because the workflow is still running and the main session must be able to end its turn. Out-of-scope paths found here are only warned about.
3. **Ownership.** Every changed path must fall inside the union of the blocks' ownership.
4. **No run.** At least one workflow run must be recorded: a task whose implementation never went through a workflow is blocked.
5. **Acceptance.** `validation.status == "passed"` and its `change_id` equals the one computed now.
6. **Final review.** When `final_review` is on: `review.verdict == "ship"` with a fresh `change_id` passes; a fresh `pending` verdict is allowed through without completing the task, because the reviewer is still running.

All pass: `task.complete` runs and the turn is allowed.

The decision lives in `runtime.completion.evaluate(repo_root, task_id)`. `hooks/stop_gate.py` is only the process shell (budget, stdin, stderr, fail-open), and `conductor finish <task> complete` calls the same function.

## Ordering rules in the task layer

- `record_review` requires a validation record, and requires that no run was launched after it: the final review can only happen after all implementation.
- `fix-first` increments `fix_rounds`; a `fix-first` past `max_fix_rounds` is rejected and the task is parked in `waiting_user` for the user. `rethink` resets the counter. `pending` records that the reviewer was dispatched: it is not a verdict, never completes the task, and lets the guard pass the turn.
- Terminal tasks are frozen: no run, validation, review or resume is recorded on them.

## Resume carrier

The host allows one automation per session for its whole lifetime, so a chain of scheduled wakes cannot work. The carrier is a background command. `conductor start` returns `{"action": "background", "delay_seconds", "wake_at", "command": "sleep N; echo '<wake line>'"}`; the main session runs the command in the background and records the background task id with `conductor wake --armed`. A quota stop ends the turn; the host-side process keeps counting; its exit wakes the session. `wake <task>` decides from the task state and the budget; `--resume` counts and returns the next command. The limit: an application restart kills the process. The session-start hook then lists the task, and the main session re-arms from the read-only decision's `rearm`. A timer that fires while the task is in `waiting_user` leads to no resume: `wake` answers `waiting_user` and the main session replies with one line. One that fires during a turn that was not interrupted is answered `resume_candidate`; the main session replies with one line because nothing was interrupted. Peak hours: by default the timer never fires from Monday to Friday, 14:00 to 18:00 (UTC+8), when the provider counts usage twice. `plan_wake` moves a wake that would land inside a peak window to the end of that window plus the grace minutes; `skip_peak_hours`, `peak_days` and `peak_windows` configure it. A task in `waiting_user` is never armed.

## Workflow script

`workflow.compiler.compile_workflow(nodes, task_context)` is deterministic: the same input gives the same bytes. The script declares `NodeResult`, embeds the worker persona, and per stage emits `phase("<labels>")`, one `agent` per block and a `Promise.all` of asks whose results are stored and passed to `report(result)`. Each gated block then gets a bounded `for` loop around `world.run(cmd, args)` that hands a failed gate's output back to the same worker. The script ends with `artifact.markdown("report", ..., { primary: true })` and returns `{ nodes, gate_failures }`. A gate's command name must be a compile-time string literal in the script, so the compiler checks it: a plain executable, no shell, no shell metacharacters.

## Host surface

Verified on ZCode 4.2.1: dynamic workflows (`CreateWorkflow` by `path`, `report`, `artifact`, `world.run`, and the automatic resume of a workflow after a usage cap), background commands that wake an idle session when they exit, the `Stop`, `SessionStart` and `PermissionRequest` hooks, and the agent model override in the host settings, which takes precedence over an agent's frontmatter.

## Scale

The runtime and hooks are about eleven thousand lines of Python. The prompt surface is one skill and its size is bounded by `tests/test_prompt_surface.py`; the agents are `glm-reviewer` and `conductor-scout`. The suite under `tests/` covers every module, the hooks as real processes, and the published files as contracts.
