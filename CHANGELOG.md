# Changelog

All notable changes to GLM Conductor are documented here. The 2.x history is preserved on the `archive/v2-docs` branch. In the entries below, `conductor` stands for the plugin's CLI, `python3 <plugin>/runtime/cli.py`.

## 3.0.0 - 2026-12-17

A new major version with a single orchestration loop. Not compatible with 2.x task ledgers.

### Changed

- The main session analyzes, decides, writes block specs and accepts; it never implements. Implementation and fixes go to a GLM-5.3-Flash workflow, in `standard` or `strict` assurance.
- The CLI is ten commands: `start`, `compile`, `launch`, `validate`, `review`, `finish`, `status`, `wake`, `config`, `doctor`. Every command prints one JSON line.
- `glm-reviewer` is the single final review of a task. A review is rejected while implementation is in flight; fix rounds are capped at `max_fix_rounds` (default 2), and a review past the cap parks the task for the user. `conductor review <task> <reviewer> pending` records that the review is running, so the turn may end while the reviewer works.
- `conductor finish <task> complete` succeeds only when the completion checks pass; `validate` and `review` require at least one workflow run.
- The worker model defaults to `account:bigmodel-individual-coding-plan/GLM-5.3-Flash$max` and can be overridden per task (`--model`, `--models`) or in the configuration files.
- Configuration files (`~/.glm-conductor/config.json`, `<repo>/.glm-conductor/config.json`) hold every default; `conductor config` reads and writes them.
- Task state has five states (`active`, `waiting_user`, `completed`, `cancelled`, `failed`), thirteen top-level keys and eight journal events.
- The Stop guard completes a task automatically when acceptance is fresh and the review is `ship`, and lets the main session end its turn while a workflow is still running.
- Main-session resume across quota stops is on by default with a budget of three, carried by a background command.

### Added

- `/glm-conductor:run <goal>` and `/glm-conductor:status`.
- Block fields `label` (the stage name in the user's language), `gate` (a command the workflow runs by itself) and `max_attempts`.
- The workflow script reports each block's result as soon as it lands, retries a failed gate with the same worker, and publishes a final report card.
- `conductor doctor`: interpreter, hooks, configuration, quota window and model overrides.
- `auto_approve_workflow` as a repository setting: `all` (default), `path`, `off`.

### Removed

- The routing system (`solo` / `delegate` / `audit` / `full`), the two-axis assessment, route declarations and reassessments.
- The launch interview, `workflow-model-select` and `worker-model-pin`.
- The direct-dispatch agents `conductor-scout`, `conductor-runner`, `conductor-impl`, `conductor-impl-flash`.
- The `orchestration`, `continuity` and `enforcement` skills and the `/glm-conductor:quota` command.
- The OS wake carrier, the quota report, the legacy task archiver and the phrase-lint validator (replaced by `tests/test_contracts.py`).
- Scheduled automations as a resume carrier: the host allows one per session for its whole lifetime.

### Fixed

- Confirmation-free workflow submission now works without a task in the ledger, and for inline and saved submissions, according to the repository setting.
- The task-level record of the `auto_approve_workflow` mode, which had no consumer, is gone.
- `compile` runs only the blocks in the file it is given; a later batch no longer re-runs blocks that already landed.
- A continue the user asks for no longer counts against the resume budget, and the task card lists the gate commands.
