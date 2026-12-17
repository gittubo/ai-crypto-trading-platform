import assert from "node:assert/strict";
import { test } from "node:test";

import {
  ACTION_LABELS,
  breachText,
  closeRequest,
  buildMonitoringPolicy,
  DRIFT_FIELDS,
  driftText,
  conditionLabel,
  holdLine,
  type MonitoringForm,
  monitoringForm,
  monitoringUnavailable,
  netCell,
  valuationCell,
  parseVersionId,
  taskLine,
  THRESHOLD_FIELDS,
} from "./monitoring.ts";
import type { HoldEvent, MonitoringPolicy, ResearchTask } from "./types.ts";

// Test values only. They are not recommended thresholds: those are the owner's to set.
const FORM: MonitoringForm = {
  quote_currency: "usd",
  hold_at_version_drawdown: "250.5",
  hold_at_consecutive_losses: "4",
  hold_at_consecutive_data_no_trades: "12",
  hold_at_decision_gap_bars: "6",
  min_trades: "20",
  hold_at_expectancy_shortfall_pct: "0.5",
  hold_at_frequency_ratio: "",
  hold_at_cost_excess_bps: "",
  max_strategy_drawdown_pct: "30",
};

test("a complete form builds a paper policy", () => {
  const built = buildMonitoringPolicy(FORM);
  assert.ok("policy" in built);
  assert.deepEqual(built.policy, {
    contract_version: "3",
    environment: "paper",
    quote_currency: "USD",
    hold_at_version_drawdown: "250.5",
    hold_at_consecutive_losses: 4,
    hold_at_consecutive_data_no_trades: 12,
    hold_at_decision_gap_bars: 6,
    // An empty drift threshold is left out: measured, never holding.
    drift: { min_trades: 20, hold_at_expectancy_shortfall_pct: "0.5" },
    max_strategy_drawdown_pct: "30",
  });
});

test("contract 3 requires the drawdown ceiling, bounded, with no default", () => {
  const missing = buildMonitoringPolicy({ ...FORM, max_strategy_drawdown_pct: " " });
  assert.ok("error" in missing && missing.error.includes("no default"));
  for (const value of ["0", "-1", "100.01", "12.34567", "x"]) {
    const built = buildMonitoringPolicy({ ...FORM, max_strategy_drawdown_pct: value });
    assert.ok("error" in built, value);
  }
  const top = buildMonitoringPolicy({ ...FORM, max_strategy_drawdown_pct: "100" });
  assert.ok("policy" in top && top.policy.max_strategy_drawdown_pct === "100");
});

test("every threshold is required and there is no default", () => {
  for (const field of THRESHOLD_FIELDS) {
    const built = buildMonitoringPolicy({ ...FORM, [field.key]: " " });
    assert.ok("error" in built && built.error.includes("no default"), field.key);
  }
  assert.ok("error" in buildMonitoringPolicy({ ...FORM, quote_currency: "" }));
});

test("out-of-bounds thresholds are refused", () => {
  for (const [key, value] of [
    ["hold_at_version_drawdown", "0"],
    ["hold_at_version_drawdown", "-5"],
    ["hold_at_version_drawdown", "1.123456789"],
    ["hold_at_consecutive_losses", "0"],
    ["hold_at_consecutive_losses", "101"],
    ["hold_at_consecutive_losses", "2.5"],
    ["hold_at_consecutive_data_no_trades", "1001"],
    ["hold_at_decision_gap_bars", "0"],
  ] as const) {
    assert.ok("error" in buildMonitoringPolicy({ ...FORM, [key]: value }), `${key}=${value}`);
  }
});

test("the form starts blank, or from the active policy", () => {
  const blank = monitoringForm(null);
  assert.ok(Object.values(blank).every((v) => v === ""));
  const built = buildMonitoringPolicy(FORM);
  assert.ok("policy" in built);
  const policy: MonitoringPolicy = built.policy;
  assert.deepEqual(buildMonitoringPolicy(monitoringForm(policy)), { policy });
});

test("holds say who and why", () => {
  const e: HoldEvent = {
    id: 1,
    version_id: 9,
    strategy_id: 3,
    version_number: 2,
    action: "hold",
    source: "monitor",
    condition: "consecutive_losses",
    reason: "four losses",
    by: "execution-service",
    created_at: "2026-12-12T00:00:00Z",
  };
  assert.equal(holdLine(e), "Held strategy 3 v2 by the monitor (Losing streak): four losses");
  assert.equal(
    holdLine({ ...e, action: "release", source: "owner", condition: null, by: "owner" }),
    "Released strategy 3 v2 by owner: four losses",
  );
  assert.equal(conditionLabel("something_new"), "something_new");
});

test("breaches distinguish none from not evaluated", () => {
  assert.equal(breachText({ breaches: null }), "not evaluated");
  assert.equal(breachText({ breaches: [] }), "none");
  assert.equal(
    breachText({
      breaches: [{ condition: "decision_gap", measured: "7", threshold: "6", detail: "x" }],
    }),
    "No decisions 7 ≥ 6",
  );
  assert.equal(
    breachText({ breaches: [], unmeasured: ["version_drawdown"] }),
    "unmeasured (no current price): Drawdown",
  );
  assert.equal(
    breachText({
      breaches: [{ condition: "stale_valuation", measured: "3700s", threshold: "3600s", detail: "x" }],
      unmeasured: ["version_drawdown"],
    }),
    "Stale prices 3700s ≥ 3600s; unmeasured (no current price): Drawdown",
  );
  assert.match(monitoringUnavailable("no_policy"), /holds only on stale prices/);
  assert.equal(monitoringUnavailable("odd"), "Unavailable: odd.");
});

test("a version id is a positive whole number", () => {
  assert.equal(parseVersionId(" 12 "), 12);
  for (const bad of ["", "0", "-1", "1.5", "x"]) assert.equal(parseVersionId(bad), null, bad);
});

const EMPTY_DRIFT = {
  basis: "simulated (paper) against backtest (walk-forward test windows)",
  baseline: null,
  no_baseline: null,
  since: null,
  paper_bars: 0,
  paper_trades: 0,
  expected_trades: null,
  trades_per_100_bars: "0",
  expected_per_100_bars: null,
  expectancy_pct: null,
  expected_expectancy_pct: null,
  cost_bps: null,
  modelled_cost_bps: null,
};

test("the drift sample is required and its thresholds are bounded", () => {
  const missing = buildMonitoringPolicy({ ...FORM, min_trades: "" });
  assert.ok("error" in missing && missing.error.includes("no default"));
  for (const value of ["0", "1001", "2.5"]) {
    assert.ok("error" in buildMonitoringPolicy({ ...FORM, min_trades: value }), value);
  }
  for (const [key, value] of [
    ["hold_at_frequency_ratio", "1"],
    ["hold_at_frequency_ratio", "100.01"],
    ["hold_at_expectancy_shortfall_pct", "0"],
    ["hold_at_cost_excess_bps", "1000.5"],
  ] as const) {
    assert.ok("error" in buildMonitoringPolicy({ ...FORM, [key]: value }), `${key}=${value}`);
  }
  assert.equal(DRIFT_FIELDS.length, 3);
});

test("a contract 1 policy fills the form with an empty drift section", () => {
  const form = monitoringForm({
    contract_version: "1",
    environment: "paper",
    quote_currency: "USD",
    hold_at_version_drawdown: "1",
    hold_at_consecutive_losses: 1,
    hold_at_consecutive_data_no_trades: 1,
    hold_at_decision_gap_bars: 1,
  });
  assert.equal(form.min_trades, "");
  assert.equal(form.hold_at_frequency_ratio, "");
  // Saving it again publishes contract 3, so the ceiling must be chosen: never carried in.
  assert.equal(form.max_strategy_drawdown_pct, "");
  assert.ok("error" in buildMonitoringPolicy({ ...form, quote_currency: "USD" }));
});

test("drift reads sample first, or says why there is no baseline", () => {
  assert.equal(driftText({ drift: null }), "not measured");
  assert.equal(
    driftText({ drift: { ...EMPTY_DRIFT, no_baseline: "it never entered paper trading" } }),
    "no baseline: it never entered paper trading",
  );
  const text = driftText({
    drift: {
      ...EMPTY_DRIFT,
      baseline: {
        run_id: 7,
        finished_at: "2024-01-01T00:00:00Z",
        test_bars: 100,
        test_trades: 50,
        expectancy_pct: "0.5",
        round_trip_cost_bps: "40",
      },
      paper_trades: 2,
      paper_bars: 10,
      expected_trades: "5",
      expectancy_pct: "-0.1",
      expected_expectancy_pct: "0.5",
      cost_bps: "42",
      modelled_cost_bps: "40",
    },
  });
  assert.equal(
    text,
    "2 trades in 10 bars (expected 5); expectancy -0.1% vs 0.5%; " +
      "cost 42 vs 40 bps; baseline: backtest run 7",
  );
});

const TASK = {
  id: 4,
  strategy_id: 1,
  version_number: 2,
  condition: "drift_cost",
  status: "open",
  outcome: null,
  hypothesis_id: 9,
} as unknown as ResearchTask;

test("a task line names the version, the condition and the state", () => {
  assert.match(taskLine(TASK), /^Task 4: strategy 1 v2, .+ \(open; hypothesis 9\)$/);
  const closed = { ...TASK, status: "closed", outcome: "refuted" } as ResearchTask;
  assert.match(taskLine(closed), /closed, refuted/);
});

test("a close request needs an open task, an outcome and a reason", () => {
  const open = [TASK];
  assert.equal(closeRequest(open, "5", "refuted", "x"), "Choose an open task.");
  assert.equal(closeRequest([{ id: 4, status: "closed" }], "4", "refuted", "x"), "Choose an open task.");
  assert.equal(closeRequest(open, "4", "maybe", "x"), "Choose an outcome.");
  assert.equal(closeRequest(open, "4", "refuted", "  "), "Give a reason.");
  assert.equal(closeRequest(open, "4", "refuted", "x".repeat(2001)), "The reason is limited to 2000 characters.");
  assert.deepEqual(closeRequest(open, "4", "confirmed", " seen "), {
    path: "/research/tasks/4/close",
    body: { outcome: "confirmed", reason: "seen" },
  });
});

test("every recommended action has a label", () => {
  for (const action of ["pause", "keep_held", "release", "retire", "decide"] as const) {
    assert.ok(ACTION_LABELS[action].length > 0);
  }
});

test("a valuation cell says current only for fresh marks", () => {
  assert.equal(valuationCell("fresh", "t"), "current");
  assert.equal(valuationCell("stale", "t"), "STALE (marks of t)");
  assert.equal(valuationCell("unavailable", null), "UNAVAILABLE (no mark)");
  assert.equal(valuationCell("not_needed", null), "no open positions");
  assert.equal(valuationCell(undefined, null), "not reported");
});

test("a net figure from stale marks is never shown as current", () => {
  assert.equal(netCell("12.5", "fresh"), "12.5");
  assert.equal(netCell("12.5", "not_needed"), "12.5");
  assert.equal(netCell("12.5", "stale"), "12.5 (stale marks, not current)");
  assert.equal(netCell("12.5", "unavailable"), "n/a");
  assert.equal(netCell(null, "fresh"), "n/a");
});
