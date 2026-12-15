# Review Assignment

Review the pinned SHA read-only against the frozen scope. R1: report only in-scope proved blockers. R2+: mark frozen IDs `FIXED` or `OPEN`, flag still-failing prior probes, and give previous/current proved blocker counts. Report a new `REGRESSION` only with the same probe/trace passing on the previous SHA, failing on the candidate, and identifying the causal fix hunk. Use `D<round>-<id>`. Label pre-existing or speculative notes `NEW`, not blockers. Do not widen scope or fault assumptions.

Report ID, severity, SHA, `file:line`, expected vs. actual impact and a probe with assertion/output and exit status or a deterministic trace (≤10 lines). Critical means a reachable core service failure without safe workaround, irreversible material loss/corruption, or material unauthorized access/control/disclosure. High means demonstrated material failure with bounded impact or a safe workaround. Assume single faults unless scope says otherwise. Explicitly verify prior Critical IDs on this SHA.

Give `PASS` or `FAIL`; advisory gives `ADVISORY`, no vote and no follow-up. Report any demonstrated Critical even after gate closure. Prioritize Criticals within the 30-line report; link evidence for overflow IDs.
