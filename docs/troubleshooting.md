# Troubleshooting

Start with `conductor doctor` and `conductor status`; `conductor` stands for `python3 <plugin>/runtime/cli.py`. Neither changes task state; `doctor` refreshes the cached quota window.

## The turn is blocked when it ends

The Stop hook blocks the turn with one reason, and the reason names the first failed check. The checks run in this order: reservation → cancellation → submission facts → scope → acceptance → review.

| Reason | Cause | What to do |
|---|---|---|
| write reservation held by another task | Another task in this repository still holds the write reservation | Finish or cancel that task with `conductor finish <task> cancel`; the reservation is released with it. When the holding task has already ended (no in-flight run, no unknown submission), the next `conductor reserve` in this repository clears its leftover record automatically |
| missing writer reservation | The task still has reserved batches but nobody holds the reservation | `conductor status` shows the batches; re-take it with `conductor reserve <task> --batch <k>`. While the task is waiting for you (`waiting_user`), resume it first with `conductor wake <task> --resume` |
| cancellation waiting for your confirmation | A cancellation was requested but not confirmed, and batches are still out (running, unsubmitted, or unknown outcome) | Stop the running workflow, record every run's terminal fact with `conductor result`, then `conductor finish <task> cancel` again to confirm; nothing completes while the request is unconfirmed |
| a run has no state fact | A run was recorded as `unknown` — the submission's result never arrived | Verify with the host (`GetWorkflowRun` / `ListWorkflowRuns`), then record what you saw: `conductor result <task> --batch <k> --run <run_id> --state <s> --source host_observed` |
| batches reserved but never submitted | A batch holds a reservation with no run | Submit the batch, or give the reservation up: `conductor reserve <task> --batch <k> --release` |
| submission outcome unknown | A batch's `submit` is `unknown` and has not been verified | Look for the run with `ListWorkflowRuns`; bind the run you find with `conductor launch <task> <run_id> --batch <k>`, or release once you are sure none was started — releasing clears the unknown outcome. `conductor finish <task> fail \| cancel` is refused while any batch's outcome is unknown: verify first |
| changed path outside the blocks | A file changed that no block owns | Move the change into a block's ownership with `conductor compile` and a revised block file, or revert it. The guard compares Git facts across the committed, index, worktree and untracked layers, so a change that was already committed counts too — and files you were already changing before the task started are exempt, because the baseline was recorded at start |
| no workflow run recorded | The task has no implementation run | Hand the implementation to a workflow: `conductor compile`, `conductor reserve`, `CreateWorkflow`, `conductor launch` |
| validation missing, stale, or not covering every landed batch | No acceptance record, a Git-visible change after it (a commit, a rename, a mode flip), or a batch with a run that the acceptance does not cover | Read the diff, re-run the verification, `conductor validate <task> passed` — the record binds to the delivery facts observed now and covers the batches landed so far |
| review missing, interrupted, not `ship`, or stale | `final_review` is on and there is no fresh `ship` verdict over the current delivery | No verdict yet: dispatch `glm-reviewer` once, note the agent id the dispatch returns, then record `conductor review <task> glm-reviewer pending --dispatch <agent id>`. The pending dispatch was cut: re-record `conductor review <task> glm-reviewer pending --interrupted`; continue the reviewer or dispatch it again, then record `conductor review <task> glm-reviewer pending --dispatch <agent id>` so the turn may end while it runs. `fix-first`: write fix blocks, a new workflow, accept again, then a **new** `glm-reviewer`. `rethink`: back to analysis. A `ship` recorded on the same delivery as an earlier `fix-first` / `rethink` verdict is refused: implement the fixes, accept again, then dispatch the new reviewer first. There is no bypass: do not record `ship` on the same delivery — tell the user the conclusion, close the task with `conductor finish <task> cancel` (state the reason in the report to the user), and start a new task when there really are changes to deliver. Stale: review again |

- **Stale** means the Git delivery facts changed after the record was written — the record is bound to the repository state including HEAD and branch. Commit before `validate`, or after the task is complete. Otherwise accept again, and review again when the task has a final review.
- A block that came back `skipped_dependency` (its upstream did not finish `complete` with the gate passed) needs the upstream batch re-delivered; once it lands as a real run, the new batch must be accepted and reviewed again before the task can finish.
- When the main session must end a turn for another reason: `conductor wake <task> --wait`, then `conductor wake <task> --resume` when the work continues.

## `ENFORCEMENT DEGRADED` on stderr

The hook could not evaluate: not a git repository, a git failure, a configuration file that cannot be parsed, a runtime import that failed. It passed the turn. A degraded pass is not a completion; the task stays active. Tell the user, fix the cause, and end the turn again.

## A write reservation nobody holds

`conductor status` lists a holder whose task directory no longer exists, or a record that belongs to a task that has already ended. When the ended task leaves no in-flight run and no unknown submission, the next `conductor reserve` in this repository clears the record automatically. Otherwise confirm that no workflow is running in the repository, then delete `<repo>/.glm-conductor/writer_guard.json`.

## The workflow

| Symptom | Meaning | Action |
|---|---|---|
| `errored` | The script itself failed | Record the terminal fact first: `conductor result <task> --batch <k> --run <run_id> --state errored --source host_observed`; edit the script file and `AmendWorkflow` with `path`; then bind the new run with `conductor launch <task> <new_run_id> --batch <k>`; finished blocks are reused |
| `stopped`, reason `provider` or `interrupted` | The provider or the owning process stopped it | Record the fact with `conductor result ... --state stopped --stop-reason <r>`, then `ResumeWorkflowRun` |
| `stopped`, reason `model` | You stopped it yourself (`TaskStop`) | Record it the same way with `--stop-reason model`; resume it with `ResumeWorkflowRun` only when you still want what it was producing |
| `stopped`, reason `user` | The user cancelled it | Record it the same way; resume only when the user asks |
| `superseded` | Another run replaced this one | Record the old run as stopped with that reason; keep working with the new run |
| paused by a usage cap | The workflow hit the 5-hour cap | Nothing to do: ZCode resumes it by itself a minute after the reset |
| `reserve` refused: the task is waiting for the user | A paused or parked (`waiting_user`) task dispatches nothing | `conductor wake <task> --resume` (or record the granted extra round) returns the task to `active`, then `reserve` again |
| `reserve` refused: the task has no resume timer armed | An automatic-resume task dispatches nothing without its timer | The refusal carries the timer as `wake`: start `wake.command` in background mode, register it (`conductor wake <task> --armed <wake.carrier_id> --wake-at <wake.wake_at>`), then `reserve` again. `reason` `carrier_not_running`: the registered timer's process is gone - start the new one the refusal carries |
| the turn is held: work outstanding and no resume timer armed | The completion guard does not let a turn end while an automatic-resume task has work outstanding and no armed timer | `conductor wake <task>` gives the timer as `rearm`; start `rearm.command` in background mode, register it, then end the turn again |
| `wake --armed` refused: no process carrying the carrier | The timer's background command is not running | Start `wake.command` (or `rearm.command`) first, then register again. When `conductor doctor` reports that this host's process table does not show command lines, set `verify_carrier` to `false` |
| blocks came back `partial` or `blocked`, or `gate_failures` is not empty | The spec was not sufficient | Read the report card, refine the specs, reserve and submit a new workflow |
| blocks came back `skipped_dependency` | Their upstream did not finish `complete` with the gate passed | Fix the upstream block first; the dependency runs again once its upstream lands properly |

## The reply asks for a message that starts with `/workflow`

The session has no workflow tools - `CreateWorkflow` is neither in the tool list nor among the tools a tool search can load. A ZCode host may keep its workflow tools out of a session until the user asks for a workflow: the `onDemand` value of the host's `dynamicWorkflowMode`. Only a user message that starts with `/workflow` makes the host register them; nothing the plugin runs can do it for you. The plugin therefore stops before it analyzes anything and hands you one line:

```text
/workflow /glm-conductor <your request>
```

Send it as it is. The host registers the tools before the main session reads the message - read in the host's 4.2.1 code. Seen in a live Source Server session: the session without the tools, the host's note, and a plugin reply that asked for a message starting with `/workflow`. Whether the main session then takes the request into `/glm-conductor` as usual has not been verified in a live session: the text the host writes for that message asks for a hand-written workflow, and this plugin's rule to the contrary is in play only when its skill is already loaded. If the reply starts designing a workflow of its own instead, interrupt it and send `/glm-conductor <your request>` again as a plain message (the tools are registered by then); or send `/glm-conductor continue` when the plugin had already started a task for that request, which sits parked in `waiting_user` meanwhile and comes back at no resume budget (`conductor wake <task> --resume`).

To skip the extra line, the host's `dynamicWorkflowMode` has to be `alwaysOn`. A ZCode Source Server - the remote end of a WSL or SSH workspace - reads that key from its **own** `~/.zcode/v2/setting.json`, not from the desktop's settings: add `"dynamicWorkflowMode": "alwaysOn"` there and restart that server so it reads the file again; sessions created afterwards start with the tools. This workaround was read from the host's code and has not been exercised on a live host. The plugin never changes a host setting.

When the reply says workflows are disabled for the host instead, the same key is `disabled` there: nothing can be dispatched until it is changed.

## The session was cut by a quota stop

- A resume timer was armed: the background command exits shortly after the reset and wakes the session with a line starting `[glm-conductor wake]`. The line is a full command — run it verbatim; it carries `--resume` and the carrier id. It is recorded only for the carrier the task armed, and it counts against the budget only when it hands the main session work: a wake that finds a workflow or the review still running answers `patrol` and costs nothing. Either way its output carries the next timer as `rearm`: arm it.
- The timer fires later than the reset: with `skip_peak_hours` on, a wake that would fall inside a peak window (by default Monday to Friday, 14:00 to 18:00 UTC+8) waits until the window ends. `conductor doctor` says when the current time is inside one.
- `wake.action` was `none` with `reset_too_far`: the next reset is more than six hours away, so no timer was armed. The task resumes when you come back. A peak-window skip is not a reason for `reset_too_far`: the timer is armed and sleeps until the window ends, even past six hours.
- The budget is spent: `conductor wake <task>` answers `budget_exhausted` and the next automatic resume parks the task in `waiting_user`. Say "continue": `conductor wake <task> --resume` brings a parked task back to `active` and does not count; on an active task whose budget is spent it parks the task.
- The wake line arrives while the task is waiting for you: reply one line and do not run `--resume`. It arrives while a workflow or the review is still running: run it verbatim - it answers `patrol` and costs no budget; once the reviewer's completion or failure notice has arrived, the review is no longer in flight and the main session records the verdict, or continues a reviewer that was cut. A line that names no task (`pre-task timer: run python3 ... wake --pre-task --carrier <id>`) is the pre-task timer: run it, act by the tasks it lists - a task without a timer gets its own (`conductor wake <task>` gives it) - and arm a fresh one before continuing any analysis.
- `no_reset_at`: the quota window could not be read, so nothing was armed.
- After an application restart the timer is gone. The first message in the new session lists unfinished tasks with their next action; the main session re-arms from `conductor wake <task>` — a new carrier id is minted, so the old timer cannot bill a resume if it somehow fires. Until then the completion guard checks the timer's process at the end of the first turn that ends with work outstanding: a carrier recorded as armed but no longer running holds the turn until a new timer is armed, while a timer can still be planned.
- Before any task exists, the analysis is covered by the pre-task timer: the main session runs `conductor wake --pre-task` and starts the timer it plans, and `conductor start` takes that timer over. A pre-task timer that no task took over wakes once and lists no task: reply one line.
- Why not a scheduled automation: the host allows one automation per session for its whole lifetime, so a chain of them cannot work.

## A confirmation card still appears for the workflow

With the default `conductor` tier, a card appears the first time a repository submits a workflow, or when the script differs from the one the reserving task compiled, or in a workspace you have not confirmed. Confirming once records the workspace directory you have open — usually the repository root — in your user-level `trusted_workspaces`. Check the tier with `conductor config get auto_approve_workflow`, and the trust list with `conductor config trust list`. To stop trusting a repository: `conductor config trust off`. Hooks run from the installed plugin cache, so a configuration change takes effect in a new session after the cache is refreshed; a card in a session that predates the change is expected. Under `path` an inline script is still confirmed: submit by `path`. Two further causes: the workspace you have open is not the repository root — trust and the ledger are anchored to the opened workspace directory; and on Windows with Python 3.7 under the `path` tier, a script whose path goes through a directory link or junction is refused approval, so the card appears; the same check treats every cloud placeholder as a link, so a workspace kept in a folder such as OneDrive may be confirmed every time under `path` (the `conductor` tier is not affected).

## A task created by 3.1 or earlier shows read-only

The ledger of a pre-3.2 task has no `schema` key, or a `schema` value other than `3`; the plugin shows it as `needs_migration`, read-only. Nothing is upgraded automatically and every write refuses it: check the task's real state in the repository, then create a **new** task for further work and let the old record stand.

## The slash menu still lists a retired agent

Entries in the `/` menu that the plugin no longer ships (or a model named in the picker that the plugin does not pin) come from leftovers in **ZCode's agent settings**, not from the plugin: the host keeps overrides you set there, and they survive plugin updates. Open **Settings → Subagents** (the host's agent settings) and remove the stale entries.

## The task card shows a different model than requested for `glm-reviewer` or `conductor-scout`

The card shows each role's requested → effective model and its source. When the effective model differs, something replaces or overrides the plugin's agent file. The card reads the definitions in this order: a same-name agent file in the repository's `.zcode/agents/` directory, then a model override in ZCode's agent settings, then the plugin's frontmatter, then the session model. When a repository copy and a host override coexist, which one the host actually runs was not verified on a real host — the card reports the repository copy, with a note when both are present. `conductor doctor` lists the overrides it can see; remove the one you do not want in the host's agent settings, or edit the `.zcode/agents/` copy.

## `No reasoning level selected` when dispatching `glm-reviewer` or `conductor-scout`

The agent file pins a `model` without a reasoning level. ZCode refuses to start such an agent: a pinned `model` must come with `thoughtLevel` (or a `$level` suffix in the model id). Fix the frontmatter of whichever file is in effect — the workspace's `.zcode/agents/<agent>.md` copy or the plugin's `agents/<agent>.md` — and start a new session.

## The worker model

- `--models <path>` rejected the model: the id is not in the list. Check the id with `ListModels`, or pass the host's model list file.
- The worker model must be `provider/model`, optionally `$level`. A bare alias is rejected.
- To change the default for one repository: `conductor config set worker_model <id>`. For every repository: add `--user`. The scout and the reviewer have no per-dispatch model parameter; see the section above for how their effective model is decided.

## `python3` not found

The hooks and the CLI are started with `python3`. On Windows, when only `python.exe` exists, create a `python3.exe` alias in the same directory (a hard link or a copy works). Python 3.7 or newer is required.

## A task directory is corrupt

`conductor status` names corrupt task directories. The guard ignores them and nothing is overwritten. Move the directory out of `.glm-conductor/tasks/` once you no longer need it.
