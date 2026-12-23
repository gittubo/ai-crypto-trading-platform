import assert from "node:assert/strict";
import { test } from "node:test";

import {
  buildPolicy,
  canDeclare,
  CHECK_LABELS,
  compareDecimal,
  isActionable,
  parseDecimal,
  parseDecisionId,
  parseInstruments,
  parseTotp,
  pauseLine,
  POLICY_FIELDS,
  type PolicyForm,
  policyForm,
  unavailableLabel,
  verdictLine,
} from "./risk.ts";
import type { EntryPause, RiskCheck } from "./types.ts";

// Test values only: they are not recommended limits.
const filled: PolicyForm = {
  quote_currency: "usd",
  allowed_instruments: "btc-usd, ETH-USD",
  max_risk_per_trade_pct: "0.5",
  max_open_risk_pct: "2",
  max_position_notional_pct: "25",
  max_position_notional: "5000",
  max_asset_exposure_pct: "30",
  max_concurrent_positions: "3",
  max_daily_loss_pct: "2",
  max_drawdown_pct: "10",
  max_state_age_seconds: "120",
};

test("decimals compare exactly, without floating point", () => {
  assert.equal(compareDecimal("0.1", "0.10"), 0);
  assert.equal(compareDecimal("10", "9.9999"), 1);
  assert.equal(compareDecimal("0.30000000000000004", "0.3"), 1);
  assert.equal(compareDecimal("007", "7"), 0);
  assert.equal(compareDecimal("1000000000000", "999999999999.99999999"), 1);
});

test("a decimal must be positive, within its bound and its places", () => {
  assert.equal(parseDecimal(" 5 ", "5", 4), "5");
  assert.equal(parseDecimal("0.0001", "5", 4), "0.0001");
  for (const bad of ["0", "0.0000", "5.0001", "0.00001", "-1", "1e2", "", "1.", ".5", "abc"]) {
    assert.equal(parseDecimal(bad, "5", 4), null, bad);
  }
});

test("instruments are upper-cased and must be distinct and well formed", () => {
  assert.deepEqual(parseInstruments("btc-usd,  eth-usd"), ["BTC-USD", "ETH-USD"]);
  for (const bad of ["", "BTC", "BTC-USD BTC-USD", "BTC/USD", "B-USD"]) {
    assert.equal(parseInstruments(bad), null, bad);
  }
});

test("a filled form becomes the policy the API expects", () => {
  const result = buildPolicy(filled);
  assert.ok("policy" in result, JSON.stringify(result));
  assert.deepEqual(result.policy, {
    contract_version: "1",
    environment: "paper",
    quote_currency: "USD",
    allowed_instruments: ["BTC-USD", "ETH-USD"],
    max_leverage: 1,
    max_risk_per_trade_pct: "0.5",
    max_open_risk_pct: "2",
    max_position_notional_pct: "25",
    max_position_notional: "5000",
    max_asset_exposure_pct: "30",
    max_concurrent_positions: 3,
    max_daily_loss_pct: "2",
    max_drawdown_pct: "10",
    max_state_age_seconds: 120,
  });
});

test("no limit has a default: every blank field is refused", () => {
  for (const field of POLICY_FIELDS) {
    const result = buildPolicy({ ...filled, [field.key]: " " });
    assert.ok("error" in result && result.error.includes("no default"), field.key);
  }
  const blank = policyForm(null);
  assert.ok(Object.values(blank).every((v) => v === ""));
  assert.ok("error" in buildPolicy(blank));
});

test("bounds and cross-field rules match the API's", () => {
  const cases: [Partial<PolicyForm>, string][] = [
    [{ max_risk_per_trade_pct: "5.0001" }, "Risk per trade"],
    [{ max_concurrent_positions: "0" }, "Open positions"],
    [{ max_concurrent_positions: "51" }, "Open positions"],
    [{ max_concurrent_positions: "2.5" }, "Open positions"],
    [{ max_state_age_seconds: "3601" }, "Oldest usable"],
    [{ max_drawdown_pct: "50.5" }, "Drawdown"],
    [{ max_risk_per_trade_pct: "3", max_open_risk_pct: "2" }, "may not exceed open risk"],
    [{ max_daily_loss_pct: "12", max_drawdown_pct: "10" }, "may not exceed drawdown"],
    [{ allowed_instruments: "BTC-USDT" }, "Not quoted in USD"],
    [{ quote_currency: "US1" }, "Quote currency"],
  ];
  for (const [over, message] of cases) {
    const result = buildPolicy({ ...filled, ...over });
    assert.ok(
      "error" in result && result.error.includes(message),
      `${JSON.stringify(over)}: ${JSON.stringify(result)}`,
    );
  }
});

test("an active policy fills the form, and round-trips", () => {
  const built = buildPolicy(filled);
  assert.ok("policy" in built);
  assert.deepEqual(buildPolicy(policyForm(built.policy)), built);
});

test("TOTP codes and decision numbers", () => {
  assert.equal(parseTotp("123 456"), "123456");
  assert.equal(parseTotp("12345"), null);
  assert.equal(parseTotp("12345a"), null);
  assert.equal(parseDecisionId(" #42 "), 42);
  for (const bad of ["0", "-1", "1.5", "", "x"]) assert.equal(parseDecisionId(bad), null, bad);
});

const base: RiskCheck = {
  id: 1,
  decision_id: 7,
  instrument: "BTC-USD",
  action: "open_long",
  outcome: "approved",
  quantity: "0.0123",
  notional: "1234.56",
  risk_amount: "49.9",
  cash_required: "1235.1",
  binding_limit: "risk_per_trade",
  failures: [],
  inputs: {},
  expires_at: "2026-12-11T11:00:00Z",
  evaluated_at: "2026-12-11T10:07:00Z",
  by: "owner",
  created: true,
};

test("verdicts read plainly and show the API's numbers as sent", () => {
  assert.equal(
    verdictLine(base),
    "Approved: buy 0.0123 BTC-USD (notional 1234.56, risk 49.9, limited by risk per trade)",
  );
  const rejected: RiskCheck = {
    ...base,
    outcome: "rejected",
    quantity: null,
    failures: [
      { check: "duplicate", detail: "a" },
      { check: "duplicate", detail: "b" },
      { check: "daily_loss", detail: "c" },
      { check: "something_new", detail: "d" },
    ],
  };
  assert.equal(
    verdictLine(rejected),
    "Rejected: buy BTC-USD. Duplicate of an open position or a pending approval; " +
      "Daily-loss breaker tripped; something_new",
  );
});

test("every check the API can fail has a label", () => {
  const names = ["kill_switch", "policy", "account", "decision_integrity", "mode", "timing",
    "strategy_state", "strategy_hold", "instrument_allowed", "instrument_rules", "duplicate", "conflict",
    "concurrent_positions", "daily_loss", "drawdown", "no_position", "sizing"];
  for (const name of names) assert.ok(CHECK_LABELS[name], name);
});

test("only an unexpired approval is actionable", () => {
  const before = new Date("2026-12-11T10:59:59Z");
  const at = new Date("2026-12-11T11:00:00Z");
  assert.ok(isActionable(base, before));
  assert.ok(!isActionable(base, at));
  assert.ok(!isActionable({ ...base, outcome: "rejected" }, before));
});

test("outage reasons have plain explanations", () => {
  assert.match(unavailableLabel("no_policy"), /publish/);
  assert.match(unavailableLabel("stale_account"), /old prices/);
  assert.equal(unavailableLabel("new_reason"), "Unavailable: new_reason.");
});

test("the pause line says since when, and what is left before it is in force", () => {
  const open: EntryPause = {
    changed: null,
    account_id: "legacy",
    entries_state: "open",
    label: null,
    since: null,
    in_force_since: null,
    buys_working: 0,
    fills_unbooked: 0,
  };
  const label = "entries paused (A17) since 2026-12-23";
  const draining: EntryPause = { ...open, entries_state: "draining", label, buys_working: 1 };
  assert.equal(pauseLine(open), "Account legacy: entries open.");
  assert.match(pauseLine(draining), /since 2026-12-23; not yet in force \(1 buys open/);
  assert.match(pauseLine({ ...draining, entries_state: "in_force", buys_working: 0 }), /; in force\.$/);

  assert.equal(canDeclare(open), false);
  assert.equal(canDeclare(draining), false);
  assert.equal(canDeclare({ ...draining, buys_working: 0, fills_unbooked: 1 }), false);
  assert.equal(canDeclare({ ...draining, buys_working: 0 }), true);
  assert.equal(canDeclare({ ...draining, buys_working: 0, entries_state: "in_force" }), false);
});
