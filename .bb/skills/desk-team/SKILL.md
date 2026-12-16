---
name: desk-team
description: Run the Online Desk team workflow only for an explicit /desk-team or desk-team workflow request. Skip ordinary questions, edits and reviews.
---

Use the BB workflows skill and saved workflow named desk-team. Treat the remaining request as the goal. Select one action.

- plan produces a design without edits. Use this when execution intent is unclear.
- feature plans, implements, reviews and tests a feature.
- fix implements a well-scoped correction, reviews and tests it without a planner.
- review inspects the uncommitted diff without edits or tests. Default the goal to reviewing the current change if omitted.

For feature and fix, first check git status --porcelain --untracked-files=all. If nonempty, preserve all work and explain that the team needs an isolated clean checkout. Do not start workers. Inspect the origin permissionMode via bb thread show --self --json. Use team mixed with accept-edits, and codex with auto. For full, use mixed. Never change permissions or quietly substitute providers when the user explicitly selected a team. For plan and review use codex.

Validate with bb workflows validate --name desk-team. Pass name desk-team and args containing goal, action and team to the workflow tool once. For an explicitly requested continuation of a completed plan, use resumeRunId with the same goal and environment only if the checkout and requirements are unchanged. Report blockers and verification gaps. No automatic merges.
