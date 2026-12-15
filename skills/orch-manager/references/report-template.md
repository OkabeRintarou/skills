# Report: <TASK_ID>

- Status: DONE | BLOCKED
- Branch / Commit: `<branch>` @ `<short-sha>`
- Owner: `<worker-name>`

## Summary
- <1-3 bullet points of what changed>

## Files Changed
- `path/to/file` — <brief note>

## Verification
- `<command>`: PASS / FAIL (<1-line summary>)

## Risks / Open Questions
- None (or <= 3 bullets)

## Review or Fix Only
- Gate: `<gate>` | role: `<blocking/advisory/fix>` | review_round: `<n>` | SHA: `<sha>`
- Review verdict: PASS | FAIL | ADVISORY (`DONE` is transport completion, not PASS).
- `<ID>` | severity | FIXED / OPEN / REGRESSION / NEW | `file:line` | proof/ref
- ≤5 detailed blocker lines, Critical first; count lower notes on one line. List overflow Critical IDs with concrete probe/trace links; never omit them.
- For fixes, give the new SHA, baseline and original probe results, and unresolved IDs. Keep the entire report ≤30 lines.
