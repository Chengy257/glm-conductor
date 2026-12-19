# Changelog

All notable changes to GLM Conductor are documented here. The 2.x history is preserved on the `archive/v2-docs` branch. In the entries below, `conductor` stands for the plugin's CLI, `python3 <plugin>/runtime/cli.py`.

## 3.2.0 - 2026-12-18

### Added

- `/glm-conductor` is the single entry. Type it with a goal to start a deliverable, or with nothing to see the current task and its next step; status, pause, resume, cancel, handoff export and configuration stay plain chat in the input box.
- Run facts instead of presumptions. `conductor result` records each run's state (`running`, `completed`, `errored`, `stopped`, `unknown`), the stop reason of a stopped run (`user`, `model`, `provider`, `interrupted`, `superseded`), where the fact came from (`host_observed`, `workflow_reported`, `agent_attested`, `unknown`) and a per-block `status` plus `gate` outcome.
- Eleven next-step values (`await_submit`, `verify_submit`, `running`, `unknown`, `await_accept`, `await_review`, `review_pending`, `review_verify`, `waiting_user`, `ready_to_finish`, `terminal`) derived from recorded facts and shown the same way by `conductor status`, `doctor`, `wake` and the session-start summary. A task created by 3.1 or earlier is displayed read-only with a hint to migrate by hand; every write refuses it.
- New configuration keys: `scout_model` / `reviewer_model` (`null` = follow the agent's frontmatter or the session model), `trusted_workspaces` (user-level only), `max_parallel_workers` (`null` = nothing passed to the host), `max_gate_attempts` (5), `max_workflow_runs` (`null` = unlimited), `allow_real_execution` (`true`), `allow_downloads` / `allow_hpc_submit` (`false`), `git_commit` / `git_push` / `git_merge` (`true` / `false` / `false`), `spec_required` (`false`). `conductor config trust on|off|list` manages the confirmed workspaces.
- `conductor handoff`: a read-only export of a task so another session or machine can pick up the next step without the original chat.

### Changed

- The write reservation is taken before the submission, not at launch. `conductor reserve` reserves the batch; the submission then ends in exactly one recorded outcome — `accepted`, `rejected` or, when the result never arrived, `unknown` to verify before anything else; `conductor launch` only binds the run afterwards.
- `conductor reserve ... --rejected` records a submission the host or the user refused (no run exists); `--release` now clears a previously unknown outcome.
- `conductor finish fail|cancel` is refused while a batch's submission outcome is unknown.
- A task that waits for the user (`waiting_user`) dispatches nothing: `reserve` is refused and the hook does not approve its reserved scripts.
- Re-running `conductor reserve` restores a lost writer guard: the task state is unchanged while the batch is still reserved, and this also works when the batch already carries a run; when the record is held by a task that has already ended, the next `reserve` clears the leftover automatically — also when the workspace is a subdirectory of the repository.
- The default `conductor` tier no longer approves the script of a batch whose submission outcome is unknown: verify first — bind the run you find with `launch`, and release with `reserve --release` only after confirming none was started.
- A verdict recorded on the same delivery as an earlier `fix-first` / `rethink` is refused.
- The `path` tier refuses scripts reached through a directory link or junction on Windows with Python 3.7.
- Acceptance and the final review are bound to a Git delivery identity: HEAD, branch and the committed, index, worktree and untracked layers as Git-native facts. A change that leaves the declared block scope is now caught even after it was committed, and any Git-visible change — a commit, a mode flip, a rename — stales the record.
- The completion guard decides on facts. A run with no state fact (`unknown`) is never treated as finished; a stopped run must carry its real stop reason; an unconfirmed cancellation with batches still out is blocked. Timestamps are display and diagnostics only.
- `rethink` counts toward the fix-round budget like `fix-first` (redoing the analysis is not free). When the cap is hit the task parks for you, and `conductor review ... --extra-round` is the explicit authorization that buys one more round.
- The wake line carries a carrier id (`conductor wake <task> --resume --carrier <id>`): only the timer the task armed counts a resume, so a stale timer or a duplicate completion notification is not billed.
- The default of `auto_approve_workflow` is `conductor`: an untrusted workspace sees one confirmation card for the first submission, and after you confirm, only the exact scripts recorded by reserved batches of unfinished tasks are approved. A repository file can lower the tier but never raise it above what you set at user level; an explicit user-level `off` always asks.
- Task state has exactly fifteen top-level keys; the run facts, policy, roles and frozen configuration live in `batches`, `policy` and `roles`. The workflow script reports a two-layer result per block (`status` plus `gate`) and a failed gate is retried with the same worker up to the block's `max_attempts`.
- The plugin no longer passes a concurrency limit to the host by default (`max_parallel_workers` is `null`); set it to a number to send `max_concurrency`.

### Fixed

- The CI workflow is back: the unit suite and lint run on ubuntu and windows runners for every push.
- A gate command that cannot even start (spawn failure, timeout) no longer reads as a fake success: the block is `failed` with `gate: "error"` and the run's output names the cause.
- An invalid tier value in any configuration file is now a clear `ConfigError` naming the key and the allowed tier order, instead of an opaque failure at use time.
- `conductor status` shows a run's stop segment only when the run actually stopped.
- After a task closes, a timer that was already stopped no longer reads as armed: `resume.wake_state` is cleared to `none` in the same transaction that applies the terminal status.
- `conductor config get <key>` reports the source of the effective value.
- `conductor start` and `compile` reject `.glm-conductor/specs/...` references in an objective that point at nonexistent files (the message names the node and the path).
- The default stage label cuts the objective at a word boundary within the first 40 characters.
- The skill text now states the model-id quoting rule, the final-review dispatch order, the reservation release scope on cancel and the gate scope of parallel blocks.
- The writer guard: re-running `conductor reserve` restores a missing reservation; a leftover record of an ended task is cleared by the next `reserve`; the guard is released before the closing journal event is appended.
- The permission hook reads its input as UTF-8 (non-ASCII workspace or script paths no longer force a card on Windows) and does not approve the script of a batch whose run is in flight.
- The task card reports trust against the opened workspace directory (the root the hook compares).
- `compile` refuses to overwrite a script path an earlier batch already uses; the handoff's Roles section says "inherits the session model (not pinned)" for unpinned roles; the worker's ask text states the attempt count after the policy cap.

### Removed

- The two 3.1 slash commands, `run` and `status`. `/glm-conductor` is the one entry that does both.
- The `change_id` identity and the run-association documents. Delivery identity is Git-native facts, and the run id lives on the batch that reserved it.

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
