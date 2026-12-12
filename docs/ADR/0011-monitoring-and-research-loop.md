# ADR 0011: Milestone 8: monitoring and the research loop

- Status: Accepted (slices A to G implemented)
- Date: 2026-12-11
- Context: M7 trades approved paper intents and keeps a paper account per strategy
  version. M8 watches those versions, stops one that misbehaves, and feeds what it learns
  back into research without touching what is running. Rules that apply:
  - CLAUDE.md §2: agents cannot change limits, disable kill switches, grant themselves
    permissions or promote a strategy; the system fails closed.
  - CLAUDE.md §5 and blueprint §5: a strategy cannot self-promote; versions are immutable;
    "a live strategy can be paused automatically on defined health/risk breaches".
  - Blueprint §4.9: produce research hypotheses, not automatic untested changes; do not
    optimise on noisy live PnL.
  - Blueprint §5: "Thresholds for eligibility must be configured and justified before
    testing. Avoid inventing universal win-rate or Sharpe thresholds."

  M8 acceptance (blueprint §12):
  - a strategy cannot self-promote;
  - research changes do not alter running versions;
  - monitoring can pause a strategy on predefined conditions;
  - research reports distinguish correlation from causation.

## 1. What M8 does not do

- It does not promote anything. Every rule it adds moves a version away from trading.
- It does not close positions. A held version keeps its open positions and their
  protective stops, and may still exit (§2), as with the kill switch (ADR 0009 §4).
- It does not choose thresholds. The numbers that trigger an automatic hold are the
  owner's, in an owner-only monitoring policy (§4). None ships.
- It does not change a running version. Research output is a new DRAFT version or a
  report, never an edit.

## 2. Strategy holds (slice A)

A **hold** stops one strategy version from opening new exposure. It is the per-version
counterpart of the global kill switch and is stored the same way: an append-only table of
`hold` and `release` events, `strategy_holds`, where the newest event for a version is its
state.

Why a separate record rather than the lifecycle's PAUSED state:
- The lifecycle reaches PAUSED only from LIVE, and PAUSED leads back to LIVE. Letting a
  paper version enter PAUSED would open a PAUSED → LIVE path that skips review. A hold
  never changes the lifecycle state, so it cannot become a route to live.
- A hold is a safety control, so it belongs to `app.risk`, which the model layer cannot
  import. The lifecycle lives in `app.research`, which agents can reach.
- When live trading exists (M9), the monitor will also take the lifecycle's own
  LIVE → PAUSED transition, which the system may already take.

Rules, each enforced by the service and by a database trigger:
- **Who.** The owner or a system principal may hold. Only the owner may release. Agents
  may do neither. The API re-authenticates the owner (password and fresh TOTP) to release,
  as for the kill switch.
- **Append-only.** No UPDATE, DELETE or TRUNCATE. Events for one version alternate, so a
  second hold or a release of a version not held is refused. Holding a held version
  through the service is a no-op that reports `changed: false`: a monitor that sees the
  same breach twice must not fail.
- **What a hold blocks.** Opening exposure only:
  - a risk check of an `open_long` intent from a held version fails with
    `strategy_hold`;
  - the executor refuses to place an entry for a held version even if its approval came
    before the hold, so an approval in flight cannot slip through.
- **What it does not block.** Exits (`close_long`), protective stops and take profits,
  reconciliation and accounting. Reducing exposure is never blocked, as in the lifecycle.
- **Decisions keep being recorded.** The decision job does not look at holds. A held
  version's decisions are still recorded, which is the forward record the owner needs to
  judge whether to release it; the risk gate is where they stop.
- **Fail closed.** If the hold state cannot be read, the executor refuses entries.
- **Each event records** the reason, the source (`owner` or `monitor`), the predefined
  condition that triggered it (monitor holds only) and the principal. An audit event is
  written in the same transaction.

Routes: `GET /risk/holds`, `POST /risk/holds` (owner), `POST /risk/holds/release` (owner,
re-authenticated).

## 4. Monitoring policy and version health (slice B)

**The policy.** `monitoring_policies` holds the owner's thresholds, stored like the risk
policy (ADR 0009 §2): append-only versions per environment (only `paper` in v1), accepted
only from the owner, only as the next version, with a content hash checked on load. The
API re-authenticates the owner (password and fresh TOTP) to publish, and the caller names
the version it replaces. A policy that does not parse or match its hash is never used,
and no older version is used in its place. No default policy ships; with none, nothing is
evaluated. Contract v1 (`app.monitoring.policy`), each threshold a `hold_at_*` value that
a measured value breaches once it **reaches** it:

| Field | Measured |
|---|---|
| `hold_at_version_drawdown` | the version's net paper PnL below its own peak, in quote currency |
| `hold_at_consecutive_losses` | closed trades in a row, most recent last, each a net loss after fees (1–100) |
| `hold_at_consecutive_data_no_trades` | newest decisions in a row that were no-trades for stale, invalid or too-short data (1–1000) |
| `hold_at_decision_gap_bars` | closed bars of the version's timeframe since its newest decision, or since it entered its state (1–1000) |

The bounds only refuse values no plausible policy needs; they are not recommendations.
A drawdown in quote currency, not percent, because a paper version has no capital of its
own: its account is shared, and a percentage of the account would move with the other
versions.

**Health** (`app.monitoring.health`, pure functions). For every version in a paper state,
or with orders (a version moved back to research may still hold a position), from its
fills, its newest 1000 paper decisions and the account's marks:
- trades are round trips per instrument, net of fees on both sides;
- net PnL is realised (average cost) less fees plus unrealised at the marks. An open
  position without a mark leaves net PnL and drawdown unmeasured (null), never guessed,
  and an unmeasured drawdown is not a breach: the risk gateway already refuses entries
  while the account's marks are stale;
- the peak is taken over the net after each fill and the net now, starting from zero.
  After each fill, open positions are valued at the newest price known then (the last
  fill in that instrument), so price swings between fills are not seen.

**After a release** the conditions are measured afresh from the owner's newest release,
so a breach the owner has looked at does not hold the version again a minute later: the
losing streak counts trades closed since, the data streak decisions on bars that closed
since, the gap bars since, and the peak starts from the version's net PnL at the release,
with open positions valued at the account's marks then (the newest snapshot at or before
it). An open position without a mark then leaves the drawdown unmeasured. Lifetime
figures (trades, wins, losses, realised PnL, fees, net) always cover every fill. The
health view shows `measured_since`.

Every figure is labelled `simulated (paper)`. `GET /monitoring/health` (owner) shows each
version's health and which conditions of the active policy it has reached, or why no
policy is in force. Evaluating a breach is a pure function of the policy and the health,
so the monitor (§5) and this view always agree.

Routes: `GET /monitoring/policy`, `GET /monitoring/policies`, `POST /monitoring/policies`
(owner, re-authenticated), `GET /monitoring/health` (owner). `app.monitoring` sits above
`app.risk` and below `app.execution`; import contracts keep the model layer from reaching
it and keep the policy and health modules free of database, network and model clients.

## 5. The monitor (slice C)

`app.monitoring.monitor` runs once in every execution cycle (ADR 0010 §13), after
protective orders are sent and before approvals are executed, so a breach found in a pass
stops the version's entries in the same pass. It acts as the system principal.

- **With a verified policy**, every monitored version that is not already held is
  measured (§4). One that has reached any condition is held (source `monitor`, the first
  condition named, every breached condition and its threshold in the reason), and a
  `strategy_held` warning is raised in the same transaction. The cycle delivers it like
  any alert. A held version is not measured again until the owner releases it.
- **A release wins over an older measurement.** The hold is written only if the owner's
  newest release is the one the measurement started from: a release that lands between
  the measurement and the hold is respected, and the next pass measures from it.
- **Without a usable policy** (none published, or the newest failing verification),
  nothing is held, and a `monitoring_unconfigured` warning says so. It is raised once per
  cause and counts occurrences while open. Once acknowledged it is not raised again for
  that cause, so the owner is not told the same thing every minute. A new cause, such as
  a newer version failing verification, raises a new one.
- **Neither warning halts trading.** A hold already stops the version's entries, and
  other versions are unaffected.
- **Failures.** If the monitor cannot finish (the database cannot be read, or anything
  else), no approval is executed in that pass. Marking and alert delivery still run, and
  the error goes to the job record. Protective orders are sent before the monitor runs,
  so a monitor failure never delays them.
- **It only holds.** It never releases, closes a position, changes a lifecycle state or
  edits a policy.

Alert kinds: migration 0030 adds `strategy_held` and `monitoring_unconfigured` (warning,
not halting). Its downgrade restores the old list as `NOT VALID`, keeping alerts already
raised.

**Web.** `/monitoring` (owner) shows the holds, with a by-hand hold and a re-authenticated
release; every version's health, labelled simulated (paper), with its breaches; and the
monitoring policy, with a publish form that has no defaults. The browser proxy allows the
`monitoring` API root.

## 6. Drift (slice D)

Drift sets a version's paper results against the expectation it was promoted on
(`app.monitoring.drift`, pure functions).

**The baseline** is the walk-forward test windows of the version's newest successful
backtest that had finished when it first entered paper trading: the run whose
`walk_forward_evidence` the promotion rested on. A run that did not show that evidence, no
run at all, or a version that never entered paper trading gives no baseline, and the
health view says which. From those windows:

| Figure | Expected (backtest) | Measured (paper) |
|---|---|---|
| Trade frequency | test trades over test bars | closed trades over closed bars since the start of the sample |
| Expectancy per trade | mean net return per trade, in % of what the entry cost (fee included), weighted by each window's trades | the same, from the version's round trips |
| Cost per trade | the modelled round trip: fee, half spread and slippage on both sides, in bps of the entry | fees plus the spread and slippage recovered from each fill's price and its order's cost model (a limit fill has none), in bps of the entry |

The modelled round trip assumes both sides cross the spread; a take profit fills as a
limit and does not, so the backtest figure is the most a modelled trade costs and a paper
take profit can only make the paper side look cheaper.

**The sample** starts when the version entered paper trading, or at the owner's newest
release if later (as for the other conditions, §4), so a drift breach the owner has looked
at is measured afresh.

**Verdicts.** Policy contract 2 adds a required `drift` section:

| Field | Meaning |
|---|---|
| `min_trades` (1–1000) | no verdict below this many paper trades in the sample; for frequency, unless the baseline expected at least this many over the same bars, so a version that stopped trading is still judged |
| `hold_at_expectancy_shortfall_pct` (optional) | walk-forward expectancy less paper expectancy, in percentage points |
| `hold_at_frequency_ratio` (optional, above 1) | paper frequency off the expected frequency by this factor, either way; no trades against an expectation is unbounded |
| `hold_at_cost_excess_bps` (optional) | paper cost per trade above the modelled round trip |

A threshold left out is measured and shown but never holds. Drift breaches are conditions
(`drift_expectancy`, `drift_frequency`, `drift_cost`) evaluated with the others, so the
monitor (§5) holds on them in the same way. Contract 1 policies still load and verify with
their original hash, and have no drift conditions; new policies were published as contract
2 until contract 3 (below). As with the other thresholds, none ships and the values are the owner's.

Every drift figure names its sample and its basis, `simulated (paper) against backtest
(walk-forward test windows)`. A difference between them is an association: it does not
show why, and it is not evidence that the paper period was unlucky or the backtest wrong.

`GET /monitoring/health` gives each version's `drift`; `/monitoring` shows it beside the
other figures, and the policy form has the drift section, with no defaults.

**Contract 3: the platform drawdown ceiling.** Contract 3 keeps the drift section and adds
a required `max_strategy_drawdown_pct` (above 0, at most 100, at most 4 decimals): the
highest maximum drawdown any strategy may declare (ADR 0006 §2a). Paper evidence v2 (§9)
refuses a version whose declared limit is above it; the declaration is never clamped down
to it. There is no default, as for every other threshold. New policies are published as
contract 3 only; contracts 1 and 2 still load and verify with their original hash and have
no ceiling, so under them no version can meet paper evidence v2 until the owner publishes
a contract 3 policy.

## 7. Research tasks and recommendations (slice E)

**A finding.** Each hold the monitor makes records a `monitoring_findings` row in the same
transaction: the version, the hold, every condition reached with its measured value,
threshold and detail, the basis and the start of the measurement. Findings are
append-only, and only a system principal writes one (a database trigger). The monitor
then queues a `research.monitoring_finding` job. That is its only link to the research
layer: monitoring still imports nothing from it, so a research failure cannot stop a hold.

**A research task.** The job, run as the new `research-desk` system principal, opens one
hypothesis in the strategy's research ledger and one `research_tasks` row per finding; a
retried job opens nothing more. The text is built from the finding by fixed templates, one
per condition; no model writes it. The statement names the version, the condition and the
measured figures, states what may have weakened, and ends: *an observed association
between this version and the monitoring condition; no cause has been shown*. The
falsification says what would refute it (for example, a drift that does not recur over a
fresh paper period at least as long) and that a refutation on paper is no evidence for
live trading.

**Research changes no running version.** From an open task, anyone who may request an
AI draft (`strategies:write` and `knowledge:read`) may ask for one at
`POST /research/tasks/{id}/draft`, with reviewed claims as for any draft. The draft is a
child of the version under research (`parent_number`, which may differ from the newest
version), and the model also reads the finding, as data, with its caveat (prompt
`spec-draft-v2`). The result is a new DRAFT version that goes through every gate. Nothing
edits, moves, releases or retires the version under research.

**Closing.** Only the owner closes a task, once, with an outcome (`confirmed`, `refuted`,
`inconclusive`) and a reason (enforced in the database too). Closing changes no version.

**Recommendations.** `GET /research/recommendations` (owner only) gives, for each version,
from its newest task:

| Task | Version | Recommendation |
| --- | --- | --- |
| open | live | pause it (M9) |
| open | held | keep it held |
| confirmed | not retired | retire it |
| refuted | still held | release the hold |
| inconclusive | still held | the owner's call |

Each carries the association caveat and says it is advisory: the API pauses, releases and
retires nothing. Those remain the owner's actions at `/risk/holds` and in the lifecycle.
The research report (format 2) lists the tasks with the caveat; `/monitoring` shows the
tasks, the recommendations and a close form.

## 8. Version comparison (slice F)

`GET /strategies/{id}/compare?a=&b=` (`strategies:read`, read only) sets two versions of
one strategy side by side:

- each version's state, parent, spec hash and whether it is executable;
- the spec diff from version a to version b, leaf by leaf, as stored diffs are;
- each version's newest successful backtest, labelled `backtest (simulated on historical
  data)`: in-sample and out-of-sample headline figures (net return, drawdown, trades,
  expectancy, profit factor, Sharpe, exposure, buy and hold over the same window) and the
  walk-forward folds, stitched test return and test trades. Win rate is not a headline;
- each version's paper results where it is monitored, labelled `simulated (paper)`:
  trades, net, fees, drawdown, whether it is held, and its drift figures.

A version without a successful backtest, or not in paper trading, gets a block that says
so instead of empty figures. Backtest and paper figures stay in separate blocks and
tables; the response and the page state that every figure is simulated, that neither basis
is a live result and that figures compare only within one basis. Two backtest runs may
differ in data and costs; the page points to each run. The strategy page has a compare
form with the tables.

## 9. Paper evidence and approval for live (slice G)

ADR 0006 §5 left two lifecycle requirements unsatisfiable until the milestones that could
produce them: `paper_evidence` (M7) and the owner's re-authentication (M8). Both milestones
shipped without wiring them, so no version could reach `ELIGIBLE_FOR_REVIEW` (found by the
[M9 readiness review](../M9_READINESS.md)). Slice G wires them. Live trading stays
impossible: `APPROVED_FOR_LIVE -> LIVE` still needs `LIVE_TRADING_SUPPORTED`, which is false.

**Granted, never stored.** `registry.satisfied_requirements` still never reports either
requirement. The API proves them for one move and passes them to `registry.transition` as
`granted`, which accepts only these two (anything else is a `ValueError`) and accepts
re-authentication only from an owner. The audit event records what was granted. A caller
that proves nothing, such as a script or a future job, gets the old fail-closed behaviour.

**Paper evidence policy v1** (`app/monitoring/evidence.py`). Like validation policy v1
(D7), these are research thresholds that Claude chose, fixed before any paper result was
seen. They are not trading risk limits, and the owner may ask for a stricter version:

| Condition | v1 |
|---|---|
| Days in the window | at least 30 |
| Closed paper trades in the window | at least 15 (the out-of-sample floor) |
| Paper net result after fees, open positions marked | positive; unvalued fails |
| Monitoring hold on the version | none |
| Open halting alert (e.g. a reconciliation mismatch) | none |

The window is the drift window (§6): from the version's first entry into paper trading,
or from the owner's newest release of a hold if later. Every unmet condition is listed. The
verdict is judged in the same transaction as the move, and it is labelled `simulated
(paper)`. It is returned with a refusal, by `GET /strategies/{id}/versions/{n}/paper-evidence`
(strategies:read), and in the research report for versions in paper trading.

**Re-authentication.** A transition request may carry `password` and `totp_code`. They are
checked only when the step needs re-authentication and the caller is the owner. A wrong
pair is a 403, checked in its own transaction so failure counters are kept. Without them,
the step is refused with `owner_reauthentication` unmet. The report marks a step the owner
can take this way with `reauthenticate`, and the web page asks for the password and a fresh
code for it, sends them once and clears them.

## 10. Slices

| Slice | Delivers |
|---|---|
| **A** ✅ | This ADR. Strategy holds: migration, `app.risk.holds`, the `strategy_hold` risk check, the executor's entry refusal, owner API routes. |
| **B** ✅ | Monitoring policy v1 (§4): owner-only, re-authenticated, append-only and hash-checked like the risk policy, with validation bounds and no defaults. Per-version paper health (PnL, drawdown, trades, consecutive losses, decision gap, consecutive data no-trades) and breach evaluation, shown read-only at `/monitoring/health`. |
| **C** ✅ | The monitor (§5): a step of the execution cycle that holds a version on a breach (source `monitor`, the condition named) before approvals are executed, raises a non-halting `strategy_held` alert and notifies. With no usable policy it holds nothing and raises one `monitoring_unconfigured` warning per cause. Measurement restarts at the owner's release. The `/monitoring` web page: holds with release, health, and the policy. |
| **D** ✅ | Drift (§6): paper results compared with the walk-forward expectation the version was promoted on (trade frequency, expectancy per trade, cost per trade), with the sample size stated and no verdict below the policy's minimum trade count. A drift breach is a condition the policy may make holding. |
| **E** ✅ | Research tasks and recommendations (§7): a drift or health finding opens a research hypothesis and may draft a child version in DRAFT through the existing drafting path; it never edits or moves the running version. Pause and retirement recommendations for the owner. Reports state that observed associations are not shown to be causes. |
| **F** ✅ | Version comparison (§8): API and web view setting two versions side by side (spec diff, backtest and walk-forward metrics, paper results), each figure labelled by basis (backtest, paper). |
| **G** ✅ | Paper evidence and approval (§9): paper evidence policy v1 judged from paper health, owner re-authentication on approval, both granted for one move and audited. Live stays shut. |

## Consequences

- An automatic stop exists before any live code does, and it is held to the kill switch's
  standards: append-only, owner-only release, enforced in the database.
- A hold is another reason an approved paper entry may not execute. The executor reports
  it as not executable, like an expired approval.
- With no monitoring policy, nothing is held automatically; the owner is told once.
- Drift compares paper results only with the backtest the version was promoted on, so a
  version promoted without walk-forward evidence (by hand, in a test) has no drift verdict.
  Small samples get no verdict at all, by design.
- Every monitor hold now opens a research task; with many holds the owner gets many tasks.
  They cost no model call, and closing one is quick, but they are not deduplicated across
  holds of the same version.
- Pausing a live version (M9) will need the monitor to take the lifecycle transition as
  well as the hold; that is deferred with live trading itself.
