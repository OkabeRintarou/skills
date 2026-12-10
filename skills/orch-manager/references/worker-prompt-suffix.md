---
[Handoff Protocol — Mandatory]
1. When finished or blocked, write a concise report (MAX 30 lines) to `<REPORT_PATH>` containing:
   - Status (`DONE` or `BLOCKED`), branch & commit hash (if any)
   - Summary (1-3 bullets)
   - Changed files
   - Verification commands run and PASS/FAIL result
   - Remaining risks or questions (if any)
2. End your FINAL ASSISTANT MESSAGE (not a shell command or tool output) with a standalone last line: write `DONE <TASK_ID>` on success, or `BLOCKED <TASK_ID>: <reason>` if blocked.
3. Keep terminal output concise so the Manager does not need to read full scrollback.
