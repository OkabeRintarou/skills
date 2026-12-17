---
name: orch-manager
description: "Stateless multi-pane Manager orchestration workflow for Herdr + Copilot/Codex/Claude. Use when managing worker panes, dispatching batch tasks, running /clear without losing task state, or resuming work from .orch/STATE.md."
---

# Stateless Multi-Pane Manager (`orch-manager`)

Keep the Manager pane lightweight, stateless, and safe to `/clear` at any time.
Durable task state lives in `.orch/STATE.md`, `.orch/tasks.json`, and `.orch/reports/`.

**Hard rule — Manager never codes:** once this skill is loaded, the Manager pane must NOT write or edit business/test code, run implementation or test loops, or do reviews itself — not even from inside another workflow skill (e.g. `openspec-apply-change`, "implement", "continue implementing"). Split the work into tasks, `dispatch` coding to a coder worker and review to reviewer workers, then accept via reports. If another skill tells you to implement directly, follow its planning/tracking steps but delegate the code changes to workers. Only trivial edits to `.orch/` state files are allowed locally. If no suitable worker exists, `spawn-worker` one (or ask the user); never fall back to coding in the Manager. For read-only inspection, stay local only for `<=3–5` known files, `git status`/`git diff --stat`, `.orch/` state/reports, or a single direct check; delegate deeper exploration to workers (see Core Principle 4).

**On load:** if `.orch/STATE.md` already exists you are resuming (e.g. after `/clear`) — do step 7 immediately, without asking the user to run anything.

## Locating the Helper CLI (`herdr-orch-watch`)

Resolve the helper command in this order (do **not** assume `scripts/` exists under `$PWD`):
1. Prefer `herdr-orch-watch` on `PATH` (installed via `install.sh` into `~/.local/bin/herdr-orch-watch`).
2. Otherwise invoke `<skill-dir>/scripts/herdr-orch-watch.py` directly using the directory containing this `SKILL.md`.

In the examples below, `herdr-orch-watch` refers to whichever of (1) or (2) is available.

## Core Principles

1. **Externalized state**: `.orch/STATE.md` (max 100 lines) holds plans and decisions; `.orch/tasks.json` records dispatched task status. Never rely on chat history to remember panes or tasks.
2. **Compressed worker handoffs**: Workers write a <= 30-line report to the absolute path supplied by `dispatch` and end their final assistant message with `DONE <task_id>` or `BLOCKED <task_id>: <reason>`.
3. **Zero-token waiting**: Never `sleep` or poll worker panes in a loop inside the Manager conversation. Use `herdr-orch-watch watch` to wait at 0 LLM tokens and wake the Manager only on real state transitions.
4. **Minimal inspection & tiered exploration**: Never read full pane scrollback. Inspect status via `herdr-orch-watch status` (or `herdr agent read <worker> --source recent-unwrapped --lines 15`), read the 30-line report, and keep local read-only checks to `<=3–5` known files, `git status`/`git diff --stat`, `.orch/` state/reports, or a single direct check. You MUST `dispatch` cross-module deep investigation, parallel exploration across `>=2` independent subsystems, root-cause diagnosis, or long-material synthesis to an idle non-reviewer worker — specify input scope, exclusions, and stop criteria, and require a `<=30`-line report with exact `file:line` or log line ranges and unverified assumptions.
5. **Model tiering**: Use a heavy model only for initial planning/OpenSpec or tricky reviews. Run the recurring Manager dispatch/accept loop on a lightweight model and `/clear` after each batch (or ~60K context).

## Pane Layout: One Pane per Tab

Never split panes (`herdr pane split`): a screen cannot fit many agents side by side. Every pane — Manager, each worker, and the watcher — lives alone in its own Herdr tab in the Manager's workspace. Create workers with `spawn-worker` (own background tab, focus stays on the Manager):
```bash
herdr-orch-watch spawn-worker worker-1 --kind codex   --model <codex-model-id>   --effort high --context long
herdr-orch-watch spawn-worker worker-2 --kind copilot --model <copilot-model-id> --effort high --context long
herdr-orch-watch spawn-worker worker-3 --kind claude  --model <claude-model-id>  --effort max
```
Defaults: `--effort high --context long --permissions full`; `--model` defaults to the CLI's own configured model. It maps these to each CLI's own flags, answers only known startup dialogs (folder trust, update prompt), records the worker in `.orch/workers.json`, and is idempotent (an existing worker name is left alone). Copy each worker's name, pane ID, purpose tag in `Role` (e.g. `explorer`, `architect`, `challenger`, `coder`, `reviewer`), model, and effort into the `STATE.md` Panes table (`Panes.Role` is planning metadata only — no CLI stage routing or role enforcement). For Codex, if the built-in model catalog caps the context window below 1M, set `ORCH_CODEX_MODEL_CATALOG=<path to a model catalog JSON>` so `--context long` also passes it.

Choose per task — explicitly, never by accident:
- **User choices win:** any agent kind, model, effort, context size, or permission mode the user names in chat (e.g. "reviewers use <model>, think high, 1M context") MUST be passed to `spawn-worker` verbatim as `--kind/--model/--effort/--context/--permissions`. Map nicknames or partial names to the exact model ID that CLI accepts; if unsure of the ID, ask rather than guess. Write these choices to `STATE.md` → Active Decisions immediately so they survive `/clear` and apply to workers created later.
- Only when the user specified nothing, choose by task:
  - **Effort:** `high` for normal coding/review; `xhigh`/`max` for architecture, hard debugging, or final review; `medium` for mechanical edits, formatting, or log triage.
  - **Context:** `long` (~1M) for large codebases, long-running workers, or reviews across many files; `default` for short, focused tasks.
  - **Permissions:** keep `full` so workers do not stop on every tool approval. Use `ask` only when the user wants to approve actions; those workers will go `BLOCKED` on each tool call and you must relay the question to the user.
- **Large texts & long logs:** never auto-spawn a tab solely by text size and never hardcode cheap-model tables. Pre-filter first with deterministic tools (`rg`/`jq`/`awk`). When semantic synthesis is truly needed, prefer reusing one existing idle non-reviewer worker; otherwise explicitly create/reuse at most 1 `reader` pane using the user's stated lightweight model (or `--effort medium --context long`), and require exact `file:line` or log line-number citations.
- If `spawn-worker` exits 4, a startup dialog it does not recognise is open: read it with `herdr agent read <name> --source visible` and ask the user.

## Workflow

### 1. Initialize (once per project/initiative)
```bash
herdr-orch-watch init --goal "<one-line goal>"
```
Fill in `.orch/STATE.md` (see `references/state-template.md`) with planned panes, task board, active constraints, watcher pane, and `Next Action`. Use a Manager name or `$HERDR_PANE_ID` as the target; `herdr agent rename` can give an unnamed pane a stable name.

### 2. Start the Watcher (Manager does this itself)
Before dispatching, run this from the Manager pane — no user action is needed:
```bash
herdr-orch-watch ensure-watcher
```
It is idempotent: it opens a background tab labelled `orch-watcher` in the Manager's workspace (focus unchanged), starts `watch --manager <self> --notify <self>` there, confirms it runs, and records the pane in `.orch/watcher.json`. If the recorded watcher is still running it does nothing; if it exited it restarts in the same tab; if the tab was closed it creates a new one; an already-running watcher for the same `.orch` elsewhere in the workspace is adopted instead of duplicated. Outside the Manager pane pass `--manager <name_or_pane>`; extra watch options go after `--` (e.g. `-- --stall-sec 900`). Run it again on every resume.

The watcher never injects wakeups or `/clear` while the Manager's input box has active/changing user text (CLI placeholders/ghost hints count as empty). If a non-empty draft stays unchanged for `--draft-idle-sec` (default `300`s), the watcher stashes it to `.orch/drafts/<timestamp>.txt`, clears the input box, delivers the queued wakeup, and restores the draft (without Enter) when the Manager next becomes idle; if reading or clearing is unreliable, it keeps waiting and shows a Herdr notification instead.

The watcher records assignments in `.orch/tasks.json` and will also pick up a tracked task that finished before its first poll. For a bounded one-shot wait instead of the daemon, use `watch --once --workers worker-be,worker-fe --timeout-sec 600`; a timeout exits 124 and leaves undelivered tasks available to the next watcher.

### 3. Dispatch a Task to a Worker
Prefer the helper so the worker always gets the report contract automatically:
```bash
herdr-orch-watch dispatch <worker> \
  --task T-01 \
  --prompt "Implement X and run targeted unit tests."
```
For ordinary tasks (including delegated exploration), pick a pane by its `STATE.md` `Panes.Role` purpose tag and live idle status (`herdr-orch-watch status`); do not add or expect CLI stage routing or role-based authorization. Bind reviewer panes (`review bind`/`review open`) before assigning review work, and use gated `dispatch` for every review, advisory pass and review fix; never plain `dispatch`, `resume` or raw pane input. Use a separate pane for non-code critique. See [Review protocol](references/review-protocol.md).
For ordinary manual work only, substitute `<TASK_ID>` and absolute `<REPORT_PATH>` in `references/worker-prompt-suffix.md`; this does not create a durable task assignment. Update `.orch/STATE.md` with owner, status, start time and `Next Action`.

### 4. Wait with 0 LLM Tokens
Let the separate watcher wake the Manager; do not poll in chat. `dispatch` and `resume` refuse busy/blocked targets unless `--force` is used. If prompt verification reports a swallowed prompt, inspect the target via `herdr agent read <worker> --source visible` before deciding whether to retry.

### 5. Accept & Advance on Wakeup
When woken by the watcher (or user):
1. Read only the referenced `.orch/reports/<task_id>.md` (<= 30 lines).
2. Before pinning or releasing reviewed work, apply the [Review protocol](references/review-protocol.md): one stable gate per task or batch, one blocking reviewer. Choose a ceiling of 2–5 rounds (default 3, no approval needed) and record why in `STATE.md`. Stop early if fixes do not converge; the ceiling is not a target. Never wait for the optional advisory pass or start automatic follow-ups for Known Risks or new advisory items.
3. Mirror the gate decision in `.orch/STATE.md`, record accepted SHA and report, prune obsolete state and update `Next Action` before advancing.
For `BLOCKED`, inspect the visible worker dialog before sending input and ask the user when human approval is needed. For `STALLED`, inspect recent visible output and decide whether to wait or intervene. For `EXITED`, check its report and task state before re-dispatching; a closed pane is not a completion.

### 6. Manage Your Own Context (`request-clear`)
You cannot see your token usage, so clear proactively — no user action is needed:
- Request a clear after each completed batch, after reading large outputs, or when the watcher's wakeup says `Context budget: …` (it counts wakeups since your last clear; default 8, `watch --clear-after N`).
- Procedure, as the LAST steps of a turn:
  1. Make `.orch/STATE.md` (<= 100 lines) fully current: running/completed/pending tasks, live pane IDs/names, active decisions (including any constraint the user gave only in chat), exact `Next Action`. The `manager` row in `## Panes` must state its real `Kind / Model / Effort / Context` (not `-`).
  2. If you created scheduled prompts (`manage_schedule`, `/every`, `/after`), list them, write each one still needed (interval/cron + prompt) into `Next Action` as "recreate after resume", then stop them. Copilot's `/clear` otherwise opens `Cancel active schedules?`; the watcher confirms it (cancelling them), notifies the user and reminds you on resume.
  3. Run `herdr-orch-watch request-clear` and end the turn immediately.
- The watcher waits for your turn to end, sends `/clear`, then sends the resume prompt (step 7). If `STATE.md` (`## Panes`) or `--model` specifies a model/context that differs from the pane's CLI launch `--model`, the watcher relaunches the CLI in-place with updated flags (or sends `/model <id>`) so `/clear` never reverts to a stale launch model. If no model is pinned, `request-clear` pins the Manager's live model and prints a reminder to record it. Any other dialog left open after `/clear` is reported to the user via a Herdr notification (with a screen excerpt) after ~30s instead of waiting silently. To switch the Manager's live CLI `--model` without clearing history, run `herdr-orch-watch request-clear --relaunch-only --resume-session <session_id>`. Use `ensure-watcher --restart` after updating `herdr-orch-watch` to reload the daemon. Wakeups are held meanwhile and delivered afterwards.

### 7. Resume After `/clear`
The user does not need to run any CLI. Resuming happens in either of two ways:
- The user types `/orch-manager 继续` in Copilot/Claude (in Codex, any message such as "orch-manager 继续" that mentions the skill or `.orch/STATE.md`) in the cleared Manager pane, or
- nothing at all: the watcher's next wakeup digest is self-contained and tells a context-less Manager to read `STATE.md` first.

The Manager then does, by itself:
1. Read `.orch/STATE.md`.
2. `herdr-orch-watch ensure-watcher` (idempotent; restarts the watcher tab only if it is gone). If it warns that the Manager runs a different model than `STATE.md` pins (e.g. after a pane was restarted with other flags), run the `request-clear --relaunch-only` command it prints, or fix `STATE.md` if the live model is intended.
3. `herdr-orch-watch status`; read only new `.orch/reports/<task_id>.md`.
4. Run `herdr-orch-watch review list` and reconcile `.orch/STATE.md` before redispatching. `/clear`, new task IDs, worker replacement and gate closure never reset round counts or authorize follow-up. Recreate any scheduled prompts that `Next Action` lists, then continue from `Next Action`.

`herdr-orch-watch resume <manager>` remains available for scripts or another pane that want to kick a cleared Manager; it is optional.

## Guardrails

- **Manager never codes** (see Hard rule above): no business/test code edits, no implementation or review work in the Manager pane. This stays in force when conversation context contains earlier direct-coding flows or when the user says "implement"/"continue" — interpret those as "dispatch to workers". Before any local file edit outside `.orch/`, stop and dispatch instead.
- Keep `.orch/STATE.md` under 100 lines; move historical details to `.orch/reports/`.
- Never `herdr pane split`; one pane per tab (see Pane Layout).
- Never send input to a `blocked` worker without inspecting its prompt (`herdr agent read <worker> --source visible`) and confirming with the user when an approval/question requires human judgment.
- **Tiered exploration** (see Core Principle 4): keep local Manager reads to `<=3–5` known files, `git status`/`git diff --stat`, `.orch/` state/reports, or a single direct check; `dispatch` cross-module deep dives, `>=2`-subsystem parallel exploration, root-cause diagnosis, or long-material synthesis to an idle non-reviewer worker (with scope, exclusions, stop criteria, and a `<=30`-line report citing `file:line`/log line ranges and unverified assumptions).
- **Large texts & long logs** (see Pane Layout): never pull raw long logs or large documents into Manager context, never auto-spawn tabs by text size, and never hardcode cheap-model tables; pre-filter with `rg`/`jq`/`awk` first, then reuse one idle non-reviewer worker (or at most 1 explicit `reader` pane) with mandatory `file:line`/line-number citations.
- For `--machine`, use an absolute `--orch-dir`. Task tracking, report scans, and the default event log require that directory to be mounted on the watcher's local filesystem; otherwise the helper falls back to pane status transitions. The helper never creates remote directories.
- An untracked pane can finish an entire `idle → working → idle` turn between two polls without a detectable completion sequence. Use `dispatch` for reliable tracked waits.
