# Project Setup

Resolve `.factor-lab/project.toml` or an explicitly supplied equivalent. Use the project's existing adapter and host supervisor. Resolve `<orch_dir>` to an absolute path (default: project `.orch`). Approve and fingerprint a redacted `<orch_dir>/factor-lab/<campaign_id>/contract.json` before candidate results. All workers read it; commands, data, and artifacts are scoped per role. Missing consequential assumptions or unsafe controls block the affected stage; label any permitted fixture-only or search-only work.

## Project Contract Template

Resolve every placeholder and replace illustrative numeric values with approved native TOML scalars. Use a `campaign_id` that is safe as one path component and in a watcher task ID (starts with an ASCII letter or digit; then letters, digits, dots, underscores or hyphens). Referenced plans are immutable, hashed worker-safe inputs unless marked restricted. Never include private `V/H` locators or credentials.

```toml
schema_version = 1
study_namespace = "<study-family-id>"
campaign_id = "<campaign-id>"
instrument = "<one-traded-instrument-or-contract-chain>"
transfer_scope = "instrument-specific" # instrument-specific | peer-transfer

[data]
search_snapshot = "<read-only-snapshot-ref>"
snapshot_digest = "<digest>"
sources_and_vintages = "<source, revision and point-in-time fields plan>"
calendar_and_timezone = "<session, timestamp and bar-completion rules>"
availability_and_gaps = "<publication, staleness and missing-data rules>"
adjustments_and_rolls = "<raw execution and causal feature-price rules>"
past_looks_ref = "<prior views, counts and overlap record>"

[windows]
search = "<ordered S bounds and walk-forward fold plan>"
validation_commitment = "<opaque V commitment or disabled>"
holdout_commitment = "<opaque H commitment or disabled>"
label_horizon = "<label maturity, purge and declared gap rules>"
warmup_and_boundary = "<past-only warm-up, common start, reset/carry and costs>"

[adapter]
evaluator_digest = "<engine, dependency lock and runtime digest>"
fixture_command = ["<synthetic-fixture-entrypoint-without-S-access>"]
run_command = ["<project-evaluator-entrypoint>"]
execution = "<decision/order/fill/mark clock, lags, lot and cash constraints>"
capital_and_risk = "<initial equity, cash return, sizing, shorting and risk limits>"
cost_cases = "<base and adverse fees, slippage, fills and venue constraints>"
artifact_schema = "<canonical output version>"
replay_tolerance = "<fixed comparison tolerances>"

[research]
controls = "<cash, buy-and-hold, each rule's own train-fold exposure control, risk control, optional incumbent>"
objective = "annualized_paired_net_session_mean"
periods_per_year = 252 # illustrative session annualization factor
economic_floor = 0.0020 # positive decimal annualized return: 0.20 pp/year
noise_step = 0.0010 # positive decimal annualized return: 0.10 pp/year
floors_and_hurdles = "<coverage, folds, round trips, nonoverlapping opportunities, exposure, risk, stress, concentration>"
robustness = "<neighbor, ablation, placebo, timing and sizing attribution rules>"
allowed_operators = ["<operator>"]
complexity_caps = "<free parameter and gate limits>"
research_leads_allowed = false

[budget]
K = 2 # maximum single-change cards per round
max_rule_trials = 16 # authorized distinct search rules
max_rounds = 4 # includes R00 and empty rounds
max_jobs = 80 # includes fixtures, controls, required checks and retries
max_wall_seconds = 3600 # elapsed campaign wall-clock seconds
N_stop = 2
retry_policy = "<bounded, no blind retry>"
pivot_and_reopen = "<preauthorized triggers or disabled>"

[orchestration]
orch_dir = ".orch" # default; resolve to an absolute shared directory at intake
role_preferences = "<kind, model if specified, effort, context, permissions, workspace and write scope per role>"
runner_ref = "<authorized physical runner reference>"
host_lock = "<canonical host-local lock path>"
limits = "<wall time, memory, and process/thread caps>"

[restricted]
mode = "search-only" # search-only | validation | validation-and-holdout
early_validation_round = 0 # disabled when search-only; otherwise fixed round >= 1
max_validation_queries = 0
validation_policy_ref = "<restricted broker ID, anchor and locked gate digest>"
custodian_policy_ref = "<independent principal and external freeze approval>"
final_release_ref = "<H adequacy floors, one-shot policy and allowed aggregates>"
```

`validation` enables only the `V` checkpoint protocol; `validation-and-holdout` also permits an independently approved `H` release. If checked isolation for the requested restricted mode is unavailable, use `search-only`. Set `max_validation_queries` to at most two when restricted mode is proven; schedule one fixed early checkpoint and one at stop within that cap. Record prior looks even across different rule families. Declare transfers and their controls up front; a single-instrument outcome is not a reusable-across-instruments claim.

## Seed Card

```text
Seed ID / author:
Plain-language rule / optional code or spec digest:
Expected mechanism / intended horizon:
Inputs and availability / signal and position mapping:
Entry, exit, equality and missing-data behavior:
Decision clock / earliest executable fill:
Known weaknesses / consequential unresolved choices:
Normalized rule and digest (Manager):
```

## Adapter Contract

- **Input:** Consume a registered immutable manifest: read-only candidate tree/commit or immutable patch plus base, checked source/spec/config/diff and allowed import closure, evaluator/runtime/data digests, trial/run/attempt IDs, fold bounds, cost/perturbation/control cases, execution seed and output paths. Restrict candidate code to the agreed signal/order-intent interface and authorized inputs. Do not let it write scores or canonical artifacts.
- **Causality:** Establish availability independently of the row label: use an explicit timestamp or prove it from pinned calendar, bar-completion and publication-lag rules (including exceptions). No schema rewrite is needed if those rules suffice. Complete and publish slow bars before use. Fit only on the fold's past training prefix and purge any label not mature at fit cutoff or overlapping a test interval; never cross `S/V/H` label boundaries. Use chronological inner selection only on training, with frozen recipes. Past-side warm-up is not scored. Declare any live-style causal update before results.
- **Execution:** Keep common eligible sessions, starting state and a common marking clock. A completed-bar signal cannot trade at the already-observed close. Use raw executable prices and model relevant ticks, participation, rejected fills, gaps, fees, rolls, settlement and lag. Treat unsupported material mechanics as exploratory, not certifiable.
- **Output:** Trusted evaluator derives metrics from fills and marked equity/NAV. Publish the manifest and named artifacts specified in [Loop protocol](loop-protocol.md); map existing adapter paths without rewriting source data. Keep logs in the run directory. Verify fill timing and prefix invariance on synthetic fixtures before heavy work; if a screen touches `S`, require a registered Runner launch token.

## Host Lock and Recovery

- Use the existing verified host supervisor or scheduler, not an ad-hoc lock wrapper. It must acquire the same canonical host-local lock inode before launching any heavy job (including an Auditor replay and restricted jobs on that host) across projects/worktrees. Use `flock` on an open descriptor or a verified equivalent. Busy means queued; never delete or replace the lock.
- Require a durable journal with `STARTING` before spawn, `RUNNING` after verified launch, and terminal state after cleanup. Bind task/run/attempt and command/input digests to host, lock slot, boot identity, supervisor PID, runner PID and start identity, contained process group or equivalent, heartbeat/deadline and logs. The supervisor survives pane clears, caps fan-out, and holds the lock through verified tree exit and cleanup. Bare `flock` plus a PID record is not enough; if no existing supervisor meets this contract, block heavy jobs until the host operator provides one.
- On resume, reconcile by host/boot/start identity, journal, lock and process tree. Attach if live; scope timeout termination to the verified tree and reap it before releasing. A free lock or missing heartbeat is not proof of exit. Quarantine unknown orphans until the host operator verifies cleanup; only then apply the frozen retry policy.
