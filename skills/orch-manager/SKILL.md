---
name: orch-manager
description: "Stateless multi-pane Manager orchestration workflow for Herdr + Copilot/Codex/Claude. Use when managing worker panes, dispatching batch tasks, running /clear without losing task state, or resuming work from .orch/STATE.md."
---

# Stateless Multi-Pane Manager (`orch-manager`)

Keep the Manager pane lightweight, stateless, and safe to `/clear` at any time. Durable state lives in `.orch/STATE.md` (`<=100L`), `.orch/tasks.json`, and `.orch/reports/`.

**Hard rule — Manager never codes:** once loaded, NEVER write/edit business or test code, run implementation/test loops, or do reviews in the Manager pane — even inside another workflow skill (e.g. `openspec-apply-change`, "implement", "continue"). Split work into tasks, `dispatch` coding/review to workers, and accept via reports. Only trivial edits to `.orch/` state files are allowed locally. If no suitable worker exists, `spawn-worker` one (or ask the user); never fall back to local coding.

**On load:** if `.orch/STATE.md` exists, run Step 5 immediately without asking the user.

**Helper CLI (`herdr-orch-watch`):** prefer `herdr-orch-watch` on `PATH`; otherwise run `<skill-dir>/scripts/herdr-orch-watch.py` (do not assume `scripts/` is under `$PWD`).

## Core Rules

1. **Externalized state & compressed handoffs:** Keep `.orch/STATE.md` under 100 lines (move details to `.orch/reports/`). Workers write `<=30L` reports to the absolute path from `dispatch` and end with `DONE <task_id>` or `BLOCKED <task_id>: <reason>`.
2. **Zero-token waiting:** Never `sleep` or poll panes in chat; let `herdr-orch-watch watch` wake the Manager on real transitions. Always use `dispatch` for tracked waits.
3. **Minimal inspection & tiered exploration:** Never read full scrollback (`herdr-orch-watch status`, `herdr agent read <w> --source recent-unwrapped --lines 15`, or 30L reports). Stay local ONLY for `<=3–5` known files, `git status`/`git diff --stat`, `.orch/` state/reports, or a single direct check. MUST `dispatch` cross-module deep dives, parallel exploration across `>=2` independent subsystems, root-cause diagnosis, or long-material synthesis to an idle non-reviewer worker — specify input scope, exclusions, stop criteria, and require a `<=30L` report citing exact `file:line`/log line ranges and unverified assumptions.
4. **Large texts & long logs:** Never pull raw long logs or large documents into Manager context, never auto-spawn tabs by text size, and never hardcode cheap-model tables. Pre-filter with deterministic tools (`rg`/`jq`/`awk`) first; when semantic synthesis is truly needed, reuse one idle non-reviewer worker (or explicitly create/reuse at most 1 `reader` pane via the user's stated lightweight model or `--effort medium --context long`) with mandatory `file:line`/line-number citations.
5. **Long frozen scopes:** If a task or review scope exceeds 12 lines, write it once to `.orch/scopes/<id>.md` and reference it by absolute path in `dispatch` prompts instead of re-emitting it across rounds.
6. **Layout & model tiering:** One pane per Herdr tab — never `herdr pane split`. Use a heavy model only for initial planning or tricky reviews; run the Manager loop on a light model and `/clear` proactively. **User choices win:** pass any user-named `--kind/--model/--effort/--context/--permissions` to `spawn-worker` verbatim and record them in `STATE.md` -> Active Decisions.

## Hot Loop Workflow

### 1. Init & Watcher (once / idempotent)
```bash
herdr-orch-watch init --goal "<one-line goal>"   # fill STATE.md per references/state-template.md
herdr-orch-watch ensure-watcher                  # idempotent background watcher tab; --restart after CLI update
```
For `spawn-worker` flags/defaults/dialogs, Codex catalog, draft-stash, `--once`, `--machine`, and relaunch internals, read [Setup & Ops](references/setup-and-ops.md).

### 2. Workers & Dispatch
Create workers via `herdr-orch-watch spawn-worker <name> --kind <codex|copilot|claude> [--model <id>] [--effort <lvl>] [--context <default|long>]`. Copy each worker's name, pane ID, purpose tag in `Panes.Role` (`explorer`/`architect`/`challenger`/`coder`/`reviewer`), model, and effort into `STATE.md` (`Panes.Role` is planning metadata only — no CLI stage routing or role enforcement).
```bash
herdr-orch-watch dispatch <worker> --task T-01 --prompt "Implement X and run targeted unit tests."
```
- **Ordinary tasks (incl. exploration):** choose an idle pane by `STATE.md` `Panes.Role` and live `herdr-orch-watch status`.
- **Reviews & review fixes:** bind reviewer panes (`review bind`/`review open`) before assigning work; use gated `dispatch` (`--review-gate ... --review-role blocking|advisory|fix`) for every review, advisory pass, and fix — never plain `dispatch`, `resume`, or raw pane input. Keep non-code critique in a separate pane. See [Review protocol](references/review-protocol.md).
- Update `STATE.md` (owner, status, `Next Action`). `dispatch`/`resume` refuse busy/blocked targets unless `--force`; if prompt verification reports a swallowed prompt, inspect via `herdr agent read <w> --source visible` before retrying.

### 3. Accept & Advance on Wakeup
1. Read only the listed `.orch/reports/<task_id>.md` (`<=30L`).
2. For reviewed work, apply [Review protocol](references/review-protocol.md): one stable gate per task/batch, one blocking reviewer, cap 2–5 (default 3; record cap reason in `STATE.md`), stop early on non-convergence, never wait on advisory or auto-follow-up Known Risks/advisory items.
3. Mirror verdicts, accepted SHA, and report paths in `STATE.md`; prune obsolete state and update `Next Action`.
- **`BLOCKED`:** inspect visible dialog (`herdr agent read <w> --source visible`) before sending input; ask the user when approval/judgment is needed. **`STALLED`:** inspect visible output to wait or intervene. **`EXITED`:** check report/task state before re-dispatching (a closed pane is not completion).

### 4. Self-Clear (`request-clear`)
Clear proactively after each batch, large output, or a `Context budget` wakeup hint (`--clear-after`, default 8). As the **LAST** steps of the turn:
1. Update `.orch/STATE.md` (`<=100L`), ensuring the `manager` row in `## Panes` states its real `Kind / Model / Effort / Context` (not `-`).
2. List any active scheduled prompts (`manage_schedule`/`/every`/`/after`), record needed ones in `Next Action` ("recreate after resume"), and stop them.
3. Run `herdr-orch-watch request-clear` and end the turn immediately (the watcher clears and resumes you; see [Setup & Ops](references/setup-and-ops.md) for `--relaunch-only` and modal handling).

### 5. Resume After `/clear`
Triggered automatically by the watcher's resume/wakeup prompt (or user resume cue). Run immediately:
1. Read `.orch/STATE.md`.
2. Run `herdr-orch-watch ensure-watcher` (if it warns of a model mismatch with `STATE.md`, run its printed `request-clear --relaunch-only` command or fix `STATE.md`).
3. Run `herdr-orch-watch status` and read only new `.orch/reports/<task_id>.md`.
4. Run `herdr-orch-watch review list` and reconcile `.orch/STATE.md` before redispatching (`/clear`, new task IDs, worker replacement, and gate closure never reset round counts or authorize follow-up). Recreate any schedules listed in `Next Action`, then continue.
