import assert from "node:assert/strict";
import { test } from "node:test";

import {
  DEFAULT_COSTS,
  describeConfiguration,
  gridSize,
  isActive,
  magnitude,
  num,
  parseCosts,
  parseSearchSpace,
  pct,
  requirementLabel,
  trialsPerBacktest,
  uniqueCaveats,
} from "./backtests.ts";

const blank = { fee_bps: "", half_spread_bps: "", slippage_bps: "" };

test("blank costs mean the defaults; given costs need all three", () => {
  assert.deepEqual(parseCosts(blank), { ok: true, value: null });
  assert.deepEqual(parseCosts({ fee_bps: " 12 ", half_spread_bps: "5", slippage_bps: "7.5" }), {
    ok: true,
    value: { fee_bps: 12, half_spread_bps: 5, slippage_bps: 7.5 },
  });
  const partial = parseCosts({ ...blank, fee_bps: "12" });
  assert.equal(partial.ok, false);
});

test("costs may never be cheaper than the defaults, nor absurd", () => {
  const atDefault = {
    fee_bps: String(DEFAULT_COSTS.fee_bps),
    half_spread_bps: String(DEFAULT_COSTS.half_spread_bps),
    slippage_bps: String(DEFAULT_COSTS.slippage_bps),
  };
  assert.equal(parseCosts(atDefault).ok, true);
  for (const bad of ["9.99", "0", "-10", "501", "1e2", "ten", "NaN", "Infinity"]) {
    const r = parseCosts({ ...atDefault, fee_bps: bad });
    assert.equal(r.ok, false, bad);
  }
  const cheaper = parseCosts({ ...atDefault, slippage_bps: "4" });
  assert.ok(!cheaper.ok && /below the default of 5/.test(cheaper.error));
});

test("a search space is an object of entry/exit paths to distinct numbers", () => {
  assert.deepEqual(parseSearchSpace(""), { ok: true, value: {} });
  assert.deepEqual(parseSearchSpace('{"exit.max_holding_bars": [3, 4]}'), {
    ok: true,
    value: { "exit.max_holding_bars": [3, 4] },
  });
  for (const bad of [
    "not json",
    "[1, 2]",
    "null",
    '{"sizing.fraction": [0.1]}',
    '{"market.timeframe": [1]}',
    '{"exit": [1]}',
    '{"exit.stop": []}',
    '{"exit.stop": [1, "2"]}',
    '{"exit.stop": [1, 1]}',
    '{"exit.stop": 3}',
  ]) {
    assert.equal(parseSearchSpace(bad).ok, false, bad);
  }
});

test("the trial count matches the API's plan: (grid + 1) per window, five windows", () => {
  assert.equal(gridSize({}), 1);
  assert.equal(gridSize({ "a.b": [1, 2], "c.d": [1, 2, 3] }), 6);
  // The API test charges 15 trials for a grid of 2 (tests/research/test_backtests.py).
  assert.equal(trialsPerBacktest({ "exit.max_holding_bars": [3, 4] }), 15);
  assert.equal(trialsPerBacktest({}), 10);
});

test("numbers read plainly, and missing ones say so", () => {
  assert.equal(pct(1.234), "+1.23%");
  assert.equal(pct(-0.5), "-0.50%");
  assert.equal(pct(0), "0.00%");
  assert.equal(pct(null), "n/a");
  assert.equal(num(1.5), "1.50");
  assert.equal(num(undefined), "n/a");
  assert.equal(num(Number.POSITIVE_INFINITY), "n/a");
});

test("runs, configurations and requirements are described", () => {
  assert.ok(isActive("queued") && isActive("running"));
  assert.ok(!isActive("succeeded") && !isActive("failed"));
  assert.equal(describeConfiguration({}), "as written");
  assert.equal(describeConfiguration(null), "as written");
  assert.equal(
    describeConfiguration({ "exit.max_holding_bars": 3, "entry.left.period": 5 }),
    "exit.max_holding_bars = 3, entry.left.period = 5",
  );
  assert.equal(requirementLabel("walk_forward_evidence"), "Walk-forward evidence");
  assert.equal(requirementLabel("paper_evidence"), "paper evidence");
});

test("a drawdown reads as a size, and caveats appear once", () => {
  assert.equal(magnitude(0.1), "0.10%");
  assert.equal(magnitude(-12.5), "12.50%");
  assert.equal(magnitude(null), "n/a");
  assert.deepEqual(uniqueCaveats(["a", "b"], undefined, ["b", "c", "a"]), ["a", "b", "c"]);
});
