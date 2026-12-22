# GLM Conductor

**English** | [简体中文](./README.zh-CN.md)

![Version](https://img.shields.io/badge/version-3.2.0-blue.svg)
![License](https://img.shields.io/badge/license-MIT-blue.svg)
![ZCode Plugin](https://img.shields.io/badge/ZCode-plugin-green.svg)
![Python](https://img.shields.io/badge/python-3.7%2B-blue.svg)

**A strong model plans and accepts; a Flash workflow implements.**

GLM Conductor is a ZCode plugin that keeps your main session (the strong model) on analysis, decisions and acceptance, and hands every line of implementation to a GLM-5.3-Flash workflow compiled from a static block list. It adds the few deterministic guarantees a prompt cannot give: one writer per repository, changes stay inside the declared files, every claim about a run is a recorded fact with an evidence level, and a task cannot be declared done without them.

> Design goal: lightweight semantic orchestration. Conductor owns the loop (analyze, decide, implement, accept, review once, close); ZCode owns execution (workflow runs, subagents, scheduling). It is not a second workflow engine, task scheduler or quota control plane.

---

## How it works

Type the goal after the command in the input box:

```text
/glm-conductor add a --dry-run flag to the export command
```

That is the whole entry. Six steps follow:

```text
[1] analyze     main session: reads the code, asks only when the goal is ambiguous
[2] decide      main session: block specs + task card  -> conductor start
[3] implement   Flash workflow: compile -> reserve -> CreateWorkflow -> launch
[4] accept      main session: reads the full diff, re-runs verification -> conductor validate
[5] review      glm-reviewer, once, after all implementation -> conductor review
[6] close       the Stop guard completes the task when the recorded facts allow it
```

| The main session does | The main session never does |
|---|---|
| Resolve ambiguity, decide the design, split the work into blocks, write the specs | Edit a delivered file; fixes go to a workflow too |
| Read the diff, re-run the checks, record acceptance | Review between blocks, or run a reviewer again without a fix round in between |
| Adjudicate the final review and close the task | Create a task for a question that changes nothing |

Each block is one deliverable with a spec, the files it may touch, and optionally a **gate**: a command the workflow runs by itself. A failing gate hands its output back to the same worker for a bounded retry, so a broken build is caught inside the run instead of at the end of it. Before anything runs, the task card lists every gate command, and a block's result carries two layers: what the block returned (`status`) and whether its gate passed (`gate`).

---

## Highlights

- **One entry, natural language throughout.** `/glm-conductor <goal>` starts a deliverable; `/glm-conductor` alone shows the current task and its next step. "Check the progress", "pause", "continue", "cancel" and "export a handoff" are plain chat. The main session runs the CLI; you normally never do.
- **One final review, bound to facts.** `glm-reviewer` runs once per task, after the last block has landed and you have accepted. The verdict is bound to the Git delivery facts it reviewed — a commit or any other Git-visible change afterwards stales it — and fix rounds are capped.
- **A completion guard that checks real things.** When the main session ends a turn, the Stop hook walks the recorded facts in order: the repository write reservation, a cancellation still waiting for your confirmation, batches reserved but never submitted or submitted with an unknown outcome, changes outside the declared block scope, acceptance that covers every landed batch and still matches the delivery, and the final review. The first miss blocks the turn with one reason; all pass, and the task is completed.
- **A resume timer by default, enforced.** Before the main session analyzes an implementation request it starts a wake timer, and the task takes that timer over. Nothing is dispatched and no turn ends with work outstanding while the timer is not armed: `reserve` is refused and the completion guard holds the turn, each handing over the timer to start. When no timer can be planned - the quota window cannot be read, the next reset is too far off, or the resume budget is spent - both let the task through and say so. The plugin checks that the timer's process is really running; on a host whose process table does not show command lines, set `verify_carrier` to `false`.
- **Resume after a quota stop that counts correctly.** The wake line carries a carrier id: only the timer the task armed can book a wake, and a wake counts as a resume only when it hands the main session work - a timer that fires while a workflow or the review is still running costs nothing. The timer never fires inside a peak window (by default Monday to Friday, 14:00 to 18:00 UTC+8, when the provider counts usage twice); it waits until the window ends.
- **Confirm once per repository.** The default `conductor` tier approves a workflow submission only when the script is exactly the one recorded by a reserved batch of an unfinished task — one whose run is not in flight, whose submission outcome is not unknown, and whose task is not waiting for the user — in this repository's ledger, and only in a workspace you confirmed once. Your user-level setting is the ceiling; a repository file can only tighten it.
- **Cost by default, override when needed.** Workers run on `GLM-5.3-Flash` at the `max` reasoning level. `--model <provider/model[$level]>` or `conductor config set worker_model <id>` picks any model your ZCode account can address.
- **A cheap scout for wide reads.** During analysis the main session can hand one bounded question to `conductor-scout`, a read-only `GLM-5.3-Flash` agent that answers with `file:line` citations, writes nothing and runs no command.
- **Zero third-party dependencies.** Python 3.7+ standard library only, hardened for Windows and POSIX.

---

## Requirements

- **ZCode 4.2 or newer** (dynamic workflows, background commands and the `PermissionRequest` hook were verified on 4.2.1).
- **Workflow tools in the session.** A ZCode host may keep its workflow tools out of a session until you ask for a workflow, or switch them off. The plugin notices before it analyzes anything: when the tools are only on demand it hands you one line to send, `/workflow /glm-conductor <your request>`; when they are switched off, the reply names the host setting, because no line would help. The host registers the tools before the main session reads that message; whether the request is then handled as the same entry has not been verified in a live session yet. A workspace served by a ZCode Source Server (WSL, SSH) follows that server's own `dynamicWorkflowMode` setting, not the desktop's; see [troubleshooting](./docs/troubleshooting.md).
- A ZCode account with GLM models configured (a GLM Coding Plan works out of the box).
- **Python 3.7+** with `python3` on `PATH`. On Windows, when only `python.exe` exists, create a `python3.exe` alias; see [troubleshooting](./docs/troubleshooting.md).

## Installation

1. Open your workspace in ZCode.
2. Go to **Settings → Plugins → Create → Add plugin marketplace**.
3. Enter `https://github.com/Chengy257/glm-conductor`.
4. Install **glm-conductor** from the **Personal** section.
5. Start a **new session** so the skill, the commands and the hooks take effect.

For development, clone the repository and add its root (the folder that holds `marketplace.json`) as a local marketplace.

Upgrading from 3.1 or earlier: `/glm-conductor` replaces the two 3.1 commands (the `run` and `status` entries in the slash menu) with one entry. Tasks created by the old version are displayed read-only — check their state yourself, then create a new task for further work; nothing is upgraded automatically.

## Quick start

In a new session, type your goal after the command:

```text
/glm-conductor add a --dry-run flag to the export command
```

The main session reads the code, shows a task card and runs the loop. With nothing after the command, it shows the current task and the next step:

```text
/glm-conductor
```

Everything else is plain chat in the input box:

```text
check the progress
pause
continue
cancel
export a handoff
```

You are asked only three kinds of questions: an ambiguity that changes what gets built, a destructive scope, or a model outside your default provider. The first workflow submission in a repository shows one confirmation card — confirm it once and this repository stops asking. You do not run the CLI yourself; the main session does.

---

## Configuration

Defaults live in the plugin. Override them per user (`~/.glm-conductor/config.json`) or per repository (`<repo>/.glm-conductor/config.json`); explicit `start` parameters win over both. The main session can change them for you: say "use deepseek flash for this repository" and it runs `conductor config set worker_model <id>`.

| Key | Default | Meaning |
|---|---|---|
| `worker_model` | `account:bigmodel-individual-coding-plan/GLM-5.3-Flash$max` | Workflow workers: `provider/model`, optional `$level` (`low`, `high`, `max`) |
| `scout_model` | `null` | `null`: the scout follows its agent file, then the session model |
| `reviewer_model` | `null` | `null`: the reviewer follows its agent file, then the session model |
| `trusted_workspaces` | `[]` | User-level only: repository roots confirmed for submission approval |
| `auto_resume` | `true` | Resume automatically: a timer is planned before a task exists (the main session starts it) and again after every wake |
| `max_resumes` | `3` | Automatic resumes per task; a resume counts only when it hands the main session work; a continue that brings a waiting task back never does |
| `wake_grace_minutes` | `5` | Minutes after the quota reset before the timer fires |
| `skip_peak_hours` | `true` | Never fire inside a peak window; wait until the window ends |
| `verify_carrier` | `true` | Check that the timer's process is really running when a timer is registered, before a batch is reserved, and before a turn ends with work outstanding; `false` only on a host whose process table does not show command lines (`conductor doctor` says so) |
| `peak_days` | `[1, 2, 3, 4, 5]` | Days of the peak windows, 1 for Monday to 7 for Sunday |
| `peak_windows` | `[["14:00", "18:00"]]` | Peak windows in UTC+8, each `["HH:MM", "HH:MM"]` inside one day |
| `auto_approve_workflow` | `conductor` | Tier order `off < conductor < path < all`; your user level is the ceiling and a repository file can only lower it; an explicit user `off` always asks |
| `assure` | `standard` | `standard` or `strict` |
| `final_review` | `true` | Run one `glm-reviewer` review per task |
| `max_fix_rounds` | `2` | Fix rounds allowed after a `fix-first` or `rethink` verdict |
| `max_parallel_workers` | `null` | `null`: no `max_concurrency` is passed to the host |
| `max_gate_attempts` | `5` | Ceiling for a block's `max_attempts` (the block's explicit value wins, capped here) |
| `max_workflow_runs` | `null` | Cap on workflow runs for one task; `null` means unlimited |
| `allow_real_execution` | `true` | Whether commands and tests really execute |
| `allow_downloads` | `false` | External downloads |
| `allow_hpc_submit` | `false` | HPC job submission |
| `git_commit` | `true` | Commits are allowed |
| `git_push` | `false` | Pushes are not |
| `git_merge` | `false` | Merges are not |
| `spec_required` | `false` | When `true`, starting a task requires a spec file |

For `allow_real_execution`, `allow_downloads`, `allow_hpc_submit`, `git_commit`, `git_push` and `git_merge` your user level is the ceiling - a repository file can only turn them off; for `final_review` it is the floor - a repository file can only turn it on; a repository file can raise `assure` to `strict` but never lower it. A repository file that asks for more is ignored, and `conductor doctor` names the keys.

### Models

The worker's model comes from `worker_model` (or a one-off `--model` when a task starts); the main session passes it to the host explicitly when it submits the workflow. The scout and the reviewer have no per-dispatch model parameter. What actually runs is read in this order: `.zcode/agents/<agent>.md` in your repository - a same-name file replaces the plugin's agent on a bare-name dispatch - then the model override in ZCode's agent settings, then the `model` in the plugin's agent file, then the session model. When both a repository copy and a host override exist, which one the host actually runs was not verified on a real host; the task card reports the repository copy and says so. When nothing pins a scout or reviewer model, the task card and the handoff show `inherits the session model (not pinned)` for that role. The task card and `conductor status` show each role's requested → effective model and where it came from.

To change the reviewer's or the scout's model for one repository: copy the plugin's agent file (for example `agents/glm-reviewer.md`) into `<repo>/.zcode/agents/` and change only `model` and `thoughtLevel`. A pinned `model` must come with a reasoning level (`thoughtLevel` or a `$level` suffix), otherwise ZCode refuses to start the agent. Restart ZCode; the copy takes precedence over the plugin's file for sessions started afterwards.

## Advanced: the CLI

You do not need this section to use the plugin — the main session runs the CLI for you. `python3 <plugin>/runtime/cli.py <command> [--repo <path>]` prints one JSON line and exits 0 on success, 2 when a request is rejected (`error` says why) or 1 on a runtime failure. The plugin directory is `~/.zcode/cli/plugins/cache/glm-conductor/glm-conductor/<version>/`. In the table below, `conductor` stands for that command.

| Verb | Does |
|---|---|
| `start <task> "<goal>" --blocks <file> [--assure strict] [--no-review] [--model <id>] [--models <path>] [--max-resumes N] [--no-resume] [--spec <path>] [--worktree]` | Create the task, freeze the policy and roles, take the pre-task timer over as the task's resume timer or plan a new one, print the task card. `--spec` drives the task from a spec file; `--worktree` isolates the delivery in its own Git worktree and is only for when you explicitly ask for isolation — the gate commands still run in the session's working tree |
| `compile <blocks.json> --task <task> [--out <path>] [--kind implement\|fix]` | Write the deterministic workflow script for the blocks in that file; the output lists every gate command |
| `reserve <task> --batch <k> [--release\|--unknown\|--rejected]` | Take the repository write reservation before anything is submitted; `--release` gives it up after a certain non-submission, `--unknown` keeps it while a submission's outcome is being verified, `--rejected` records a submission the host or the user refused and releases the reservation |
| `launch <task> <run_id> --batch <k>` | Bind the host run to the reserved batch |
| `result <task> --batch <k> --run <run_id> --state <s> [--stop-reason <r>] --source <src> [--blocks <file>]` | Record the run's facts: state, stop reason, where the fact came from, and each block's `status` plus `gate` |
| `validate <task> passed\|failed [--summary <s>] [--commands "<exit_code> <command>"]... [--evidence run\|static_only\|not_run]` | Record your acceptance, bound to the Git delivery facts |
| `review <task> <reviewer> pending\|ship\|fix-first\|rethink [--findings <s>] [--dispatch <agent id>] [--interrupted] [--extra-round]` | Record the final verdict; `--extra-round` is your explicit authorization for one more fix round after the cap, `--interrupted` marks a pending review whose dispatch was cut |
| `finish <task> complete\|fail\|cancel` | End the task, release the reservation, stop the timer; `complete` succeeds only when the completion checks pass |
| `status [<task>] [--json]` | Tasks, batches, the next step, the write reservation, the effective configuration |
| `wake <task> [--resume [--carrier <id>]\|--wait\|--armed <id> --wake-at <iso>]`, `wake --pre-task [--armed <id> --wake-at <iso> \| --carrier <id>]` | Resume decision and accounting; a resume counts only when it hands the main session work - the task's timer's wake line, or `--resume` without `--carrier` on an active task. `--pre-task` plans, registers or answers the timer that covers the analysis before a task exists |
| `config <get\|set\|list> [--user]` · `config trust on\|off\|list [--repo <path>]` | Read or change the defaults; manage the trusted workspaces (user-level) |
| `doctor` | Interpreter, hooks, configuration, quota window, peak window, model overrides |
| `handoff [<task>] [--out <path>] [--json]` | Read-only export so another session or machine can pick up the next step |

## Safety

### What runs, announced first

The task card and every `compile` output list every gate command before the run starts. Gate commands are invoked as argument arrays, never through a shell, and a gate command name must be a plain executable (no shell, no shell metacharacters).

### The first submission asks once

The first workflow submission in a repository shows a confirmation card. Once you confirm it, the workspace directory you have open — usually the repository root — is recorded in your user-level `trusted_workspaces`. Open the repository root as your workspace: trust and the ledger are both anchored to the opened workspace directory. The default `conductor` tier approves a submission without a card only when the script is exactly the one recorded by a reserved batch of an unfinished task — one whose run is not in flight, whose submission outcome is not unknown, and whose task is not waiting for the user — in this repository's ledger. To un-trust a repository, tell the main session to run `conductor config trust off` — or run it yourself. The four tiers of `auto_approve_workflow`: `off` always asks; `conductor` is the default above; `path` approves any script file inside the repository; `all` approves every submission. Neither `path` nor `all` consults the ledger or your trust list; `conductor doctor` warns while one of them is active. Your user-level setting is the ceiling — a repository file can only tighten it, and a user-level `off` always asks, whatever the repository file says.

### One known limit of the `path` tier

On Windows with Python 3.7 — including the Microsoft Store interpreter — the interpreter cannot resolve directory symlinks and junctions, so a link inside the repository that points outside it could pass the "strictly inside the repository" check. The hook therefore refuses, in that environment, any script whose path goes through such a link, and you get the confirmation card. The default `conductor` tier compares the exact recorded script path and is not affected. With Python 3.8 or newer, links are resolved and the check is exact. The same check also treats every cloud placeholder as a link: in that environment a workspace kept in a folder such as OneDrive may be confirmed every time under `path`.

### Honest boundaries

The `conductor` tier check runs only when the host actually raises the confirmation card (once you have picked "always allow in this session" for a script, the hook does not run again in that session). It is not a sandbox: what the workflow executes runs with your session's permissions. The scope check happens after the fact: acceptance and the completion guard compare the repository's Git facts against the blocks' declared ownership. When a guard cannot evaluate — not a git repository, a git failure — it lets the turn through and reports `ENFORCEMENT DEGRADED` on stderr.

## Documentation

- [Architecture](./docs/architecture.md): modules, task state, delivery identity, the guard, the resume carrier.
- [Troubleshooting](./docs/troubleshooting.md): blocked turns, reservations, on-demand workflow tools, paused workflows, quota stops, trust, agent models.
- [Decision record](./docs/decisions/ADR-001-v3-scope.md): why v3.0 removed the routing system.
- [Decision record](./docs/decisions/ADR-002-v3.1-roles-and-peak.md): why 3.1 retired the visual roles, restored the scout and skips peak hours.
- [Decision record](./docs/decisions/ADR-003-v3.2-single-entry-and-trust.md): why 3.2 has one entry, per-repository trust and fact-driven completion.
- [Changelog](./CHANGELOG.md). The v2 documentation and history live on the `archive/v2-docs` branch.

## Development

```bash
PYTHONUTF8=1 python3 -m unittest discover -s tests -p "test_*.py"
ruff check .
python3 scripts/smoke_plugin_load.py
```

There is no hosted CI — run the three commands above yourself before pushing. They do not cover acceptance inside the real ZCode host.

## License

MIT
