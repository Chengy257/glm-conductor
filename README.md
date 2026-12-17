# GLM Conductor

**English** | [简体中文](./README.zh-CN.md)

![Version](https://img.shields.io/badge/version-3.1.0-blue.svg)
![License](https://img.shields.io/badge/license-MIT-blue.svg)
![ZCode Plugin](https://img.shields.io/badge/ZCode-plugin-green.svg)
![Python](https://img.shields.io/badge/python-3.7%2B-blue.svg)

**A strong model plans and accepts; a Flash workflow implements.**

GLM Conductor is a ZCode plugin that keeps your main session (the strong model) on analysis, decisions and acceptance, and hands every line of implementation to a GLM-5.3-Flash workflow compiled from a static block list. It adds the few deterministic guarantees a prompt cannot give: one writer per repository, changes stay inside the declared files, acceptance is bound to the exact change it verified, and a task cannot be declared done without them.

> Design goal: lightweight semantic orchestration. Conductor owns the loop (analyze, decide, implement, accept, review once, close); ZCode owns execution (workflow runs, subagents, scheduling). It is not a second workflow engine, task scheduler or quota control plane.

---

## How it works

```text
/glm-conductor:run <goal>

[1] analyze     main session: reads the code, asks only when the goal is ambiguous
[2] decide      main session: block specs + task card  -> conductor start
[3] implement   Flash workflow: conductor compile -> CreateWorkflow -> conductor launch
[4] accept      main session: reads the full diff, re-runs verification -> conductor validate
[5] review      glm-reviewer, once, after all implementation -> conductor review
[6] close       the Stop guard completes the task when [4] and [5] are recorded
```

| The main session does | The main session never does |
|---|---|
| Resolve ambiguity, decide the design, split the work into blocks, write the specs | Edit a delivered file; fixes go to a workflow too |
| Read the diff, re-run the checks, record acceptance | Review between blocks, or run a reviewer again without a fix round in between |
| Adjudicate the final review and close the task | Create a task for a question that changes nothing |

Each block is one deliverable with a spec, the files it may touch, and optionally a **gate**: a command the workflow runs by itself. A failing gate hands its output back to the same worker for a bounded retry, so a broken build is caught inside the run instead of at the end of it.

In the examples below, `conductor` stands for `python3 <plugin>/runtime/cli.py`.

---

## Highlights

- **One loop, no routing.** No launch interview and no route matrix: every change follows the same six steps. The only knob is assurance. `standard` (default) delivers in batches; `strict` specifies every block before any implementation and always runs the final review.
- **Review once.** `glm-reviewer` runs a single final review after the last block lands and you have accepted. The CLI rejects a review record while implementation is still in flight, and caps fix rounds at two.
- **Deterministic completion guard.** When the main session ends a turn, a Stop hook checks every active task: the repository write reservation, at least one workflow run, the block ownership, whether the acceptance record still matches the current change, and the final review. All pass: the task is completed automatically. Anything missing: the turn is blocked with one reason.
- **Resume across quota stops.** `conductor start` arms a background timer for the next quota reset. When the 5-hour cap cuts the session, the timer wakes it and the task resumes from repository facts, up to `max_resumes` (default 3) times. The timer does not fire inside a peak window (by default Monday to Friday, 14:00 to 18:00 UTC+8, when the provider counts usage twice): a resume that would land there waits until the window ends.
- **Confirmation-free workflow submission.** One repository setting, `auto_approve_workflow` (`all` by default), lets the workflow start without an approval card. The task card lists every gate command before the run starts.
- **Cost by default, override when needed.** Workers run on `GLM-5.3-Flash` at the `max` reasoning level. `--model <provider/model[$level]>` or `conductor config set worker_model ...` picks any model your ZCode account can address.
- **A cheap scout for wide reads.** During analysis the main session can hand one bounded question to `conductor-scout`, a read-only `GLM-5.3-Flash` agent that answers with `file:line` citations, writes nothing and runs no command.
- **Zero third-party dependencies.** Python 3.7+ standard library only, hardened for Windows and POSIX.

---

## Requirements

- **ZCode 4.2 or newer** (dynamic workflows, background commands and the `PermissionRequest` hook were verified on 4.2.1).
- A ZCode account with GLM models configured (a GLM Coding Plan works out of the box).
- **Python 3.7+** with `python3` on `PATH`. On Windows, when only `python.exe` exists, create a `python3.exe` alias; see [troubleshooting](./docs/troubleshooting.md).

## Installation

1. Open your workspace in ZCode.
2. Go to **Settings → Plugins → Create → Add plugin marketplace**.
3. Enter `https://github.com/Chengy257/glm-conductor`.
4. Install **glm-conductor** from the **Personal** section.
5. Start a **new session** so the skill, the commands and the hooks take effect.

For development, clone the repository and add its root (the folder that holds `marketplace.json`) as a local marketplace.

## Quick start

In a new session:

```text
/glm-conductor:run add a --dry-run flag to the export command
```

That is the whole entry. The main session reads the code, shows a task card and runs the loop. You are asked only for an ambiguity that changes what gets built, a destructive scope, or a model outside your default provider. When the work is done you get the final review's verdict. To see where a task stands at any time:

```text
/glm-conductor:status
```

---

## Configuration

Defaults live in the plugin. Override them per user (`~/.glm-conductor/config.json`) or per repository (`<repo>/.glm-conductor/config.json`). The main session can change them for you: say "use deepseek flash for this repository" and it runs `conductor config set worker_model <id>`.

| Key | Default | Meaning |
|---|---|---|
| `worker_model` | `account:bigmodel-individual-coding-plan/GLM-5.3-Flash$max` | Workflow workers: `provider/model`, optional `$level` (`low`, `high`, `max`) |
| `auto_resume` | `true` | Arm a resume timer when a task starts |
| `max_resumes` | `3` | Automatic resumes per task; a manual continue never counts |
| `wake_grace_minutes` | `5` | Minutes after the quota reset before the timer fires |
| `skip_peak_hours` | `true` | Never fire the resume timer inside a peak window; wait until it ends |
| `peak_days` | `[1, 2, 3, 4, 5]` | Days of the peak windows, 1 for Monday to 7 for Sunday |
| `peak_windows` | `[["14:00", "18:00"]]` | Peak windows in UTC+8, each `["HH:MM", "HH:MM"]` inside one day |
| `auto_approve_workflow` | `all` | `all` (in-repository script files, inline and saved submissions), `path` (in-repository script files only) or `off` |
| `assure` | `standard` | `standard` or `strict` |
| `final_review` | `true` | Run one `glm-reviewer` review per task |
| `max_fix_rounds` | `2` | Fix rounds allowed after a `fix-first` verdict |

## CLI

`python3 <plugin>/runtime/cli.py <command> [--repo <path>]` prints one JSON line and exits 0 on success, 2 when a request is rejected (`error` says why) or 1 on a runtime failure. The plugin directory is `~/.zcode/cli/plugins/cache/glm-conductor/glm-conductor/<version>/`.

| Command | Does |
|---|---|
| `start <task> "<goal>" --blocks <file>` | Create the task, apply the defaults, arm the resume timer, print the task card |
| `compile <blocks.json> --task <task>` | Merge the blocks into the task and write the workflow script |
| `launch <task> <run_id>` | Take the repository write reservation and record the run |
| `validate <task> <passed\|failed>` | Record your acceptance, bound to the exact change |
| `review <task> <reviewer> <verdict>` | Record the final verdict: `ship`, `fix-first` or `rethink` |
| `finish <task> <complete\|fail\|cancel>` | End the task, release the reservation, stop the timer; `complete` succeeds only when the completion checks pass |
| `status [<task>]` | Tasks, write reservation, effective configuration |
| `wake <task> [--resume\|--wait\|--armed <id> --wake-at <iso>]` | Resume decision and accounting |
| `config <get\|set\|list> [--user]` | Read or change the defaults |
| `doctor` | Interpreter, hooks, configuration, quota window, peak window, model overrides |

## Safety

With `auto_approve_workflow` set to `all`, workflow scripts and the gate commands they declare run without an approval card. The task card and every `compile` output list the gate commands before the run starts; a script file must lie inside the repository, and a gate command name must be a plain executable (no shell, no shell metacharacters). Set the key to `off` to approve every submission yourself.

## Documentation

- [Architecture](./docs/architecture.md): modules, task state, the guard, the resume carrier.
- [Troubleshooting](./docs/troubleshooting.md): blocked turns, stale reservations, paused workflows, quota stops.
- [Decision record](./docs/decisions/ADR-001-v3-scope.md): why v3.0 removed the routing system.
- [Decision record](./docs/decisions/ADR-002-v3.1-roles-and-peak.md): why 3.1 retired the visual roles, restored the scout and skips peak hours.
- [Changelog](./CHANGELOG.md). The v2 documentation and history live on the `archive/v2-docs` branch.

## Development

```bash
PYTHONUTF8=1 python3 -m unittest discover -s tests -p "test_*.py"
ruff check .
```

## License

MIT
