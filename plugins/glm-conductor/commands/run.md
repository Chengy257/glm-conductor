---
description: Run a deliverable with GLM Conductor - the main session analyzes, decides and accepts; a Flash workflow implements
argument-hint: <goal>
---

Initial request: $ARGUMENTS

Load the `glm-conductor:conductor` skill and run its loop from step [1] with this goal. When the request is empty, take the goal from the user's latest message; when that is not a deliverable either, ask once what to build.

Do not write implementation code in this session: analyze, write the block specs, hand implementation to a Flash workflow, then accept, review once, and close.
