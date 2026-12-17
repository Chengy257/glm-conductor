# Troubleshooting

Start with `conductor doctor` and `conductor status`; `conductor` stands for `python3 <plugin>/runtime/cli.py`. Neither changes task state; `doctor` refreshes the cached quota window.

## The turn is blocked when it ends

The Stop hook blocks the turn with one reason, and the reason names the first failed check.

| Reason | Cause | What to do |
|---|---|---|
| write reservation held by another task | Another task in this repository still holds the write reservation | Finish or cancel that task with `conductor finish <task> cancel`; the reservation is released with it |
| missing writer reservation | Runs were launched without a reservation | `conductor status` shows the holder; `conductor launch` records the run and takes the reservation |
| changed path outside the blocks | A file changed that no block owns | Move the change into a block's ownership with `conductor compile` and a revised block file, or revert it. The guard compares the whole working tree, so files you were already changing before the task started count too: commit or stash them first |
| no workflow run recorded | The task has no implementation run | Hand the implementation to a workflow: `conductor compile`, `CreateWorkflow`, `conductor launch` |
| validation missing or stale | No acceptance record, or an owned file changed after it | Read the diff, re-run the verification, `conductor validate <task> passed` |
| review missing, not `ship`, or stale | `final_review` is on and there is no fresh `ship` verdict | No verdict yet: record it as `pending` with `conductor review <task> glm-reviewer pending`, dispatch `glm-reviewer` once, then record its verdict. `fix-first`: write the fix blocks, hand them to a new workflow, accept again, then dispatch a new `glm-reviewer`. `rethink`: go back to analysis and specify the work again. Stale: review again |

- **Stale** means an owned file changed, or a commit was made, after the record was written: the record is bound to the repository state including HEAD. Commit before `validate` or after the task is complete. Otherwise accept again, and review again when the task has a final review.
- A task whose last run is newer than its acceptance may end the turn: the workflow is still running, and the host wakes the session with the completion notification.
- When the main session must end a turn for another reason: `conductor wake <task> --wait`, then `conductor wake <task> --resume` when the work continues.

## `ENFORCEMENT DEGRADED` on stderr

The hook could not evaluate: not a git repository, a git failure, an invalid ownership pattern. It passed the turn. A degraded pass is not a completion; the task stays active. Tell the user, fix the cause, and end the turn again.

## A write reservation nobody holds

`conductor status` lists a holder whose task directory no longer exists. Confirm that no workflow is running in the repository, then delete `<repo>/.glm-conductor/writer_guard.json`.

## The workflow

| Symptom | Meaning | Action |
|---|---|---|
| `errored` | The script itself failed | Edit the script file and `AmendWorkflow` with `path`; finished blocks are reused |
| `stopped`, reason `provider` or `interrupted` | The provider or the owning process stopped it | `ResumeWorkflowRun` |
| `stopped`, reason `user` | The user cancelled it | Resume only when the user asks |
| paused by a usage cap | The workflow hit the 5-hour cap | Nothing to do: ZCode resumes it by itself a minute after the reset |
| blocks came back `partial` or `blocked`, or `gate_failures` is not empty | The spec was not sufficient | Read the report card, refine the specs, submit a new workflow |

## The session was cut by a quota stop

- A resume timer was armed: the background command exits shortly after the reset and wakes the session with a line starting `[glm-conductor wake]`. The main session runs `conductor wake <task>`, then adds `--resume` when the action is `resume_candidate`.
- The timer fires later than the reset: with `skip_peak_hours` on, a wake that would fall inside a peak window (by default Monday to Friday, 14:00 to 18:00 UTC+8) waits until the window ends. `conductor doctor` says when the current time is inside one.
- `wake.action` was `none` with `reset_too_far`: the next reset is more than six hours away, so no timer was armed. The task resumes when you come back. A peak-window skip is not a reason for `reset_too_far`: the timer is armed and sleeps until the window ends, even past six hours.
- The budget is spent: `conductor wake <task>` answers `budget_exhausted` and the next automatic resume parks the task in `waiting_user`. Say "continue": `conductor wake <task> --resume` brings a parked task back to `active` and does not count; on an active task whose budget is spent it parks the task.
- The wake line arrives while the task is waiting for you, or in the middle of a turn that was not interrupted: reply one line and do not run `--resume`.
- `no_reset_at`: the quota window could not be read, so nothing was armed.
- After an application restart the timer is gone. The first message in the new session lists unfinished tasks with their next action; the main session re-arms from `conductor wake <task>`.
- Why not a scheduled automation: the host allows one automation per session for its whole lifetime, so a chain of them cannot work.

## A confirmation card still appears for the workflow

`conductor config get auto_approve_workflow` shows the mode. Hooks run from the installed plugin cache, so a change takes effect in a new session after the cache is refreshed; a card in a session that predates the change is expected. Under `path` an inline script is still confirmed: submit by `path`.

## The worker model

- `--models <path>` rejected the model: the id is not in the list. Check the id with `ListModels`, or pass the host's model list file.
- The worker model must be `provider/model`, optionally `$level`. A bare alias is rejected.
- `glm-reviewer` follows the main model. `conductor doctor` lists the overrides set in ZCode's agent settings and warns when one of them is on `glm-reviewer`; remove it in **Settings → Subagents**.
- `conductor-scout` names `GLM-5.3-Flash` in its frontmatter; an override in ZCode's agent settings takes precedence over it.
- To change the default for one repository: `conductor config set worker_model <id>`. For every repository: add `--user`.

## `python3` not found

The hooks and the CLI are started with `python3`. On Windows, when only `python.exe` exists, create a `python3.exe` alias in the same directory (a hard link or a copy works). Python 3.7 or newer is required.

## A task directory is corrupt

`conductor status` names corrupt task directories. The guard ignores them and nothing is overwritten. Move the directory out of `.glm-conductor/tasks/` once you no longer need it.
