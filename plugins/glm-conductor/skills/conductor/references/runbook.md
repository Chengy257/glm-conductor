# Runbook

## Where the CLI is

`<cli>` is `python3 <skill base>/../../runtime/cli.py`. When the skill base line is missing, the plugin cache lists the installed version under `~/.zcode/cli/plugins/cache/glm-conductor/glm-conductor/`; the CLI is `<version>/runtime/cli.py` beneath it. `<cli> doctor` confirms the interpreter, the hooks and the configuration.

## Resume

- **Why a background sleep**: the host allows one automation per session for its whole lifetime, so a chain of scheduled wakes cannot work. A background command is a host-side process: a quota stop ends your turn, the sleep keeps counting, and its exit wakes you with the wake line on stdout.
- **Arm**: whenever `wake.action` or `rearm.action` is `background`, run its `command` with Bash in background mode and record the returned background task id: `<cli> wake <task_id> --armed <id> --wake-at <wake_at>`. Arm before the work that may be interrupted.
- **Budget**: `max_resumes` (default 3) counts automatic resumes. A manual continue never counts. Past the budget no further timer is armed, and the next automatic resume parks the task in `waiting_user`; a continue the user asks for brings it back.
- **After completion**: a timer that was still running wakes the session once more; `wake` answers `noop`, so reply with one line.
- **No timer**: `reset_too_far` (the next reset is more than six hours away; a peak-window skip does not count against it, the sleep then simply runs longer) or `no_reset_at` (the quota window could not be read) means nothing was armed; the task resumes when the user returns.
- **Peak hours**: with `skip_peak_hours` on (the default), a wake that would fall inside a peak window (`peak_days`, `peak_windows`; by default Monday to Friday, 14:00 to 18:00, UTC+8, when the provider counts usage twice) waits until the window ends plus the grace minutes; the arm output then carries `skipped_peak: true`. A workflow that is already running when a peak window starts is not stopped.

## Wake turn

A background task exits with a line starting `[glm-conductor wake] task <task_id>`. Run `<cli> wake <task_id>`. On `noop`, reply with one line and do nothing else. On `resume_candidate`, check the task's last run with `GetWorkflowRun` before adding `--resume`:

| Last run of the task | What was interrupted | Action |
|---|---|---|
| the task is in `waiting_user` | nothing: the user has not answered yet | reply one line, no `--resume` |
| the task is active and `wake` answers `budget_exhausted` | the automatic budget is spent | `wake <task_id> --wait`, tell the user; their continue is `--resume` |
| none | your analysis or spec writing | `wake <task_id> --resume`, continue |
| `running` or `pending` | nothing: you are waiting for its notification | reply one line, no `--resume` |
| paused by a usage cap | nothing: the host resumes the workflow by itself after the reset | reply one line, no `--resume`; never resume it before the reset |
| `completed`, acceptance not recorded or failed | your acceptance | `wake <task_id> --resume`, continue at [4] |
| `completed`, acceptance fresh, final review due | the final review step | `wake <task_id> --resume`, continue at [5] |
| `errored` | nothing yet: the script must be fixed | `wake <task_id> --resume`, fix the script, `AmendWorkflow` |
| any, and the wake line arrived in the middle of a turn that was not interrupted | nothing | do not run `--resume`; continue the turn |

After `--resume`, when the output's `rearm.action` is `background`, arm it as above and continue the task from repository facts. Never redo finished blocks.

## After an application restart

The sleep is gone. The session-start hook lists unfinished tasks with a `next_action`. For a task whose `resume.wake_state` is `armed`: when `wake_at` has passed and the last run has already reported, run `wake <task_id> --resume`; when the last run is still `running`, `pending` or paused by a usage cap, wait for it as in the wake-turn table; otherwise run `wake <task_id>` and arm from its `rearm`. A task in `waiting_user` gets no timer.

## Waiting for the user

`<cli> wake <task_id> --wait` moves an active task to `waiting_user`, the only state in which you may end a turn with work outstanding; when a timer is armed it also clears it and reports `wake.action: stop`, so stop that background task. `<cli> wake <task_id> --resume` moves the task back and never counts against the resume budget; it is the single continue entry for every assurance level.

## Commit timing

The acceptance and review records are bound to the repository state, including HEAD. Commit before `validate`, or after the task is complete. A commit in between makes the records stale, and the guard blocks the turn.

## Final review in flight

Record `<cli> review <task_id> <reviewer> pending` before you dispatch the reviewer: the guard then lets the turn end while the review runs. Record the verdict when it is back. A `pending` record never completes the task.

## What the Stop guard does

When you end a turn, the guard evaluates every `active` task: writer guard (another task holds the repository write reservation, or runs were launched without one), in-flight pass (the last run is newer than the acceptance record: allowed, the workflow is still running; out-of-scope paths are only warned about), ownership (a changed path outside the blocks), at least one workflow run recorded, acceptance (passed and still fresh), final review (`ship` and fresh when `final_review` is on; a `pending` review is allowed through without completing). All pass: the task is completed for you. Any failure: the turn is blocked with one reason; fix the cause and end the turn again.

Any change to an owned file after acceptance makes the record stale: accept again, and review again when the task has a final review. `ENFORCEMENT DEGRADED` on stderr means the guard could not evaluate: tell the user the guard is degraded and do not treat that turn as completion.

## Workflow trouble

| Symptom | Action |
|---|---|
| Run `errored` (the script failed) | Edit the script file, `AmendWorkflow` with `path`; finished blocks are reused |
| Run `stopped` with reason `provider` or `interrupted` | `ResumeWorkflowRun`; with reason `user`, ask before resuming |
| Blocks came back `partial` or `blocked`, or `gate_failures` is not empty | Read the report card, refine the specs, submit a new workflow |
| A block left no result because the run died | The notification carries every reported result; treat unreported blocks as not done |
| `status` shows a write reservation held by a task that no longer exists | Confirm no workflow is running, then delete `<repo>/.glm-conductor/writer_guard.json` |

## Confirmation-free workflow submission

`<cli> config get auto_approve_workflow`: `all` (default) approves path, inline and saved submissions; `path` approves in-repository script files only; `off` makes the host ask every time. Change it with `<cli> config set auto_approve_workflow <value>`; add `--user` for the user-level file. Hooks run from the installed plugin cache, so a change takes effect in a new session after the cache is refreshed. A confirmation card that still appears means the hook in this session predates the change.

## Worker model

The default is `account:bigmodel-individual-coding-plan/GLM-5.3-Flash` at the `max` reasoning level (`<cli> config get worker_model`). Override per task with `<cli> start --model <provider/model[$level]>`, or check candidates with `--models <path>`: an id missing from the list is rejected. `glm-reviewer` has no model of its own and follows the main model; `conductor-scout` names `GLM-5.3-Flash` in its frontmatter. `<cli> doctor` reports the overrides set in the host's agent settings, which take precedence over both; an override on `glm-reviewer` contradicts the rule that the reviewer follows the main model.

## Blockers

`<cli> status` lists unfinished tasks, corrupt task directories, the write reservation and the effective configuration. Start there.
