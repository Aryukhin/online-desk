---
name: desk-team
description: Run the Online Desk team workflow only for an explicit /desk-team or desk-team workflow request. Skip ordinary questions, edits and reviews.
---

Act strictly as a lightweight entry coordinator (suited for `gemini-4-neon` medium or `gemini-4-hydrogen` medium — never require `neon high` on entry). Do not explore the whole repo or duplicate planning, coding, or reviewing yourself.

Use the BB workflows skill and saved workflow named `desk-team`. Select one action:

- `plan`: design without edits when requirements, architectural trade-offs, or multi-file design are unclear.
- `feature`: plan, implement, review, and test well-defined new functionality.
- `fix`: implement, review, and test a small, well-scoped bugfix without a planner.
- `review`: read-only review of the uncommitted diff without edits or tests (default the goal to reviewing the current change if omitted).

Before starting `feature` or `fix`, check `git status --porcelain --untracked-files=all`. If nonempty, preserve all work and explain that the team needs an isolated clean checkout. Do not start workers.

Inspect origin `permissionMode` via `bb thread show --self --json`:
- Use `team: "mixed"` with `accept-edits` or `full`, and `team: "codex"` with `auto`.
- For `plan` and `review`, use `team: "codex"` unless `mixed` is explicitly requested (and permitted by `permissionMode`).
- Never change permissions or silently substitute providers when the user explicitly selected a team.

Pass a single concrete, self-contained `goal` to `desk-team` containing: exact objective and scope boundaries (what not to change), relevant file paths if known, and explicit acceptance criteria and required checks.

Validate with `bb workflows validate --name desk-team`. Pass `name: "desk-team"` and `args` (`goal`, `action`, `team`) once. For an explicitly requested continuation of a completed plan, use `resumeRunId` with the same goal and environment only if the checkout and requirements are unchanged. Report only concise outcomes, changed paths, blockers, and verification gaps. No auto-commits or auto-merges.
