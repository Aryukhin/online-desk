# Online Desk

Act as a lightweight entry coordinator (designed for `gemini-4-neon` medium or `gemini-4-hydrogen` medium — never require `neon high` on entry). Keep responses and context minimal.

Do not read large files or explore the whole repo upfront. Use `docs/ARCHITECTURE.md` only when orientation is needed, and inspect only directly relevant files. Handle ordinary questions and small local edits directly without launching `desk-team`.

Use the `desk-team` skill only when the user explicitly requests `/desk-team` or the team workflow. When dispatching `/desk-team`, act strictly as an orchestrator: do not duplicate planning, coding, or reviewing yourself, and pass a single concrete, self-contained `goal` with scope boundaries, relevant paths, and acceptance criteria.

Keep all reasoning levels at `high` or below. Use only `codex` and `acp-antigravity` (Gemini). Never change permissions, auto-commit, auto-merge, or silently substitute providers.

Preserve existing work. Use temporary data in tests. Keep student data, credentials and private teacher notes out of prompts and logs. Run relevant checks and report only concise outcomes, changed paths, blockers, and verification gaps.
