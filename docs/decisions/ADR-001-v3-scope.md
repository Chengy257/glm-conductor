# ADR-001: the v3.0 scope

Status: accepted, 2026-12-16. Owner: Chengy257.

## Context

The 2.x line was built against ZCode 3.14. By 4.2.1 the host had changed under it, and the ledger of real use said the same thing as the code review:

- Every measured task chose manual continuity. The quota-resume machinery, about a third of the runtime, was used close to never.
- 83 percent of tasks took the `full` route. A routing system that is almost always answered the same way is a question without a decision.
- The launch interview asked four questions before any work started, every time.
- Confirmation-free submission only worked for tasks in the ledger with a path-type script under two directories. With no task alive, the user was asked to confirm even after saying not to.
- The main model spent its turns implementing, which is what the Flash tier is for.

## Decision

1. **One loop.** The main session analyzes, decides, writes the block specs, accepts and adjudicates the final review. It never implements. Implementation, and fixes, go to a Flash workflow.
2. **No routing.** The `solo` / `delegate` / `audit` / `full` matrix, the two axes and the direct-dispatch chain are removed. The only knob is assurance: `standard` delivers in batches, `strict` specifies every block first and always reviews.
3. **Review once.** `glm-reviewer` runs after the last block has landed and acceptance has passed. The CLI rejects a review while implementation is in flight and caps fix rounds at two.
4. **Defaults first.** The user is asked only for an ambiguity that changes what gets built, a destructive scope, or a model outside the default provider.
5. **A new major version.** No compatibility with 2.x ledgers; 3.0.0 starts clean.
6. **Evergreen documentation only.** Process documents move to the `archive/v2-docs` branch.
7. **Resume stays, with a budget.** Automatic resume of the main session across quota stops is on by default with `max_resumes = 3`.
8. **Quota detection is minimal.** One observation, `{status, remaining_percent, reset_at}`. The project does not depend on or maintain a separate quota clock.
9. **Confirmation-free submission is a repository setting.** `auto_approve_workflow`: `all` (default), `path` or `off`. It does not depend on a task.
10. **The worker model has a default and an override.** `GLM-5.3-Flash` at the `max` reasoning level; any `provider/model[$level]` the account can address may be chosen explicitly.

## Host facts the design rests on

Verified on ZCode 4.2.1 in December 2026.

- Only workflows resume by themselves after a usage cap. The main session does not, so its resume has to be armed beforehand.
- A session can create one automation for its whole lifetime. A chain of scheduled wakes cannot work; the carrier is a background command, which wakes an idle session when it exits.
- `CreateWorkflow` always asks for confirmation; a `PermissionRequest` hook can answer it.
- The model of an agent is decided by the host settings first, then by the agent's frontmatter, then by the session model.
- A dynamic workflow's script can call `report`, `artifact`, and `world.run` with a literal command name.

## Consequences

- The runtime and hooks went from about 13,200 to about 10,700 lines, the CLI from 27 to 10 commands, agents from 7 to 3, skills from 3 to 1 (2,006 to 210 lines of prompt), task states from 7 to 5 and journal events from 11 to 8.
- One fixed cost stays: a single-block workflow costs about 28,000 Flash tokens and about a minute. It buys the host's automatic resume, the salvage of reported results, a visible stage graph and deterministic gates.
- The quota subsystem keeps two providers with their own HTTP and credential handling, about 2,000 lines for one observation. Slimming it is a candidate for a later release.
- The resume timer does not survive an application restart; the session-start recovery context is the fallback.
- `visual-implementer` and `visual-reviewer` are unchanged.
