---
description: Show GLM Conductor tasks - status, next action, write reservation, effective configuration
---

The CLI path is `<cli>` in the `glm-conductor:conductor` skill; load that skill first when it is not loaded. Run `<cli> status --repo <working directory>`.

Present, in the user's language and with nothing the output does not contain:

1. every unfinished task: id, goal, status, number of workflow runs, whether acceptance and the final review are recorded, the resume budget used (`resume.count` of `resume.max`) and its wake state;
2. the next action per task: no runs yet, write the block specs then compile and launch; runs newer than acceptance, wait for or read the workflow result then validate; acceptance fresh without review, dispatch `glm-reviewer` once; review `ship`, finish;
3. the write reservation holder, when there is one;
4. corrupt task directories, named;
5. the effective configuration, and how it differs from the defaults.

Then stop. Do not start, resume or finish anything unless the user asks.
