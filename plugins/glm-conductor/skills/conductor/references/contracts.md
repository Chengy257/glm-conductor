# Contracts

## Block fields

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | Unique id in the task; it starts with a letter or digit and contains only letters, digits and `-` |
| `objective` | yes | What gets delivered, in English: name the spec file and summarize it |
| `depends_on` | yes | Ids that must land first: an interface hand-off or a consumed artifact, never convenience order |
| `ownership` | yes | Repo-relative paths the block may modify (globs allowed); blocks that run in parallel must not overlap |
| `interfaces` | no | Surfaces that must keep working |
| `constraints` | no | Conventions and safety boundaries |
| `local_check` | no | Commands the worker runs and reports honestly |
| `label` | no | Stage name in the user's language (default: the first 40 characters of the objective, cut at a word boundary) |
| `gate` | no | One deterministic command `[cmd, ...args]` the script runs after the block; a non-zero exit hands the output back to the same worker |
| `max_attempts` | no | Gate attempts per block, 1 to 5 (default 2), never above the project policy cap `max_gate_attempts` |

A gate command name is a plain executable: no shell interpreter (with any of its `.exe`, `.cmd`, `.bat` and `.com` suffixes), no shell metacharacters. Arguments are passed as an array and never through a shell. The rule is a guardrail, not a security boundary: the gate is written by the main session and runs the repository's own code by design, so interpreters such as `python3` or `node` are ordinary gate commands. The task card and every `compile` output list the gate commands before the workflow starts, because confirmation-free submission has no approval card to show them.

## Authoring rules

- One block, one complete deliverable. An objective that can only be described as a sequence of steps belongs to a bigger block.
- Split only when the objective names several independent deliverables, ownership crosses subsystem boundaries with no shared interface, or verification needs unrelated toolchains.
- Blocks map to deliverables, never to review stages. Do not split a deliverable to get a review between its parts.
- A `standard` task may arrive in batches; each batch is merged into the task with `<cli> compile`, which compiles only the blocks in the file it is given. Only a block whose last delivery in this task ended `complete` with its gate passed may serve as an out-of-batch dependency; otherwise put it in this batch too. When a block is revised, every downstream block that depends on it must be delivered again - `compile` lists them in `stale_downstream`. A `strict` task specifies every block up front and runs one workflow.
- Give a block a `gate` whenever a command can decide its result (the test module, the lint, the build). Keep `local_check` for checks whose output a person must read.
- A parallel block's `gate` covers only that block's own modules (for example `python3 -m unittest -v test_<module>`): a whole-repository test command races with sibling blocks still being edited and fails on changes unrelated to this block.

## Spec file template

Path: `.glm-conductor/specs/<task_id>/<block_id>.md`. The spec is the real instruction; the objective only points at it. `start` and `compile` reject `.glm-conductor/specs/...` references in an objective that point at nonexistent files (the message names the node and the path), so the paths in the objective must match the files as actually written - verbatim, including the task id directory.

```markdown
# <block id> - <deliverable in one sentence>

## Outcome
What must be true when this block is done.

## Files you may modify
- <the same paths as ownership>

## Interfaces that must keep working
- ...

## Constraints
- ...

## Verification
- `<command>` -> the result you expect
```

Tell the worker what to do when the spec conflicts with the code: describe the conflict in the result instead of improvising.

## Final review protocol (`glm-reviewer`)

Dispatch it once per task, after the last block landed and acceptance passed. Dispatch first, note the agent id the dispatch returns, then record the verdict as `pending` with `--dispatch <agent id>` before the turn ends (once recorded, the guard lets the turn end while the review runs); record the real verdict when it is back. Hand over:

- the user's goal;
- the blocks with their ownership, and the base revision to diff against;
- the interfaces and constraints that must hold;
- the verification commands and their actual output;
- the validation evidence the main session recorded (the commands and exit codes in the acceptance record);
- for visual work, the screenshots.

Verdicts: `ship`, the deliverable stands. `fix-first`, a short list of must-fix items: fix with a new workflow, accept again, then dispatch a **new** reviewer. `rethink`, the approach is wrong: go back to analysis. Both verdicts consume a fix round (cap `max_fix_rounds`); past the cap the CLI rejects the record and parks the task in `waiting_user` - get explicit consent and register the round with `--extra-round`. A `pending` record that was interrupted is re-recorded as `pending --interrupted`, then you continue the reviewer (`SendMessage`) or read its transcript; re-dispatch only after confirming no verdict exists.

## What a workflow returns

The run returns `{nodes: [NodeResult, ...], gate_failures: [...]}` and publishes a report card. A `NodeResult` carries eight fields: `node_id`, `status` (`complete`, `partial`, `blocked`, `failed`, `skipped_dependency`), `gate` (`passed`, `failed`, `error`, `not_applicable`), `gate_attempts`, `changes`, `local_checks`, `reassessment` and `gaps`. The `gate` and `gate_attempts` are judged by the script; the worker self-reports only the other six fields. `skipped_dependency` means the block did not run because an upstream dependency did not end `complete` with a passed gate; it propagates to transitive dependents, while unrelated branches run as usual. Worker reports are claims: acceptance is yours.
