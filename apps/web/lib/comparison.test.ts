import assert from "node:assert/strict";
import { test } from "node:test";

import {
  type BacktestBlock,
  changeLine,
  type Headline,
  type PaperBlock,
  paperRows,
  parsePair,
  segmentRows,
  walkForwardRows,
} from "./comparison.ts";

const HEADLINE: Headline = {
  from: null,
  to: null,
  net_return_pct: 1.5,
  max_drawdown_pct: -4,
  trade_count: 7,
  expectancy_pct: 0.2,
  profit_factor: 1.3,
  sharpe: null,
  exposure_pct: 40,
  buy_and_hold_net_return_pct: 2,
};

test("a pair needs two different versions", () => {
  assert.equal(parsePair("", "2"), "Choose two versions.");
  assert.equal(parsePair("2", "2"), "Choose two different versions.");
  assert.deepEqual(parsePair("1", "3"), [1, 3]);
});

test("spec changes read as old to new", () => {
  assert.equal(changeLine({ path: "name", op: "changed", old: "a", new: "b" }), 'name: "a" → "b"');
  assert.equal(changeLine({ path: "x", op: "added", new: 1 }), "x: added 1");
  assert.equal(changeLine({ path: "y", op: "removed", old: [1] }), "y: removed (was [1])");
  assert.ok(changeLine({ path: "z", op: "added", new: "q".repeat(200) }).endsWith("..."));
});

test("a missing segment or figure reads n/a", () => {
  const rows = segmentRows(HEADLINE, null);
  assert.deepEqual(rows[0], { label: "Net return", a: "+1.50%", b: "n/a" });
  assert.deepEqual(rows[1], { label: "Max drawdown", a: "4.00%", b: "n/a" });
  assert.equal(rows.find((r) => r.label.startsWith("Sharpe"))?.a, "n/a");
});

test("walk-forward and paper rows stay in their own tables", () => {
  const ran: BacktestBlock = {
    basis: "backtest",
    run_id: 1,
    missing: null,
    walk_forward: {
      folds: 3,
      stitched_return_pct: -1,
      test_trades: 9,
      profitable_fold_fraction: 0.3,
    },
  };
  const none: BacktestBlock = { basis: "backtest", run_id: null, missing: "no successful backtest" };
  assert.deepEqual(walkForwardRows(ran, none)[1], {
    label: "Stitched test return",
    a: "-1.00%",
    b: "n/a",
  });
  const paper: PaperBlock = {
    basis: "simulated (paper)",
    missing: null,
    closed_trades: 4,
    wins: 3,
    losses: 1,
    net: "12.5",
    fees: "1",
    drawdown: null,
    held: true,
    valuation: "stale",
    valued_at: "t",
  };
  const absent: PaperBlock = { basis: "simulated (paper)", missing: "not monitored" };
  const rows = paperRows(paper, absent);
  assert.deepEqual(rows[0], { label: "Closed trades (W/L)", a: "4 (3/1)", b: "n/a" });
  assert.deepEqual(rows[1], {
    label: "Net (quote currency)",
    a: "12.5 (stale marks, not current)",
    b: "n/a",
  });
  assert.deepEqual(rows[2], { label: "Valuation", a: "STALE (marks of t)", b: "n/a" });
  assert.deepEqual(rows[4], { label: "P&L drawdown (quote currency)", a: "n/a", b: "n/a" });
  assert.deepEqual(rows[5], { label: "Held", a: "yes", b: "n/a" });
});
