import assert from "node:assert/strict";
import { test } from "node:test";

import {
  allocationLine,
  criterionLabel,
  criterionLine,
  describeStep,
  MARKET_DATA_NOTICE,
  MAX_DRAFT_CLAIMS,
  NOT_LIVE_READY_NOTICE,
  accountLine,
  paperEvidenceLine,
  paperMeasureLines,
  parseAllocation,
  parseClaimIds,
  SIMULATED_NOTICE,
  stateLabel,
  valuationLine,
} from "./strategies.ts";
import type { PaperEvidence } from "./types.ts";

test("states read as words", () => {
  assert.equal(stateLabel("out_of_sample"), "Out of sample");
  assert.equal(stateLabel("draft"), "Draft");
});

test("a step says what it does, or everything it still needs", () => {
  const base = { to_state: "backtesting", allowed: true, reduces_exposure: false, unmet: [] };
  assert.equal(describeStep(base), "Promote to Backtesting");
  assert.equal(
    describeStep({ ...base, to_state: "research", reduces_exposure: true }),
    "Move back to Research",
  );
  const blocked = {
    ...base,
    to_state: "out_of_sample",
    allowed: false,
    unmet: [
      { requirement: "executable", explanation: "Answer the open questions." },
      { requirement: "backtest_evidence", explanation: "Needs a backtest." },
    ],
  };
  assert.equal(
    describeStep(blocked),
    "Out of sample: blocked. Answer the open questions.; Needs a backtest.",
  );
  assert.equal(
    describeStep({ ...blocked, unmet: [] }),
    "Out of sample: blocked. Not allowed from here.",
  );
});

test("claim ids are positive whole numbers, deduplicated, within the limit", () => {
  assert.deepEqual(parseClaimIds("12, 13 14,12"), [12, 13, 14]);
  assert.deepEqual(parseClaimIds(" 7 "), [7]);
  for (const bad of ["", " , ", "0", "-1", "1.5", "1e3", "abc", "3, x"]) {
    assert.equal(parseClaimIds(bad), null, bad);
  }
  const many = Array.from({ length: MAX_DRAFT_CLAIMS + 1 }, (_, i) => i + 1).join(" ");
  assert.equal(parseClaimIds(many), null);
});

test("a step the owner confirms with credentials says so", () => {
  const step = {
    to_state: "approved_for_live",
    allowed: false,
    reauthenticate: true,
    reduces_exposure: false,
    unmet: [{ requirement: "owner_reauthentication", explanation: "Re-authenticate." }],
  };
  assert.equal(
    describeStep(step),
    "Promote to Approved for live (confirm with your password and a fresh code)",
  );
  assert.match(describeStep({ ...step, reauthenticate: false }), /blocked\. Re-authenticate\./);
});

test("paper evidence says its basis and every reason it is not met", () => {
  const base = { met: true, reasons: [], policy_version: "1", basis: "simulated (paper)" };
  assert.equal(
    paperEvidenceLine(base),
    "Paper evidence (policy 1, simulated (paper), not live): met.",
  );
  assert.equal(
    paperEvidenceLine({ ...base, met: false, reasons: ["too few trades", "held"] }),
    "Paper evidence (policy 1, simulated (paper), not live): not met. too few trades; held",
  );
});

const V2: PaperEvidence = {
  met: false,
  reasons: ["x"],
  policy_version: "2",
  since: "2026-01-01T00:00:00+00:00",
  days: 60,
  closed_trades: 30,
  net: "120",
  held: false,
  halting_alert: false,
  basis: "simulated (paper)",
  declared_max_drawdown_pct: "20",
  platform_ceiling_pct: "30",
  drawdown: {
    max_drawdown_pct: "12.5",
    problem: null,
    peak_nav: "1.2",
    peak_at: null,
    trough_nav: "1.05",
    trough_at: null,
    nav_now: "1.1",
    candles_valued: 4000,
  },
  shortfall: {
    fills: 70,
    weighted_adverse_bps: "9",
    max_adverse_bps: "40",
    over_model_pct: "10",
    modelled_per_side_bps: "10",
    stop_gap_fills: 2,
    stop_gap_bps: "30",
    stop_gap_loss: "12.5",
    problem: null,
    limit_bps: "15.0",
  },
  promotion: { run_id: 3, source: "recorded", modelled_per_side_bps: "10" },
  scope: "spot, long only",
};

const COSTS_HEAD =
  "Modelled costs (paper simulator fills against Coinbase 5m candle references; not observed execution)";

test("a policy v2 verdict shows its limits, drawdown, modelled costs and promotion run", () => {
  assert.deepEqual(paperMeasureLines(V2), [
    "Declared maximum drawdown: 20%; platform ceiling: 30%.",
    "Allocated-capital NAV drawdown (since 2026-01-01T00:00:00+00:00): 12.5% of the running " +
      "NAV peak, marked to completed 5m lows (4000 candles).",
    `${COSTS_HEAD}: 9 bps weighted over 70 fills (limit 15.0 bps; worst 40 bps; ` +
      "10% of fills above the backtest cost model). Stop gaps: 2 fills, 30 bps, loss 12.5.",
    "Promotion backtest: run 3 (recorded), modelled 10 bps per side.",
    "Scope: spot, long only.",
  ]);
});

test("a missing limit or an unmeasurable record is said plainly, and v1 has no lines", () => {
  const lines = paperMeasureLines({
    ...V2,
    declared_max_drawdown_pct: null,
    platform_ceiling_pct: null,
    drawdown: { ...V2.drawdown!, max_drawdown_pct: null, problem: "no 5m candle" },
    shortfall: null,
    promotion: { run_id: null, source: null, modelled_per_side_bps: null },
  });
  assert.equal(lines[0], "Declared maximum drawdown: none; platform ceiling: not configured.");
  assert.equal(
    lines[1],
    "Allocated-capital NAV drawdown (since 2026-01-01T00:00:00+00:00): not measurable (no 5m candle).",
  );
  assert.equal(lines[2], "Promotion backtest: none found.");
  const v1: PaperEvidence = {
    met: true,
    reasons: [],
    policy_version: "1",
    since: null,
    days: 40,
    closed_trades: 20,
    net: "1",
    held: false,
    halting_alert: false,
    basis: "simulated (paper)",
  };
  assert.deepEqual(paperMeasureLines(v1), []);
});

const V3: PaperEvidence = {
  ...V2,
  policy_version: "3",
  shortfall: undefined,
  modelled_costs: { ...V2.shortfall!, kind: "modelled" },
  drawdown: { ...V2.drawdown!, max_exposure_pct: "80", method: "allocated-capital NAV drawdown" },
  criteria: [
    { name: "window_days", status: "met", detail: "60 days" },
    { name: "drawdown", status: "not_met", detail: "12.5% above 10%" },
    { name: "execution_shortfall", status: "unmeasured", detail: "cannot be observed in paper" },
  ],
  valuation: {
    status: "stale",
    valued_at: "2026-03-01T00:00:00+00:00",
    age_seconds: 1500,
    max_age_seconds: 1200,
    open_instruments: ["BTC-USD"],
    source: "Coinbase 5m",
  },
  market_data: "Coinbase 5-minute candles",
  live_readiness: "not live ready",
};

test("a policy v3 verdict names its drawdown method, exposure, costs as modelled, and valuation", () => {
  const lines = paperMeasureLines(V3);
  assert.ok(lines.includes("Drawdown method: allocated-capital NAV drawdown."));
  assert.ok(
    lines.includes(
      "Largest exposure: 80% of NAV held in positions at a close (an exposure measure, not a drawdown).",
    ),
  );
  assert.ok(lines.some((l) => l.startsWith(`${COSTS_HEAD}: 9 bps`)));
  assert.ok(lines.some((l) => l.startsWith("Valuation STALE (marks of 2026-03-01T00:00:00+00:00)")));
  for (const line of lines) assert.ok(!line.startsWith("Execution shortfall"), line);
});

test("every criterion shows its status, and unmeasured never reads as met", () => {
  assert.deepEqual(V3.criteria!.map(criterionLine), [
    "Paper window: met. 60 days",
    "Allocated-capital NAV drawdown: NOT MET. 12.5% above 10%",
    "Observed execution shortfall: UNMEASURED (never counts as met). cannot be observed in paper",
  ]);
  assert.equal(criterionLabel("something_new"), "something_new");
});

test("a valuation is current only when fresh", () => {
  assert.equal(valuationLine("fresh", "t"), "Open positions valued from current marks (marks of t).");
  assert.match(valuationLine("stale", "t"), /STALE .* not current and is not used/);
  assert.match(valuationLine("unavailable", null), /UNAVAILABLE: an open position has no mark/);
  assert.equal(valuationLine("not_needed", null), "No open positions: nothing to value.");
  assert.equal(valuationLine(undefined, null), "Valuation status not reported.");
});

test("the shared notices say simulated, Coinbase-only, and not live ready", () => {
  assert.match(SIMULATED_NOTICE, /Simulated \(paper\)/);
  assert.match(MARKET_DATA_NOTICE, /Coinbase 5-minute candles/);
  assert.match(MARKET_DATA_NOTICE, /not proof of executable prices or liquidity on any other exchange/);
  assert.match(NOT_LIVE_READY_NOTICE, /does not establish live readiness/);
});

test("an allocation is zero or more, with at most 8 decimals", () => {
  assert.equal(parseAllocation(" 2500.5 "), "2500.5");
  assert.equal(parseAllocation("0"), "0");
  assert.equal(parseAllocation("1000000000000"), "1000000000000");
  for (const bad of ["", "-1", "1e3", "1.123456789", "1000000000000.01", "abc"]) {
    assert.equal(parseAllocation(bad), null, bad);
  }
});

test("the allocation line says what may be spent, and that positions are not cash", () => {
  assert.match(allocationLine(null, null), /No allocation/);
  const capital = { bought: "200", sold: "110", fees: "1.5", cash: "908.5" };
  const line = allocationLine("1000", capital);
  assert.match(line, /Cash 908\.5/);
  assert.match(line, /simulated/);
  assert.match(line, /not cash/);
  assert.equal(allocationLine("1000", null), "Allocated 1000 (simulated).");
});

test("a verdict and a version name their account and its pause", () => {
  const paused = "entries paused (A17) since 2026-12-23";
  const verdict = { ...V2, account_id: "legacy", accounting_model: "legacy", entries_paused: paused };
  assert.match(paperEvidenceLine(verdict), /account legacy\) \[entries paused \(A17\) since 2026-12-23\]: not met/);
  assert.doesNotMatch(paperEvidenceLine({ ...verdict, entries_paused: null }), /paused/);
  const note = "not evidence about the venue live trading will use";
  const research = { ...verdict, venue_profile: "atomic_oco", profile_note: note };
  assert.match(paperEvidenceLine(research), /account legacy under atomic_oco\)/);
  assert.match(paperEvidenceLine(research), /Note: not evidence about the venue live trading will use\.$/);
  assert.doesNotMatch(paperEvidenceLine(verdict), /Note/);
  const version = { account_id: "legacy", accounting_model: "legacy", venue_profile: "basic" };
  assert.equal(
    accountLine({ ...version, entries_paused: paused }),
    `Paper account legacy (legacy accounting, basic venue); ${paused}`,
  );
  assert.doesNotMatch(accountLine({ ...version, entries_paused: null }), /paused/);
});
