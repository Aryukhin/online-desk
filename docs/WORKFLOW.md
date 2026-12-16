# Working on Online Desk in BB

Use the pinned Questions & coordination thread for everyday questions. The model selected in a thread answers each message there. Keep this conversation brief. Start a fresh GPT-6 Luna Low thread for an unrelated topic if the existing conversation has grown large.

## Choosing a command

Type the command in BB chat. For ordinary questions or small local edits, just describe the task. No workflow is needed.

| Example | Workers before any repair |
| --- | --- |
| `/desk-team review Check the current homework diff for regressions` | One independent Sol reviewer |
| `/desk-team plan Design student notifications` | One Astra architect |
| `/desk-team fix Correct the homework deadline display` | Developer, reviewer and QA |
| `/desk-team feature Add an unread count for homework` | Architect, developer, reviewer and QA |

Planning and review are read-only instructions. Workers still have the permissions of the originating thread. Review covers uncommitted changes, including relevant new files. A plan does not start implementation. For a known feature, use feature directly to avoid planning twice. To reuse a plan, request continuation with its completed run ID in the same unchanged environment. BB can reuse the matching plan call.

## One thread per substantial feature

1. In this project, create a thread in a fresh Worktree from a revision containing the project workflow files. Select GPT-6 Luna Low and **accept-edits** for Gemini development. The feature thread coordinates the work and reports results.
2. In a fresh checkout, create the ignored virtual environment with `python3 -m venv .venv` (Python 3.11+) and run `.venv/bin/python -m pip install -r requirements.txt`. UI checks also require Chrome and `.venv/bin/python -m pip install playwright`.
3. Give the command a concrete goal, constraints and observable success criteria. Keep the checkout clean for feature and fix. The developer handles ordered tasks sequentially in one context. Review and QA then work in parallel.
4. Inspect the reported evidence and final diff. Blocked checks stop work. A failed check allows one repair and a fresh pair of checks. Merge manually when satisfied and archive the feature thread.

| Role | Mixed team | Codex team |
| --- | --- | --- |
| Architect | GPT-6.3 Astra High | GPT-6.3 Astra High |
| Developer | Gemini 4 Neon High | GPT-6.2 Sol Medium |
| Independent reviewer | GPT-6.2 Sol Medium | GPT-6.2 Sol Medium in a fresh session |
| QA | Gemini 4 Hydrogen Medium | GPT-6 Luna Medium |

The skill chooses Codex for an auto thread because BB passes the same permission mode to workflow workers. Antigravity requires accept-edits or full. New threads can inherit different settings, so check the model and permissions when creating one. The reasoning limit here applies to the configured roles.

## Maintenance

The saved workflow is `.bb/workflows/desk-team.js`. Role prompts live with their calls. Validate the workflow in BB with `bb workflows validate --name desk-team`. Run offline routing tests with `node --test .bb/tests/desk-team.test.cjs`. The tests simulate workers, without calling providers. For code ownership and the test map, see [Architecture](ARCHITECTURE.md).
