<!-- SECTION:COMMON -->
# Review
Read-only review of pinned SHA vs frozen scope; do not widen scope or fault assumptions (single faults unless stated).
Finding proof: ID, severity, SHA, `file:line`, expected vs actual impact, plus executed probe (assertion/output + exit status) or <=10L deterministic trace.
Severity: Critical = reachable core service failure without safe workaround, irreversible material data loss/corruption, or material unauthorized access/control/disclosure; High = demonstrated material failure with bounded impact or safe workaround.
Prioritize Criticals within the 30L report (link overflow evidence); report any demonstrated Critical even after gate closure.
<!-- SECTION:R1 -->
R1: report only in-scope proved Critical/High blockers; label pre-existing/speculative/non-blocking notes `NEW`. Verdict: `PASS` or `FAIL`.
<!-- SECTION:R2 -->
R2+: mark frozen IDs `FIXED`/`OPEN`, flag still-failing prior probes, state prev/curr proved blocker counts, and verify prior Critical IDs on this SHA. Report `REGRESSION` (`D<round>-<id>`) only when the same probe/trace passes on prev SHA, fails on candidate, and pinpoints the causal fix hunk; label other notes `NEW`. Verdict: `PASS` or `FAIL`.
<!-- SECTION:ADVISORY -->
Advisory: in-scope notes (`NEW`) only; no vote, no follow-up. Verdict: `ADVISORY`.
