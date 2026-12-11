# ADR 0007: Milestone 4: backtesting and validation

- Status: Accepted (sections 2–3 implemented; 4–6 planned)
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

## 4. Validation (slice C, planned)

- Chronological in-sample and out-of-sample splits, declared before the run.
- Walk-forward windows.
- Parameter sensitivity: a declared search space run as trials of an experiment, so each
  one counts against the M3 ledger's budget.
- The report keeps in-sample and out-of-sample results apart and never merges them.
- The thresholds that satisfy `backtest_evidence`, `out_of_sample_evidence` and
  `walk_forward_evidence` are declared in a versioned policy before results are seen.

## 5. Runs from snapshots (slice D, planned)

- A backtest job runs a version on a named dataset snapshot. It verifies the snapshot's
  hash first and refuses a mismatch.
- It records the code version, spec hash, snapshot hash, cost model and parameters, then
  stores the result as the trial's result through the SYSTEM-only path.
- The research report then lists these results under "backtest".

## 6. Web views (slice E, planned)

Run a backtest, and show its result with the in-sample and out-of-sample split and the
baselines.
