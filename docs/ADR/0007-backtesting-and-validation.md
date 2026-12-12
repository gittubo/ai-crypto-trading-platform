# ADR 0007: Milestone 4: backtesting and validation

- Status: Accepted (implemented)
- Date: 2026-12-11
- Context: M4 turns an executable `StrategySpec` (ADR 0006) into simulated results that
  can be trusted not to flatter it. CLAUDE.md §7 and blueprint §4.5, §13 require: no
  look-ahead, modelled fees, spread and slippage, chronological splits with out-of-sample
  and walk-forward tests, baselines, a full metric suite with caveats, counted trials,
  and reproducibility. Plan risks A8 (candle timing) and A9 (fill realism) land here.

## 1. Where the engine lives

`app.quant` holds pure functions: a result depends only on the spec, the bars and the
stated assumptions. An import-linter contract forbids it the database, jobs, auth,
settings, network and model clients, as for `app.strategies`. Loading a dataset snapshot,
running the job and storing results belong to `app.research`, which may import both.

## 2. The backtest engine (implemented in slice A)

`app/quant/backtest.py`, `run_backtest(spec, bars, costs, initial_equity)`.

**Timing (A8).** The rules are evaluated at the close of bar *i* on bars `0..i`. An
order decided there fills at the open of bar *i + 1*. The engine never fills at the
close a decision was made on, and takes no decision on the last bar (there is no next
open) or before the spec's warm-up. An ATR stop or target uses the ATR known at the
decision bar, not one that includes the fill bar.

**Fills (A9), all chosen to be pessimistic:**

| Event | Fill |
|---|---|
| Market entry | next open plus half the spread plus slippage, plus the taker fee |
| Rule exit, holding-time exit | next open less half the spread and slippage, less the fee |
| Stop | its level less spread and slippage; **the open** if the bar gaps through it |
| Take-profit | its level, only if the price trades **beyond** it (a touch is not a fill) |
| Stop and target in one bar | the stop (the order inside a bar is unknown) |
| Open at the end of data | last close less spread and slippage, less the fee |

**Costs** are a `CostModel` in basis points, recorded with every result: by default a
10 bp taker fee each side, 5 bp half-spread and 5 bp slippage, so about 40 bp per round
trip. That is deliberately worse than a liquid major pair on a large venue. The venue is
not yet chosen (D1b), so venue fee schedules wait for it. Each cost is limited to 0–500 bp.

**Position model.** Long only, one position at a time, one instrument per run. Each
entry spends the spec's fixed fraction of current equity, fee included. Positions are
never leveraged, and an entry whose stop would sit at or below zero is skipped and
counted. Portfolio-level simulation across a spec's instruments is deferred; until then
each instrument is run, and reported, separately.

**Refused input.** A spec with open questions; bars that are not contiguous candles of
the spec's timeframe; non-positive or non-finite prices; a high or low that does not
contain the open and close; a non-positive starting equity. The engine fails closed
instead of guessing over a gap.

**Numbers.** Prices and equity are floats. The evaluator is float-based already, and
IEEE arithmetic gives the same result for the same inputs, which is what reproducibility
needs. Money that becomes real orders (M6 sizing) uses `Decimal`.

**Labelling.** Every result carries `label = "backtest"`. Nothing in it counts as
evidence until §4's validation has run.

Tests: `tests/quant/test_backtest.py`, 13 tests:
- hand-checked fills and costs;
- every refusal;
- two Hypothesis properties: a run on bars `0..k` equals the first *k* bars of a run on
  all bars, and rewriting every later bar changes nothing up to *k*;
- accounting and no-leverage checks;
- a pinned regression result on a fixed generated walk of 1,000 bars.

Negative gates (each sabotage makes a test fail):
- deciding on the next bar's signal;
- using the fill bar's ATR;
- filling a target on a touch;
- checking the target before the stop;
- filling a gapped stop at its level.

## 3. Metrics and baselines (implemented in slice B)

`app/quant/metrics.py`: `compute_metrics(result, timeframe)` and
`compare(result, bars, timeframe)`.

**What is measured:**
- **Account curve.** The curve is the account as it went: starting equity, the
  marks at each close, and then final equity after exit costs in place of the last
  close's pre-cost mark.
- **Returns:** net return, and an annualised return only for at least a year of data
  (bars are 24/7, as crypto trades every day). For a shorter run it is absent and a
  caveat says why. A short run is never scaled up to a year.
- **Drawdown:** maximum depth in percent and its duration in bars (the longest stretch
  below a previous high).
- **Activity:** exposure, turnover (traded value over average equity) and trade count.
- **Per trade:** win rate, average win and loss, expectancy (currency and percent),
  profit factor (absent when nothing lost), the three worst trades, and nearest-rank
  percentiles of trade returns. Nearest rank means every percentile is a return that
  actually occurred.
- **Sharpe and Sortino:** from per-bar returns, annualised. They are absent below 30
  returns, or when dispersion is under 1e-12, because rounding noise would otherwise
  produce absurd ratios.
- **Fees paid.**

**Caveats travel with the numbers:**
- Win rate is labelled insufficient on its own.
- Sharpe and Sortino carry a fat-tails warning and their sample size.
- A strategy with fewer than 30 trades is told it cannot yet tell an edge from luck.

**Baselines.** `compare` runs no-trade and buy-and-hold on the same bars, under the same
cost model, from the strategy's first possible entry. Buy-and-hold is fully invested:
the plain alternative to running the strategy at all. It reports `beats_buy_and_hold`
and `beats_no_trade` on net return after costs. Neither is evidence by itself; §4
decides what is. Comparing a result against bars it was not computed on is refused.

**Capacity (added before M9, engine version 3).** Every comparison also carries
`capacity`: each entry and exit fill's quantity as a percentage of the traded volume of
the bar it filled in, reported as the maximum and the median, at the run's starting
equity. Fills in bars with no recorded volume are counted and called out, because they
could not have happened as simulated. Participation grows in proportion to account size;
a caveat says so. Stored runs carry it in each evaluation (`capacity`). This is a
measurement only. A participation limit is a risk-policy number for the owner (D6), and
the pre-trade check that enforces it is M9 work. Tests in `tests/quant/test_metrics.py`
work it by hand (5% and 10% gives a maximum of 10 and a median of 7.5), cover a fill in
an empty bar and a run with no trades, and check that it rides with `compare`. The
negative gate (measuring the entry bar twice instead of the exit bar) fails.

Tests: `tests/quant/test_metrics.py`, 9 tests:
- hand-checked metrics for a losing trade, drawdown depth and duration, annualisation,
  and Sharpe and Sortino;
- percentiles and buy-and-hold by hand;
- baselines on the same costs and start, and refusals.

Negative gates (each sabotage makes a test fail):
- annualising under a year;
- giving ratios on 2 returns;
- running baselines on default costs;
- starting buy-and-hold at bar 0;
- keeping the pre-cost last mark.

Slice A's look-ahead property test had a defect: when the prefix was the whole series,
the forced end-of-data close was compared on one side only. Hypothesis found it in CI.
The test now excludes that close from both sides. The engine was not at fault.

## 4. Validation (implemented in slice C)

`app/quant/validation.py`, pure like the engine.

### 4.1 Parameters

- A search space is `{"<dotted path>": [values]}`, for example
  `{"entry.left.period": [5, 10, 20]}`. The grid is every combination, keys in sorted
  order, capped at 500 configurations. Values must be numbers and may not repeat.
- `bind` replaces only numeric leaves that already exist under `entry` or `exit`, then
  re-validates the whole spec. It never changes a rule's shape. `sizing` and `market` are
  refused: how much to risk, and where, are risk decisions, not research parameters.

### 4.2 The split

- The policy's `in_sample_fraction` (0.7) splits the bars by time. Every configuration
  runs in sample. The one with the highest in-sample net return, among those with at
  least `min_trades_in_sample` trades, is chosen; a tie goes to grid order. Only that one
  runs on the holdout, once. If none qualifies, the holdout is not used at all.
- A window `[start, end)` runs from `start - warmup` so indicators are ready, takes no
  decision before `start`, and is cut there. Earlier bars serve only as warm-up history.
  No position carries across the split, and any position open at `end` closes there.
- Tests pin both directions. Changing every holdout bar leaves the in-sample results and
  the choice unchanged. Changing bars before the warm-up leaves the holdout result
  unchanged.
- The report keeps `in_sample` and `out_of_sample` evaluations apart, each labelled. With
  more than one configuration it says that the in-sample figure is the best of N and
  biased upwards, and that the holdout should be expected to do worse.

### 4.3 Walk-forward

Anchored and expanding. The first `walk_forward_train_fraction` (0.4) of the bars trains.
The rest is cut into `walk_forward_folds` (4) consecutive test windows. Each fold re-runs
the grid on every bar before its window, chooses as in §4.2, and runs the choice once on
that window. The report compounds the windows' net returns, counts their trades and
gives the share of profitable windows.

### 4.4 Trials

Every backtest run is a trial: the grid size plus one for the split, and again per fold.
The reports carry the count. Slice D charges it to the experiment's budget before
anything runs, so a search that would exceed the budget is refused rather than truncated.

### 4.5 The evidence policy

`ValidationPolicy` is frozen and versioned. Version "1" is declared here, before any
strategy has been judged by it. A change is a new version, and `assess` refuses a report
made under another version. These are research thresholds, not trading risk limits; those
stay with the owner (D6).

| Requirement | Every condition must hold |
|---|---|
| `backtest_evidence` | a configuration was chosen; ≥ 30 trades in sample; net return > 0 and expectancy > 0 after costs; drawdown ≤ 35%; with a grid, ≥ 50% of configurations profitable in sample |
| `out_of_sample_evidence` | the holdout ran; ≥ 15 trades; net return > 0 and expectancy > 0; drawdown ≤ 35% |
| `walk_forward_evidence` | ≥ 30 trades across the test windows; compounded net return > 0; ≥ 60% of windows profitable; no window's drawdown > 35% |

`assess` returns one verdict per requirement, naming every unmet condition. The
requirement names match the lifecycle's; slice D maps them onto it, since `quant` cannot
import `research`. Beating buy-and-hold is reported but is not a condition, because one
period's benchmark says little about edge, as §3 notes.

## 5. Runs from snapshots (implemented in slice D)

`app/research/backtests.py`, with the `backtest_runs` table from migration 0015. It sits
in `research` because it writes the ledger and the lifecycle's evidence; the engine and
the policy stay pure in `quant`.

### 5.1 Requesting a run

`POST /strategies/{id}/experiments/{x}/backtests` takes a version number, a snapshot name
and optional costs. Writers may call it; an agent's read-only scope gets 403. Before
anything is recorded, the request is refused if:

- the spec is not executable, or the version is DRAFT or RETIRED;
- the experiment's search space does not bind to the spec (422, as in §4.1);
- the snapshot does not exist (404), or holds another instrument or interval than the
  spec trades (409);
- any cost is below the `CostModel` default (422). A run may assume dearer trading, never
  cheaper;
- the trial plan does not fit the experiment's remaining budget (409).

The trial plan is fixed up front: for the split and for each walk-forward fold, one trial
per grid configuration in sample plus one for the holdout. Every trial is registered in
one statement, all or none, with parameters naming its window, segment and
configuration. Only then is the run inserted as `queued` and a `quant.backtest` job
enqueued. The registration and the request each write an audit event.

Each run records its provenance: the version and its spec hash, the snapshot name and
SHA-256, the engine version (`app.quant.ENGINE_VERSION`, bumped whenever results would
change), the code revision (`CODE_REVISION`, null when not configured), the cost model,
the policy version, the search space, and the trial range.

### 5.2 Running it

The worker locks the run and marks it `running`. Before computing anything it checks
that the policy version and the engine version are the ones it applies, that the
version's spec hash is unchanged, and that the snapshot still hashes to the recorded
SHA-256. It then loads the snapshot's candles (re-verifying the hash), refuses gaps and
impossible candles (§2), and runs the split and the walk-forward off the event loop.

- On success, each trial's result is stored through `ledger.record_trial_results`, which
  only the SYSTEM principal `quant-pipeline` may call. A holdout that never ran because
  no configuration qualified (§4.2) is recorded as ABANDONED with that reason, not
  dropped. The run stores the report and one verdict per requirement.
- On any input failure (hash mismatch, changed spec, other engine or policy, bad bars),
  every trial of the run is marked FAILED and the run `failed` with the reason. The
  trials still count against the budget. Nothing fails open.

### 5.3 Evidence

The lifecycle reads evidence from the strategy version's latest succeeded run, and
only when that run was assessed under the current policy version. A later run that
fails a requirement therefore withdraws it: the owner cannot keep an older, better run
as evidence. This narrows cherry-picking. It does not eliminate it, which is why every
trial is counted and shown. Evidence satisfies a requirement only for an executable
spec. The quant pipeline attaches results; it moves no strategy between states.

### 5.4 Integrity in the database

A trigger on `backtest_runs` allows an INSERT only as `queued` with every outcome column
empty, and an UPDATE only from `queued` or `running`, changing only outcome columns.
Rows are never deleted, and a statement-level trigger refuses TRUNCATE. Check
constraints tie `result` and `verdicts` to `succeeded`, `error` to `failed`, and
`finished_at` to a final status.

### 5.5 Reading results

`GET /strategies/{id}/backtests` and `GET /strategies/{id}/backtests/{run_id}` are
available to readers. Every run is labelled `backtest`. The research report lists the
runs under `results.backtest`. Once one has succeeded, its statement says that these
are simulations, that no paper or live result exists, and that a backtest alone does not
show a strategy works. The markdown gives each run its own "(simulated)" section with
provenance, costs, the in-sample and holdout segments kept apart, the walk-forward
windows, the caveats, and each requirement as met or not met, with reasons.

Known limits: real snapshots with gaps fail the run rather than being patched, and the
code revision is recorded only when the deployment sets it.

## 6. Web views (implemented in slice E)

The strategy page (`apps/web/app/strategies/[id]`) gains a "Backtests (simulated)"
section. Input checks and number formatting live in `apps/web/lib/backtests.ts`, tested
with `node --test`. The API validates every request again and stays the authority.

- **Each run** is a card titled "Backtest N (simulated)". The in-sample chosen
  configuration and the holdout are separate rows of one table, each beside buy-and-hold
  and no-trade over the same period. A holdout that never ran says so instead of showing
  zeros. The walk-forward windows follow, then the caveats (each once), then each
  requirement as met or not met with every reason, and provenance (hashes, engine, code
  revision, policy, costs, search space) behind a disclosure. A failed run shows its
  error and says that its trials still count. Drawdown is shown as a size, never with a
  sign.
- **While a run is queued or running**, the page reloads the report every 5 seconds
  until it finishes. A failed reload keeps the last report on screen.
- **Requesting a run** offers only executable versions past Draft and not Retired, and
  only open experiments, with the trials left in each. The snapshot is typed by name:
  snapshots are created and verified with the command line, and no snapshot API is
  added for this. Costs are blank for the defaults, or all three, none below its
  default. A cheaper cost is refused in the browser before any request is sent, and the
  API refuses it too.
- **Declaring an experiment** is on the same page, because a backtest needs one. The
  form says that a declaration cannot be changed afterwards (the database enforces it)
  and shows how many trials each backtest of the search space will use, using the
  API's plan: (configurations + 1) for the split and for each of the 4 folds.

Checked in a browser against a report produced by the API's own test flow: a run that
earns evidence, one where nothing qualified, and one still queued. The checks covered
the labels, the "not run" rows, the verdicts, the local refusal of a cheaper cost, the
body of the request sent, how an API refusal is shown, the trial hint, and the
auto-refresh.
