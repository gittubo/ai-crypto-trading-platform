import assert from "node:assert/strict";
import { test } from "node:test";

import {
  breachText,
  buildMonitoringPolicy,
  conditionLabel,
  holdLine,
  type MonitoringForm,
  monitoringForm,
  monitoringUnavailable,
  parseVersionId,
  THRESHOLD_FIELDS,
} from "./monitoring.ts";
import type { HoldEvent, MonitoringPolicy } from "./types.ts";

// Test values only. They are not recommended thresholds: those are the owner's to set.
const FORM: MonitoringForm = {
  quote_currency: "usd",
  hold_at_version_drawdown: "250.5",
  hold_at_consecutive_losses: "4",
  hold_at_consecutive_data_no_trades: "12",
  hold_at_decision_gap_bars: "6",
};

test("a complete form builds a paper policy", () => {
  const built = buildMonitoringPolicy(FORM);
  assert.ok("policy" in built);
  assert.deepEqual(built.policy, {
    contract_version: "1",
    environment: "paper",
    quote_currency: "USD",
    hold_at_version_drawdown: "250.5",
    hold_at_consecutive_losses: 4,
    hold_at_consecutive_data_no_trades: 12,
    hold_at_decision_gap_bars: 6,
  });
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
  assert.match(monitoringUnavailable("no_policy"), /holds nothing/);
  assert.equal(monitoringUnavailable("odd"), "Unavailable: odd.");
});

test("a version id is a positive whole number", () => {
  assert.equal(parseVersionId(" 12 "), 12);
  for (const bad of ["", "0", "-1", "1.5", "x"]) assert.equal(parseVersionId(bad), null, bad);
});
