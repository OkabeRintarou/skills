---
name: factor-lab
description: "Autonomously improve a single-instrument strategy from a seed using Herdr workers and counted backtests. Use for research on trading factors, timing rules, or strategy iteration (单标的因子、择时、策略迭代), not routine backtests, cross-sectional portfolios, or live trading."
---

# Factor Lab

Improve one seed through controlled changes using the project's existing evaluator. A better search champion is not proof of alpha. Returning the seed or “no credible improvement” is a valid outcome.

## Start or Resume

- Resolve the project contract with [Project setup](references/project-setup.md). Use its absolute `<orch_dir>` (default: project `.orch`) on every watcher command; keep campaign files under `<orch_dir>/factor-lab/<campaign_id>/`. If `<orch_dir>/STATE.md` exists, reconcile its `Next Action` before launching anything. Never overwrite an unrelated initiative.
- Get the contract approved once, before outcomes. Freeze the evaluator, point-in-time data and splits, costs, clocks, controls, gates, allowed operators, past looks, and budgets. Use one study ledger across related seeds; a new name does not reset prior looks. Every worker reads the frozen worker-safe contract before acting.
- On a fresh campaign, load `orch-manager` and resolve `herdr-orch-watch` as it directs. Run `herdr-orch-watch init --orch-dir <orch_dir> --goal "<campaign goal>"`. If resuming an interrupted setup, keep the existing state and reconcile what was provisioned.
- Provision `proposer`, `runner`, and `auditor` with `herdr-orch-watch spawn-worker <role> --orch-dir <orch_dir> --kind <agent-kind> --cwd <allowed-workspace>` and the configured `role_preferences` flags. Record names and pane IDs in `STATE.md`. Keep Manager, each worker and watcher in their own tabs; never split panes. Start `herdr-orch-watch ensure-watcher --orch-dir <orch_dir>` before dispatch.
- Write this in `STATE.md` from the start: **Active Skill: factor-lab. After `/clear`, reload `factor-lab` (`SKILL.md` from its installed skill folder) before acting on `Next Action`, even if the watcher prompt names only `orch-manager`.** On resume, read the state from the watcher prompt, reload the skill, then reconcile as below.
- Normalize the seed's signal, position, exits and decision/fill timing. If the user requests research but supplies no rule, dispatch `<campaign_id>-R00-SEED` to Proposer for one simple mechanism card derived from the contract and objective, not a sweep. Record it in the same study ledger before R0. Treat optional code as untrusted candidate input; ask only about consequential choices the contract cannot resolve.
- Use [Loop protocol](references/loop-protocol.md) for mutation cards, diagnostics, champion and audit checks, artifact schemas, and a worked example.

## Roles

| Role | Owns |
| --- | --- |
| Manager | Contract, ledger, budget, dispatch, champion decision, and stop/reopen. |
| Proposer/Implementer | Observation-linked mutations, minimal candidate diffs in isolated task worktrees, and fixtures. Does not approve own work. |
| Runner | Pinned evaluator, serial host queue, and canonical search artifacts. Runs registered centers and robustness jobs; does not optimize on partial output. |
| Auditor + Diagnoser | Search-only attribution, independent causality and evidence checks, and veto. Owns clean replay under the same canonical `host_lock` and independently recomputes the evidence. Does not implement candidates. |

Restricted validation and the final custodian run outside the research panes.

## Run the Improvement Loop

1. **R0 baseline.** Implement the normalized seed and run it on `S` with cash, buy-and-hold, a tradable constant-exposure control calibrated to the seed's own time-weighted train exposure per fold, and any incumbent. Audit timing, provenance and comparable coverage. The audited seed is the initial `working_champion` even if its edge is poor; broken evidence cannot initialize a champion.
2. **Diagnose.** Read the champion's search trades, orders, and equity. Identify at most three supported observations, each with sample, artifact, effect, and competing explanation. Target a specific failure, not a date or thin bucket.
3. **Register.** Propose at most `K` single changes against the same starting champion. Tie each to an observation, expected diagnostic change, falsifier, exact spec, neighborhood, ablation and cost. Deduplicate against the graveyard; order the batch before results. Reserve headroom for centers and the worst-case checks of one winner, including replay; reservation does not increase `N`.
4. **Implement and screen.** Publish a minimal diff, diff digest, exact tree/commit or immutable patch plus base reference, and pinned dependencies. Give Runner read-only access to the exact bytes; verify the digests against the manifest. Use only synthetic fixtures during implementation. Any screen using `S` is a registered Runner job with a launch token and counts the rule if new.
5. **Run matched tests.** On `S`, use contiguous, nonoverlapping walk-forward test sessions, train-only fitting/selection, mature training labels, past-only warm-up and common starts. Compare matched net session returns on the same fill/mark clock under realistic base and adverse costs. Calibrate a tradable constant-exposure control to each candidate's own train-fold time-weighted exposure; never carry the seed's weight to a child. Keep realized test-exposure matching descriptive only. Serialize heavy work under the project's verified `host_lock`.
6. **Decide and learn.** Apply the champion rule below. Record each child's result, whether its predicted diagnostic moved, and a reusable lesson with a falsifier. Keep unsupported findings `INCONCLUSIVE`. Advance automatically to the next round or scheduled checkpoint; do not wait for a human “continue.”

## Decide a Champion

- Charge each round (including R0 and empty rounds). Before a given launch token, charge each new `S` behavior in the ledger: centers/screens, then approved neighbors one axis at a time, then any remaining behavior-changing ablations/placebo. Skipped checks release reservations without changing `N`; failures or cancellations after launch do not refund looks. Synthetic fixtures, fixed cost/fill/delay stress, non-selectable exposure/risk controls, folds, exact cache hits and byte-identical retries use job accounting only.
- Rank by matched annualized net session-return improvement (`Δ`) at base costs; break ties by simplicity, lower turnover, then stable ID. Require `Δ ≥ economic_floor + noise_step × log2(1+N)`, where `N` includes known prior looks and launched rules. Use the same end-of-batch count for screening and recheck at commit after robustness trials.
- Check only the top viable child. Require positive improvement across the locked share of qualified folds, stress survival, the absolute hurdle versus the child's own train-calibrated exposure control, sample/coverage and risk floors, and no concentration breach. A preauthorized below-hurdle research lead is never eligible to certify or freeze.
- Require a plateau on registered material axes, useful ablations, applicable timing/fill stresses, and an independent audit `PASS` before an atomic pointer change. Neighbors never replace the center. If the top child fails, keep the parent; do not shop for a runner-up. Accept at most one child per round.

## Protect Validation and Holdout

| Window | Policy |
| --- | --- |
| `S` — search | Use only bounded, read-only snapshots for experiments, walk-forward diagnostics and learning. These reused folds are development evidence. |
| `V` — restricted validation | Query the frozen working champion at a fixed early round and at search stop, at most two consumed queries. Compare to the pinned anchor and exposure control. Manager gets only request ID, digest and `PASS`/`NOT_PASS`; only `PASS` updates `validation_passed` in Manager-private broker state. Lock the next search action before reading a bit; neither bit changes search lineage, lessons, stopping or pivots. |
| `H` — final holdout | At stop, nominate the most recent eligible checkpoint passer or none. With external approval, an independent custodian claims and scores the exact freeze once on fresh terminal data, returning only approved aggregates and verdict. No tuning, runner-up or second release. |

Keep `working_champion`, `validation_passed` and `final_verdict` separate. Require separate principals, storage and isolated no-egress execution for `V/H`; a hidden path is not isolation. If the boundary cannot be verified, run `S` only and label it **search-only**. No label horizon may cross a window boundary.

## Coordinate and Stop

Use `orch-manager` for pane lifecycle and let `watch` wake the Manager. Do not poll chat or start another watcher. For remote work, mount the report directory on the watcher host. Task IDs use `<campaign_id>-<round_id>-<stage>`, with `round_id` equal to `R00`, `R01`, … (`R<nn>`, at least two digits).

| Round | Dispatch in order (task suffix → pane) |
| --- | --- |
| `R00` | `IMPL` → proposer, `RUN` → runner, `AUDIT` → auditor. |
| `R01+` | `DIAG` → auditor, `PROPOSE` → proposer, **register and reserve**, `IMPL-<child_id>` → proposer, `RUN` → runner, **screen and rank**, `ROBUST-<child_id>-<check_id>` → runner one check batch at a time (axis or other check), `AUDIT-<child_id>` → auditor. |

1. Record dispatch intent, pinned inputs and `Next Action`, then run `herdr-orch-watch dispatch <pane> --orch-dir <orch_dir> --task <task_id> --prompt <scope-and-artifacts>`. Include the contract, stage, allowed inputs/writes and expected artifacts; record dispatch acceptance and use attempt suffixes for retries. The Auditor controls any replay even when the runner host executes it.
2. Read only new worker reports (≤30 lines at `<orch_dir>/reports/<task_id>.md`, final message ends in `DONE <task_id>` or `BLOCKED <task_id>: <reason>`) and verify references. Decide once. Write `<orch_dir>/reports/<campaign_id>-<round_id>.md` (≤30 lines): parent/children, diagnosis, search outcomes and audit, decision, counters/remaining budget, lesson and next action. Keep restricted feedback out of reports.
3. At a round boundary or clear request, persist the `Active Skill` directive, campaign/phase, `working_champion`, search counters, active tasks, runner identity and exact search `Next Action` in `STATE.md` (≤100 lines). Use bit-independent instructions for scheduled checkpoints or finalization. Persist only an opaque request/reference for validator recovery, never the bit, a `validation_passed` digest, or a pass-dependent hint. Run `herdr-orch-watch request-clear --orch-dir <orch_dir>` and end the turn; the watcher clears and resumes even with no job in flight.
4. On resume, reload the skill as directed in `STATE.md`. Run `ensure-watcher` and `status` via `herdr-orch-watch` with the same `--orch-dir`. Reconcile watcher tasks, reports, ledger intents, artifacts and host claims; reconcile restricted state separately via the Manager-only broker. Attach to live attempts or settle existing results; duplicate wakeups are no-ops. Retry only a confirmed start failure or verified terminated attempt under the frozen policy. Quarantine unknown orphans.

Stop on exhausted trial/round/job/wall-clock budget, `N_stop` consecutive misses (default two), or no untreated credible diagnostic or plausible plateau. Before seeing a new `V` bit, decide any predeclared pivot from `S` evidence alone; allow at most one before a hard stop without increasing budget or resetting counters. Return the champion digest or no credible candidate, plus ranked, falsifiable next seeds. Reopen only on a preauthorized trigger (such as sufficient fresh prospective data) or a newly approved plan; restore prior looks, lineage, graveyard and restricted-query history. Resume after a crash or clear is not reopening.

## Guardrails

- Change the candidate, not the frozen evaluator, splits, costs, benchmarks, objective or thresholds. Reject unauditable outputs and candidate-supplied scores.
- Keep private project details out of public files. Give research workers only authorized search refs and evidence, never restricted artifacts, credentials or validator feedback (even indirectly).
- Reuse the project's evaluator and host lock. Do not build a simulator, optimize a grid, bypass the lock, or trade live or on a paper account.
