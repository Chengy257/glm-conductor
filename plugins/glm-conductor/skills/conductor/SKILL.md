---
name: conductor
description: GLM Conductor v3 orchestration. The main session analyzes, decides, writes block specs and accepts the result; Flash workflows implement. Use for /glm-conductor and any request to build, change, fix or review a deliverable with Conductor.
---

# GLM Conductor

## Who does what

The main session (you) owns the outcome and never writes implementation code.

| You do | You never do |
|---|---|
| Read the code, resolve ambiguity, decide the design, split the work into blocks, write the block specs | Edit a delivered file; implementation and fixes both go to a Flash workflow |
| Inspect the full diff, re-run the verification commands, record acceptance | Review between blocks, or run a reviewer again without a fix round in between |
| Adjudicate the final review and close the task | Create a task for a question that delivers no change |

ZCode owns execution (workflow runs, subagent lifecycle, scheduling); Conductor owns the semantic loop below.

## The loop

```
[1] analyze     read the code; read-only reconnaissance with conductor-scout
[2] decide      block specs + block list -> <cli> start -> show the task card
[3] implement   <cli> compile -> <cli> reserve --batch <k> -> CreateWorkflow(path) -> <cli> launch <run> --batch <k> -> end the turn
[4] accept      read the full diff, re-run verification -> <cli> validate passed
[5] review      glm-reviewer, once, after all implementation -> <cli> review <verdict>
[6] close       the Stop guard completes the task when [4] and [5] are recorded
```

`<cli>` is `python3 <skill base>/../../runtime/cli.py`; the skill base is the directory named in the "Base directory for this skill" line. Every command takes `--repo <path>` (default: the working directory), prints one JSON line, and exits 0 on success, 2 when the request is rejected (`error` says why), 1 on a runtime failure. `<cli> status` shows tasks, the write reservation and the effective configuration; `<cli> config get|set` reads or changes the defaults; `<cli> doctor` diagnoses the environment.

## When to create a task

Create a task for anything that delivers a change to the repository. Do not create one for a question, an explanation, or a read-only investigation.

## [1] Analyze

- Read what the goal touches. For a sweep across many files, hand `conductor-scout` one bounded question: it is read-only and answers with `file:line` citations. Read the key files yourself, and run commands such as the tests yourself.
- Ask the user in one round, and only for: an ambiguity that changes what gets built; a destructive or irreversible scope; or a model outside the default provider. Everything else takes the defaults.
- `standard` assurance (default): analyze far enough to specify the first batch. `strict`: finish every analysis and specify every block before any implementation starts.

## [2] Decide

1. Write one spec file per block: `.glm-conductor/specs/<task_id>/<block_id>.md` (a bookkeeping directory: not delivered, invisible to the change identifier). Block fields and the spec template are in `references/contracts.md`. Start from a clean working tree, or declare the files you are already changing inside some block's ownership: the Stop guard compares the whole working tree.
2. Write the block list: `{"task_context": {"task_ref": "<task_id>", "goal": "<goal>", "repository": "."}, "nodes": [...]}`.
3. `<cli> start <task_id> "<goal>" --blocks <blocks.json> [--assure strict] [--no-review] [--model <id>] [--models <path>]`. Show the `task_card` to the user verbatim.
4. If `wake.action` is `background`: run `wake.command` with Bash in background mode, then `<cli> wake <task_id> --armed <background task id> --wake-at <wake.wake_at>`. This is the resume timer; see "Waiting and resuming".

The wake line the timer prints is a full command (`<cli> wake <task_id> --resume --carrier <id> --repo <path>`); run it verbatim — the CLI counts a resume only from the carrier it armed.

## [3] Implement

- `<cli> compile <blocks.json> --task <task_id>` merges the blocks into the task and writes a workflow script for the blocks in that file only (default `.glm-conductor/workflow-<task_id>-<k>.ts`, `k` the batch number); blocks that landed in an earlier batch are not run again. Show the output's `gates` to the user before submitting.
- Take the write reservation first: `<cli> reserve <task_id> --batch <k>`; nothing may be submitted without it. Load the `dynamic-workflows` skill, then `CreateWorkflow(path=<script>, subagent_model=<the task's worker_model>)`. Submit by `path` only.
- As soon as the run id exists: `<cli> launch <task_id> <run_id> --batch <k>`. When the submission returns no run id (error, interruption): `<cli> reserve <task_id> --batch <k> --unknown`, then verify with ListWorkflowRuns before anything else — bind the run you find, release only when you are sure none was started. Then end the turn; the host wakes you with the completion notification.
- On the completion notification, write the per-block results to a JSON file ({ "<block id>": { "status": "…", "gate": "…" } }) and record the facts: `<cli> result <task_id> --batch <k> --run <run_id> --state completed --source workflow_reported --blocks <file>`. Read the state yourself from GetWorkflowRun? Use `--source host_observed`. No facts at all: `--state unknown --source unknown`. Never presume a result.
- A block that returns `partial` or `blocked` is a spec problem: find the cause, refine that block's spec, hand it to a new workflow. Do not compare blocks with each other and do not call a reviewer here.

## [4] Accept

- Read the whole diff yourself. Check that every changed path is inside the blocks' ownership, then re-run the verification commands.
- When the user asks for a commit, commit before `validate`: the acceptance record is bound to the repository state including HEAD. Never commit between `validate` and the end of the task.
- `<cli> validate <task_id> passed --summary "<what you verified>" --commands "<exit code> <command>" ...` (--evidence static_only for a delivery with no gate that must really run). On failure: `<cli> validate <task_id> failed`, write fix blocks, go back to [3].

## [5] Review: once, after all implementation

- Only when every block has landed and [4] passed, record `<cli> review <task_id> glm-reviewer pending` (the guard then lets the turn end while the review runs), then dispatch `glm-reviewer` with the input listed in `references/contracts.md`.
- `<cli> review <task_id> glm-reviewer <ship|fix-first|rethink> --findings "<findings>"`.
- `fix-first`: write fix blocks, go back to [3], accept again, then dispatch a **new** `glm-reviewer`. At most `max_fix_rounds` rounds (default 2); when the CLI refuses with the round cap it also parks the task in `waiting_user`: stop the timer its `wake` names, tell the user, and on their go-ahead run `<cli> wake <task_id> --resume` before going back to [1]. `rethink`: go back to [1]. Never report completion on `fix-first` or `rethink`.

## [6] Close

With fresh acceptance and a `ship` review (or `--no-review`), the Stop guard completes the task the moment you end the turn. Otherwise: `<cli> finish <task_id> fail|cancel`. When the output's `wake.action` is `stop`, stop that background task (best effort).

## Waiting and resuming

- The resume timer is a background `sleep`; when it exits, the host wakes you with a line starting `[glm-conductor wake] task <task_id>`. Follow the wake-turn table in `references/runbook.md`; the wake line already carries `--resume` and the carrier id. On `waiting_user` reply with one line and wait: a continue the user asks for never counts against the budget. On `budget_exhausted` (the task is active and the automatic budget is spent) run `<cli> wake <task_id> --wait`, then tell the user. The timer never fires inside a peak window unless `skip_peak_hours` is off; the arm output then carries `skipped_peak`.
- You need the user, or they asked to pause: `<cli> wake <task_id> --wait`, then end the turn. They say continue: `<cli> wake <task_id> --resume`.
- Recovery after a restart, guard behaviour and troubleshooting: `references/runbook.md`.
- To hand the task to another session or machine: `<cli> handoff <task_id>` (read-only; prints Markdown, or JSON with `--json`; it changes no delivery state and backs up no files).

## Visual work

Frontend and UI deliverables follow the same six steps with the same worker and the same reviewer. Capture the screenshots yourself, name their paths in the block spec and in the input you hand to `glm-reviewer`, and read them yourself at acceptance.
