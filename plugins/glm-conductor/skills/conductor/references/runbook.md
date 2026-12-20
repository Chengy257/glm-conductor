# Runbook

## Where the CLI is

`<cli>` is `python3 <skill base>/../../runtime/cli.py`. When the skill base line is missing, the plugin cache lists the installed version under `~/.zcode/cli/plugins/cache/glm-conductor/glm-conductor/`; the CLI is `<version>/runtime/cli.py` beneath it. `<cli> doctor` confirms the interpreter, the hooks and the configuration.

## Resume

- **Why a background sleep**: the host allows one automation per session for its whole lifetime, so a chain of scheduled wakes cannot work. A background command is a host-side process: a quota stop ends your turn, the sleep keeps counting, and its exit wakes you with the wake line on stdout.
- **Arm**: whenever `wake.action` or `rearm.action` is `background`, run its `command` with Bash in background mode and `<cli> wake <task_id> --armed <carrier_id> --wake-at <wake_at>`. `carrier_id` is minted by the CLI, embedded in the wake message, and `--armed` registers exactly that carrier. `--armed` also checks that the timer's process is really running (`verify_carrier`, on by default) and refuses a carrier it cannot find: start the command first. Remember the background task id you started for the carrier: stopping the timer means stopping that task.
- **Budget**: `max_resumes` (default 3) counts automatic resumes, and only a wake that hands the main session work counts: `wake <task_id> --resume --carrier <id>` then answers `action: resume` (`next_action` is one of `await_submit`, `verify_submit`, `unknown`, `await_accept`, `await_review`, `review_verify`). A wake that finds a run in flight, the review pending or the task ready to finish answers `action: patrol` and costs nothing. A manual continue never counts. Past the budget no further timer is armed, and the next automatic resume parks the task in `waiting_user`; a continue the user asks for brings it back.
- **Enforced**: the timer is not optional. `reserve` is refused, and the Stop guard holds the turn, while an automatic-resume task has work outstanding and no armed timer - both hand you the timer to start. When the plan answers `none` (`budget_exhausted`, `no_reset_at`, `reset_too_far`) nothing can be armed and both let you through. The Stop guard judges from the cached quota window, which `wake` and `start` refresh; when the cache holds no future reset it does not hold. The guard probes only while its budget still fits the probe (the probe's timeout plus one second); on a repository where the git observation is slow it judges by the ledger alone.
- **Pre-task timer**: before a task exists, the analysis is covered by `<cli> wake --pre-task`: it plans a timer whose wake line names no task, and `<cli> wake --pre-task --armed <carrier_id> --wake-at <wake_at>` registers it in `.glm-conductor/pre-task-timer.json`. `start` takes a live one over as the new task's carrier (`wake.action` `adopted`); a record whose wake time has passed or whose process is gone is discarded and `start` plans a fresh timer. When the pre-task wake line arrives, run `<cli> wake --pre-task --carrier <id>`: once `start` has taken that timer over it is answered as that task's wake (`task_id`, `action` `resume` or `patrol`, `rearm`); until then it removes the record and lists the unfinished tasks - act by them, or reply one line when there are none.
- **After completion**: a timer that was still running wakes the session once more; its line is refused - the task is finished - so reply with one line. When you stopped the carrier yourself (task completed, paused, cancelled), the host still delivers one confirmation notification for the cancelled background task; likewise reply with one line and do nothing else. A pre-task timer that no task took over wakes once as well: `<cli> wake --pre-task --carrier <id>` then finds no task and lists none - reply one line.
- **No timer**: `reset_too_far` (the next quota reset is more than six hours away; a peak-window skip does not count against the cap, the sleep then simply runs longer) or `no_reset_at` (the quota window could not be read) means nothing was armed. `peak_window_unresolved` means the peak window could not be derived from the configuration, and nothing was armed either.
- **Peak hours**: with `skip_peak_hours` on (the default), a wake that would fall inside a peak window (`peak_days`, `peak_windows`; by default Monday to Friday, 14:00 to 18:00, UTC+8) waits until the window ends plus the grace minutes; the arm output then carries `skipped_peak: true`. A workflow that is already running when a peak window starts is not stopped.

## Wake turn

A background task exits with a line starting `[glm-conductor wake]`. A task timer's line (`task <task_id>` in it) carries `--resume --carrier <id>`: run it verbatim - it books the wake, answers `resume` or `patrol` and carries the next timer as `rearm` - then act by the `next_action` in its output and go straight to the step the row below names. Woken without a wake line, read the task with `<cli> wake <task_id>` (read-only, books nothing) and act by its `next_action`; a row's `<cli> wake <task> --resume` is this carrier-less continue:

| `next_action` | Meaning | What you do |
|---|---|---|
| `await_submit` | compiled and reserved, nothing submitted yet | Submit by `path` and `<cli> launch <task> <run_id> --batch <k>`, then end the turn |
| `verify_submit` | submission outcome unknown | Verify with `ListWorkflowRuns`: bind the run you find with `launch`; release with `<cli> reserve <task> --batch <k> --release` only after confirming none was started; never re-dispatch |
| `running` | facts say the run is in flight | Woken without a wake line: reply one line. The task timer's wake line: run it verbatim - it answers `patrol` and costs no budget; arm its `rearm`. A run paused by a usage cap resumes by itself after the reset - never resume it before the reset |
| `unknown` | a run exists but has no state facts | Read the facts from `GetWorkflowRun` and record them with `<cli> result`; never presume |
| `await_accept` | the run is terminal, acceptance missing or failed | Woken without a wake line: `<cli> wake <task> --resume`, continue at [4]. The task timer's wake line: run it verbatim - it already counted - and continue at [4] |
| `await_review` | acceptance fresh, final review due | Woken without a wake line: `<cli> wake <task> --resume`, continue at [5]. The task timer's wake line: run it verbatim - it already counted - and continue at [5] |
| `review_pending` | the final review is in flight | Woken without a wake line: reply one line. The task timer's wake line: run it verbatim - it answers `patrol` and costs no budget; arm its `rearm`. A reviewer whose completion or failure notice has arrived is no longer in flight: record the verdict, or handle a cut one as the skill's [5] says: record `pending --interrupted`, continue the reviewer, then record `pending --dispatch` again |
| `review_verify` | the `pending` review was interrupted | Woken without a wake line: `<cli> wake <task> --resume` first. Either way: continue the reviewer (`SendMessage`) or read its transcript and record the verdict once found; re-dispatch only when none exists. Once the reviewer runs again, record `<cli> review <task> glm-reviewer pending --dispatch <agent id>` - the guard then lets the turn end |
| `waiting_user` | waiting for the user | No timer is armed here, so a wake line changes nothing: reply one line, no `--resume`. A continue the user asks for is `<cli> wake <task_id> --resume` |
| `ready_to_finish` | acceptance and review are recorded | End the turn; the guard completes the task - no `--resume` needed |
| `terminal` | finished | Reply one line, nothing to do |

After `--resume`, when the output's `rearm.action` is `background`, arm it as above and continue the task from repository facts. Never redo finished blocks.

A pre-task timer's line reads `pre-task timer: run python3 <cli> wake --pre-task --carrier <id>`: run that command. An output that names a `task_id` is that task's wake - `start` had taken the timer over - so act on it as above. An output that lists tasks removed the record: act by them - a task without a timer gets its own (`<cli> wake <task>` gives it as `rearm`) - and arm a fresh pre-task timer (`<cli> wake --pre-task`) only before you continue an analysis; with no task listed, reply one line.

## After an application restart

The sleep is gone. The session-start hook lists unfinished tasks with a `next_action`. For a task whose `resume.wake_state` is `armed`: when `wake_at` has passed and the last run has already reported, run `wake <task_id> --resume`; when the last run is still in flight or paused by a usage cap, wait for it as in the wake-turn table; otherwise run `wake <task_id>` and arm from its `rearm`. A task in `waiting_user` gets no timer. The Stop guard checks the timer's process at the end of the first turn: a carrier recorded as armed but no longer running holds the turn until a new one is armed, while a timer can still be planned; when the plan answers `none` the turn ends instead, as under **Enforced**.

## Waiting for the user

`<cli> wake <task_id> --wait` moves an active task to `waiting_user`, the only state in which you may end a turn with work outstanding; when a timer is armed it also clears it and reports `wake.action: stop`, so stop the background task you started for that carrier. `<cli> wake <task_id> --resume` moves the task back and never counts against the resume budget; it is the single continue entry for every assurance level.

Parked for want of the workflow tools: the session had no `CreateWorkflow` because the host keeps its workflow tools on demand (*Workflow tools first* in the skill). After the user's `/workflow /glm-conductor ...` message the tools are in the session and the task is still `waiting_user`: `<cli> wake <task_id> --resume` brings it back to `active` and costs no resume budget, then continue from repository facts as after any continue. Until that message arrives nothing is dispatched.

## Commit timing

The acceptance and review records are bound to the delivery facts they observed, including HEAD. Commit before `validate` (when the user asks for a commit), or after the task is complete. A commit in between makes the observed delivery stale, and the guard blocks the turn. Never commit between acceptance and the end of the task.

## What the Stop guard does

When you end a turn, the guard evaluates every `active` task in this order:

1. **Writer guard**: another task holds the repository write reservation - blocked, naming the holder; no holder while the task still holds reserved batches - blocked (missing writer reservation).
2. **Cancel**: a cancel request is registered but unconfirmed - blocked, branching on the batch facts: a run in flight means stop the run, record it, then `finish cancel`; a reserved-but-never-submitted batch means release it with `<cli> reserve <task> --batch <k> --release`; an unknown submission outcome means verify on the host first - bind the run you find with `launch`, or release only after confirming none was started, never re-dispatch; otherwise `finish cancel` directly.
3. **Submit (no state facts)**: a run with state `unknown` - blocked: verify first, record, never re-dispatch.
4. **In-flight pass**: a running run lets the turn end without completing (out-of-scope paths are only warned about).
4b. **Timer**: before a turn ends with work outstanding (a run in flight, or the review pending), an automatic-resume task must have an armed resume timer whose process is running; otherwise - blocked: `<cli> wake <task>` gives the timer as `rearm`, arm it and end the turn again. When no timer can be planned the turn ends, and stderr says so.
5. **Submit**: reserved but not submitted - blocked; submission outcome unknown - blocked (verify first, never re-dispatch).
6. **Ownership**: every changed path is inside the blocks' ownership union.
7. **No run**: no batch carries a run at all - blocked.
8. **Validation**: passed, covers every batch that has a run, and the delivery is unchanged (still fresh).
9. **Review** (when the final review is on): `ship` with a consistent delivery; `pending` with a consistent delivery lets the turn end (review in flight); `pending` interrupted - blocked (continue the reviewer or read the transcript first). `fix-first` / `rethink` never satisfy completion.

All checks pass: the task is completed for you. Any failure: the turn is blocked with one reason; fix the cause and end the turn again.

Any change to an owned file after acceptance makes the record stale: accept again, and review again when the task has a final review. `ENFORCEMENT DEGRADED` on stderr means the guard could not evaluate (hook crash, structural error): the turn is released, not blocked - it is a release, not a safety boundary, so never treat that turn as completion.

## Workflow trouble

| Symptom | Action |
|---|---|
| Run `errored` (the script failed) | Record the terminal fact first: `<cli> result <task> --batch <k> --run <run_id> --state errored --source host_observed`; edit the script file, `AmendWorkflow` with `path`; then bind the new run: `<cli> launch <task> <new_run_id> --batch <k>`; finished blocks are reused |
| Run `stopped` with reason `provider` or `interrupted` | `ResumeWorkflowRun`; with reason `user`, ask before resuming |
| You stopped a run yourself (cancel, wrong submission) | Record it: `<cli> result <task> --batch <k> --run <run_id> --state stopped --stop-reason user --source host_observed` |
| Submission outcome unknown (`verify_submit`) | `ListWorkflowRuns`; bind the run you find with `launch`; `reserve --release` only after confirming none was started; never re-dispatch. Releasing clears the unknown outcome; while any batch's outcome is unknown, `finish fail \| cancel` is refused - verify first |
| Submission refused (the card was declined, a `429`, script validation failed) | `<cli> reserve <task> --batch <k> --rejected` - the host or the user refused it and no run exists; the reservation is released |
| `reserve` refused: the task is waiting for the user | A paused or parked (`waiting_user`) task dispatches nothing. `<cli> wake <task> --resume` (or record the authorized `--extra-round`) brings it back to `active`, then reserve again |
| `reserve` refused: the task has no resume timer armed | An automatic-resume task dispatches nothing without its timer. The refusal carries it as `wake`: start `wake.command` in background mode, register it (`<cli> wake <task> --armed <wake.carrier_id> --wake-at <wake.wake_at>`), then reserve again. `reason` `carrier_not_running`: the registered timer's process is gone - start the new one the refusal carries |
| `wake --armed` refused: no process carrying the carrier | The timer's background command is not running. Start `wake.command` (or `rearm.command`) first, then register again. When `doctor` reports that this host's process table does not show command lines, set `verify_carrier` to `false` |
| The turn is held: work outstanding and no resume timer armed | The Stop guard's timer hold. `<cli> wake <task>` gives the timer as `rearm`; arm it as above, then end the turn again |
| No `CreateWorkflow` in the session at all - the host keeps its workflow tools on demand, or has them disabled | *Workflow tools first* in the skill: when a task is already `active`, park it with `<cli> wake <task> --wait` first; then tell which case it is. On demand, hand the user one `/workflow /glm-conductor ...` line - only the user's own `/workflow` message makes the host register the tools. Disabled (`dynamicWorkflowMode` is `disabled`): that setting has to change first, no line helps, and the plugin never changes a host setting |
| Blocks came back `partial` or `blocked`, or `gate_failures` is not empty | Read the report card, refine the specs, submit a new workflow |
| A block left no result because the run died | The notification carries every reported result; treat unreported blocks as not done |
| `status` shows a write reservation held by a task that no longer exists | If the holding task has ended (no in-flight run, no unknown submission), the next `<cli> reserve` in this repository clears the leftover record automatically; otherwise confirm no workflow is running, then delete `<repo>/.glm-conductor/writer_guard.json` |

## Confirmation-free workflow submission

`<cli> config get auto_approve_workflow`: `conductor` (default) lets a path submission through when the script's real path is exactly the script recorded by a reserved batch of an unfinished task — one whose run is not in flight, whose submission outcome is not unknown, and whose task is not waiting for the user — in this repository's ledger; `path` approves path submissions whose script lies strictly inside the repository root; `all` approves every submission; `off` prompts every time. The `path` tier has one known limit: on Windows with Python 3.7 the interpreter cannot resolve directory symlinks and junctions, so the hook refuses (instead of approving) any script whose path goes through such a link and the confirmation card appears; the same check treats every cloud placeholder as a link, so a workspace kept in a folder such as OneDrive may be confirmed every time; the `conductor` tier compares the exact recorded script path and is not affected, and on Python 3.8 or newer links are resolved and the check is exact. The user-level value is the ceiling: the project file may lower it, never raise it, and a user-explicit `off` always prompts. After the first confirmation card, record trust with `<cli> config trust on` — run it in the workspace; it records the current directory by default, the workspace directory the hook compares, usually the repository root; `<cli> config trust off` revokes it. Hooks run from the installed plugin cache, so a configuration change takes effect in a new session after the cache refreshes; after the card's "always allow in this session" the hook no longer runs for the rest of the session.

## Roles and models

The task card shows the effective models; `<cli> status` reports the requested and effective roles with their sources. A model id that carries `$<level>` must be single-quoted in Bash (`--model 'provider/model$high'`), or the shell expands `$level` to empty and the ledger keeps only the bare id; without `$<level>` the host runs the model at its default level, and the task card's `requested ... -> effective ...` line is the cross-check. The worker is passed explicitly when the main session submits the workflow (`subagent_model`); scout and reviewer have no per-dispatch model parameter. Their effective model resolves in order: the override in the host's agent settings, the workspace-level `<repo>/.zcode/agents/<agent>.md`, the plugin agent file's frontmatter, and finally the session model. To give reviewer or scout a different model in a project: copy the plugin's agent file to `<repo>/.zcode/agents/` and change only the `model` and `thoughtLevel` keys - a pinned `model` must come with `thoughtLevel`, or the host refuses the dispatch with `No reasoning level selected`. The file only affects sessions started after it was created. When both a host override and a repository copy exist, which one wins was not verified; the task card reports the repository copy and says so. When nothing pins a scout or reviewer model, the task card and the handoff show `inherits the session model (not pinned)` for that role. Report requested and effective as the task card shows them; never modify the host's global settings.

## Blockers

`<cli> status` lists unfinished tasks, corrupt task directories, the write reservation and the effective configuration. Start there.
