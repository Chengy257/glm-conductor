# Changelog

All notable changes to GLM Conductor are documented here. The 2.x history is preserved on the `archive/v2-docs` branch. In the entries below, `conductor` stands for the plugin's CLI, `python3 <plugin>/runtime/cli.py`.

## 3.1.0 - 2026-12-17

### Added

- Automatic resumes skip peak hours by default. The provider counts usage twice from Monday to Friday, 14:00 to 18:00 (UTC+8); a resume timer that would fire inside a peak window now fires after it. `skip_peak_hours` (default `true`), `peak_days` and `peak_windows` are configuration keys, and `conductor doctor` says when the current time is inside a peak window. The six-hour limit still measures the distance to the reset; a skipped window can make the sleep longer than six hours.
- `conductor-scout`, a read-only Flash agent the main session dispatches during analysis for wide read-only investigation. It answers with `file:line` citations, writes nothing and runs no command.

### Changed

- After a `fix-first` or `rethink` verdict the guard reason, the recovery hint and the status command say what happens next: fix blocks or a new analysis, a new workflow, then a new reviewer. They no longer say "dispatch `glm-reviewer`" for a review that already happened.
- The auto-approve hook abstains when a configuration file carries an unknown key, or exists but cannot be opened. Before, the first was treated as not configured and the second as absent.
- `wake <task>` returns no timer for a task that waits for the user, `wake --armed` refuses such a task, and the read-only `wake` answers `terminal` for a finished task.

### Removed

- `visual-implementer` and `visual-reviewer`. The main model reads images itself: capture the screenshots in the main session, name their paths in the block spec and in the reviewer's input, and read them yourself at acceptance.

### Fixed

- The Stop hook fails open again when the runtime cannot be imported: it reports `ENFORCEMENT DEGRADED` and exits 0.
- Documentation and comments that no longer matched the code: `runtime/completion.py` is listed in the architecture, the resume carrier section explains the peak rule, stale counts were removed, and a duplicate message constant and two dead test fragments are gone.
- A committed test now runs the real `conductor review <task> <reviewer> pending` command and then the real Stop hook, so the pending pass is covered end to end.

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
