import assert from "node:assert/strict";
import { test } from "node:test";

import {
  allocationLine,
  describeStep,
  MAX_DRAFT_CLAIMS,
  paperEvidenceLine,
  paperMeasureLines,
  parseAllocation,
  parseClaimIds,
  stateLabel,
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

test("a policy v2 verdict shows its limits, drawdown, shortfall and promotion run", () => {
  assert.deepEqual(paperMeasureLines(V2), [
    "Declared maximum drawdown: 20%; platform ceiling: 30%.",
    "Paper drawdown: 12.5% of NAV, marked to completed 5m lows (4000 candles).",
    "Execution shortfall: 9 bps weighted over 70 fills (limit 15.0 bps; worst 40 bps; " +
      "10% of fills above the modelled cost). Stop gaps: 2 fills, 30 bps, loss 12.5.",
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
  assert.equal(lines[1], "Paper drawdown: not measurable (no 5m candle).");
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
