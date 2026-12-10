# Orchestration State

> Manager planning state; the helper tracks dispatches in `.orch/tasks.json`. Keep under 100 lines.

## Goal
- Objective: <GOAL>
- Phase / Batch: <e.g. Batch A>
- Updated: <UPDATED>

## Panes
| Name | Pane ID | Role | Kind / Model / Effort / Context | Worktree / Branch | Status | Current Task |
| --- | --- | --- | --- | --- | --- | --- |
| manager | - | orchestrator | - | main | active | - |
| watcher | - | watcher | - | main | stopped | - |
| worker-1 | - | implementer | codex / gpt-6.2-sol / high / long | - | idle | - |

## Task Board
- [ ] T-01: <concise task title> (owner: -, depends: -)

## Active Decisions & Constraints
- Worker settings requested by the user: <e.g. reviewers = copilot gemini-4-carbon, effort high, context long; or "none">
- <Keep only 3-5 currently active rules/gotchas; remove outdated ones.>

## Next Action
1. Run `<CLI> ensure-watcher` (idempotent), then dispatch T-01 via `<CLI> dispatch`.
