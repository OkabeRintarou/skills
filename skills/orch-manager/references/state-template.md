# Orchestration State

> Manager planning state; the helper tracks dispatches in `.orch/tasks.json`. Keep under 100 lines.

## Goal
- Objective: <GOAL>
- Phase / Batch: <e.g. Batch A>
- Updated: <UPDATED>

## Panes
| Name | Pane ID | Role | Kind / Model / Effort / Context | Worktree / Branch | Status | Current Task |
| --- | --- | --- | --- | --- | --- | --- |
| manager | <pane-id> | orchestrator | <kind> / <model-id> / <effort> / <context> | main | active | - |
| watcher | - | watcher | - | main | stopped | - |
| worker-1 | - | implementer | <kind> / <model-id> / high / long | - | idle | - |

## Task Board
- [ ] T-01: <concise task title> (owner: -, depends: -)

## Review Gates
| Gate / unit | Candidate SHA | Blocking pane | review_round/cap | Cap reason | Phase | Report / open IDs |
| --- | --- | --- | --- | --- | --- | --- |
| - | - | - | 0/3 | - | - | - |

## Known Risks
- None. Keep up to eight High/unverified summaries here; spill to `.orch/known-risks.md`. Keep open Criticals in Review Gates.

## Active Decisions & Constraints
- Worker settings requested by the user: <e.g. reviewers = <kind> <model-id>, effort high, context long; or "none">
- <Keep only 3-5 currently active rules/gotchas; remove outdated ones.>

## Next Action
1. Run `<CLI> ensure-watcher` (idempotent), then dispatch T-01 via `<CLI> dispatch`.
