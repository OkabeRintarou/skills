# Orchestration State

> Manager planning state; the helper tracks dispatches in `.orch/tasks.json`. Keep under 100 lines.

## Goal
- Objective: <GOAL>
- Phase / Batch: <e.g. Batch A>
- Updated: <UPDATED>

## Panes
| Name | Pane ID | Role | Model | Worktree / Branch | Status | Current Task |
| --- | --- | --- | --- | --- | --- | --- |
| manager | - | orchestrator | light | main | active | - |
| watcher | - | watcher | - | main | stopped | - |
| worker-1 | - | implementer | heavy | - | idle | - |

## Task Board
- [ ] T-01: <concise task title> (owner: -, depends: -)

## Active Decisions & Constraints
- <Keep only 3-5 currently active rules/gotchas; remove outdated ones.>

## Next Action
1. Check the watcher pane, then start it if needed; dispatch T-01 via `<CLI> dispatch`.
