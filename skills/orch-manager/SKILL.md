---
name: orch-manager
description: "Stateless multi-pane Manager orchestration workflow for Herdr + Copilot/Codex/Claude. Use when managing worker panes, dispatching batch tasks, running /clear without losing task state, or resuming work from .orch/STATE.md."
---

# Stateless Multi-Pane Manager (`orch-manager`)

Keep the Manager pane lightweight, stateless, and safe to `/clear` at any time.
Durable task state lives in `.orch/STATE.md`, `.orch/tasks.json`, and `.orch/reports/`.

## Locating the Helper CLI (`herdr-orch-watch`)

Resolve the helper command in this order (do **not** assume `scripts/` exists under `$PWD`):
1. Prefer `herdr-orch-watch` on `PATH` (installed via `install.sh` into `~/.local/bin/herdr-orch-watch`).
2. Otherwise invoke `<skill-dir>/scripts/herdr-orch-watch.py` directly using the directory containing this `SKILL.md`.

In the examples below, `herdr-orch-watch` refers to whichever of (1) or (2) is available.

## Core Principles

1. **Externalized state**: `.orch/STATE.md` (max 100 lines) holds plans and decisions; `.orch/tasks.json` records dispatched task status. Never rely on chat history to remember panes or tasks.
2. **Compressed worker handoffs**: Workers write a <= 30-line report to the absolute path supplied by `dispatch` and end their final assistant message with `DONE <task_id>` or `BLOCKED <task_id>: <reason>`.
3. **Zero-token waiting**: Never `sleep` or poll worker panes in a loop inside the Manager conversation. Use `herdr-orch-watch watch` to wait at 0 LLM tokens and wake the Manager only on real state transitions.
4. **Minimal inspection**: Never read full pane scrollback. Inspect status via `herdr-orch-watch status` (or `herdr agent read <worker> --source recent-unwrapped --lines 15`), read the 30-line report, and check diffs with `rtk git diff --stat` first.
5. **Model tiering**: Use a heavy model only for initial planning/OpenSpec or tricky reviews. Run the recurring Manager dispatch/accept loop on a lightweight model and `/clear` after each batch (or ~60K context).

## Workflow

### 1. Initialize (once per project/initiative)
```bash
herdr-orch-watch init --goal "<one-line goal>"
```
Fill in `.orch/STATE.md` (see `references/state-template.md`) with planned panes, task board, active constraints, watcher pane, and `Next Action`. Use a Manager name or `$HERDR_PANE_ID` as the target; `herdr agent rename` can give an unnamed pane a stable name.

### 2. Start the Watcher
Start one continuous watcher in a separate shell pane **before** dispatching. Record its pane and status in `STATE.md` so a resumed Manager can check it before starting another:
```bash
herdr-orch-watch watch --manager <manager_name_or_pane> --notify <manager_name_or_pane>
```
The watcher records assignments in `.orch/tasks.json` and will also pick up a tracked task that finished before its first poll. For a bounded one-shot wait, use `watch --once --workers worker-be,worker-fe --timeout-sec 600`; a timeout exits 124 and leaves undelivered tasks available to the next watcher.

### 3. Dispatch a Task to a Worker
Prefer the helper so the worker always gets the report contract automatically:
```bash
herdr-orch-watch dispatch <worker> \
  --task T-01 \
  --prompt "Implement X and run targeted unit tests."
```
If sending manually with `herdr agent prompt`, substitute `<TASK_ID>` and `<REPORT_PATH>` in `references/worker-prompt-suffix.md`; `<REPORT_PATH>` must be absolute so workers in other worktrees write to the Manager's report directory. Manual prompts do not create a durable task assignment.
Immediately update `.orch/STATE.md` (`[~]` status, owner, start time, updated `Next Action`).

### 4. Wait with 0 LLM Tokens
Let the separate watcher wake the Manager; do not poll in chat. `dispatch` and `resume` refuse busy/blocked targets unless `--force` is used. If prompt verification reports a swallowed prompt, inspect the target via `herdr agent read <worker> --source visible` before deciding whether to retry.

### 5. Accept & Advance on Wakeup
When woken by the watcher (or user):
1. Read only the referenced `.orch/reports/<task_id>.md` (<= 30 lines).
2. If verification is needed, run `rtk git diff --stat` (not raw multi-file diffs unless inspecting a specific hunk).
3. Update `.orch/STATE.md`: mark `[x]` with commit hash + report path, prune obsolete constraints, update `Next Action`.
4. Dispatch the next unblocked task.
For `BLOCKED`, inspect the visible worker dialog before sending input and ask the user when human approval is needed. For `STALLED`, inspect recent visible output and decide whether to wait or intervene. For `EXITED`, check its report and task state before re-dispatching; a closed pane is not a completion.

### 6. Handoff Before `/clear`
Before running `/clear` (recommended after every completed batch or when context exceeds ~60K tokens):
1. Ensure `.orch/STATE.md` is <= 100 lines and accurately reflects all running/completed/pending tasks, live pane IDs/names, active decisions, and exact `Next Action`.
2. Tell the user it is safe to run `/clear`.

### 7. Resume After `/clear`
On a fresh Manager session, send only:
> 读取 `.orch/STATE.md`，核对 watcher pane 是否仍在运行，运行 `herdr-orch-watch status` 核对各 worker 状态，如有新报告仅读取对应 `.orch/reports/<task_id>.md`，然后按 Next Action 继续推进。

Or trigger it from another pane:
```bash
herdr-orch-watch resume <manager_name_or_pane>
```

## Guardrails

- Keep `.orch/STATE.md` under 100 lines; move historical details to `.orch/reports/`.
- Never send input to a `blocked` worker without inspecting its prompt (`herdr agent read <worker> --source visible`) and confirming with the user when an approval/question requires human judgment.
- Do not pull raw test logs into Manager context; rely on RTK-compressed summaries and worker reports.
- For `--machine`, use an absolute `--orch-dir`. Task tracking, report scans, and the default event log require that directory to be mounted on the watcher's local filesystem; otherwise the helper falls back to pane status transitions. The helper never creates remote directories.
- An untracked pane can finish an entire `idle → working → idle` turn between two polls without a detectable completion sequence. Use `dispatch` for reliable tracked waits.
