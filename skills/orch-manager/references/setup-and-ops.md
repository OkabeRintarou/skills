# Setup, Watcher & Operations Reference (`orch-manager`)

Read this file on demand when spawning workers, configuring the watcher, troubleshooting dialogs/relaunch, or running remote/manual flows.

## Spawning Workers (`spawn-worker`)

Every pane — Manager, each worker, and the watcher — lives alone in its own Herdr tab (never `herdr pane split`). Create workers in background tabs (focus stays on the Manager):
```bash
herdr-orch-watch spawn-worker worker-1 --kind codex   --model <codex-model-id>   --effort high --context long
herdr-orch-watch spawn-worker worker-2 --kind copilot --model <copilot-model-id> --effort high --context long
herdr-orch-watch spawn-worker worker-3 --kind claude  --model <claude-model-id>  --effort max
```
- Defaults: `--effort high --context long --permissions full`; `--model` defaults to the CLI's configured model.
- `spawn-worker` maps neutral flags to each CLI, answers only known startup dialogs (folder trust, update prompt), records the worker in `.orch/workers.json`, and is idempotent (an existing worker name is left alone).
- For Codex, if the built-in model catalog caps the context window below 1M, set `ORCH_CODEX_MODEL_CATALOG=<path to a model catalog JSON>` so `--context long` passes it too.
- When the user did not specify settings, choose by task:
  - **Effort:** `high` for normal coding/review; `xhigh`/`max` for architecture, hard debugging, or final review; `medium` for mechanical edits, formatting, or log triage.
  - **Context:** `long` (~1M) for large codebases, long-running workers, or multi-file reviews; `default` for short, focused tasks.
  - **Permissions:** keep `full` so workers do not stop on every tool approval. Use `ask` only when the user wants to approve actions (those workers go `BLOCKED` on each tool call and must be relayed to the user).
- If `spawn-worker` exits `4`, an unrecognized startup dialog is open: inspect with `herdr agent read <name> --source visible` and ask the user.

## Watcher Operations (`ensure-watcher` & `watch`)

- `herdr-orch-watch ensure-watcher` is idempotent: it opens a background tab labelled `orch-watcher` in the Manager's workspace, runs `watch --manager <self> --notify <self>`, confirms startup, and records the pane in `.orch/watcher.json`.
  - Running watcher -> no-op; exited -> restarts in the same tab; closed tab -> creates a new tab; already-running watcher for the same `.orch` elsewhere in the workspace -> adopted instead of duplicated.
  - Outside the Manager pane, pass `--manager <name_or_pane>`. Pass extra `watch` flags after `--` (e.g. `-- --stall-sec 900`). Use `ensure-watcher --restart` after updating `herdr-orch-watch` to reload the daemon.
- **Input-box & draft protection:** the watcher never injects wakeups or `/clear` while the Manager's input box has active/changing user text (CLI placeholders/ghost hints count as empty). If a non-empty draft stays unchanged for `--draft-idle-sec` (default `300`s), the watcher stashes it to `.orch/drafts/<timestamp>.txt`, clears the input box, delivers the queued wakeup, and restores the draft (without Enter) once the Manager becomes idle again; if reading or clearing is unreliable, it keeps waiting and raises a Herdr notification instead.
- **Tracked vs one-shot waits:** the watcher records dispatches in `.orch/tasks.json` and catches tasks that finished before its first poll. For a bounded one-shot wait instead of the daemon, run `watch --once --workers worker-be,worker-fe --timeout-sec 600` (exits `124` on timeout and leaves undelivered tasks available to the next watcher).
- **Remote `--machine` & untracked panes:** `--machine` requires an absolute `--orch-dir` mounted on the watcher's local filesystem for task tracking, report scans, and the default event log; otherwise the helper falls back to pane status transitions and never creates remote directories. An untracked pane can complete an entire `idle -> working -> idle` turn between polls without a detectable completion sequence — always use `dispatch` for reliable tracking.

## Self-Clear & Relaunch Internals (`request-clear`)

- After `herdr-orch-watch request-clear`, the watcher waits for your turn to finish, sends `/clear`, then sends the resume prompt (holding wakeups meanwhile).
- If `STATE.md` (`## Panes`) or `--model` specifies a model/context differing from the pane's launch `--model`, the watcher relaunches the CLI in-place with updated flags (or sends `/model <id>`) so `/clear` never reverts to a stale launch model. If no model is pinned, `request-clear` pins the Manager's live model and prints a reminder to record it.
- To switch the Manager's live CLI `--model` without clearing history, run `herdr-orch-watch request-clear --relaunch-only --resume-session <session_id>`.
- **Post-`/clear` dialogs:** Copilot's `Cancel active schedules?` dialog is auto-confirmed (cancelling active schedules), notified to the user, and surfaced on resume so you can recreate schedules from `Next Action`. Any other dialog left open after `/clear` raises a Herdr notification (with a screen excerpt) after ~30s instead of waiting silently.

## Manual & Fallback Commands

- Use `herdr agent rename` to give an unnamed pane a stable name.
- For ordinary manual prompts without `dispatch`, substitute `<TASK_ID>` and absolute `<REPORT_PATH>` in `references/worker-prompt-suffix.md` (this creates no durable task assignment).
- Manual resume: the user can type `/orch-manager 继续` in Copilot/Claude (or mention `orch-manager` / `.orch/STATE.md` in Codex), or another pane/script can run `herdr-orch-watch resume <manager>`.
