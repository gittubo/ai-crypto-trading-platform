import assert from "node:assert/strict";
import { test } from "node:test";

import {
  canRequestExplanation,
  headline,
  isExpired,
  isExplanationActive,
  parseInstrument,
  REASON_LABELS,
  utc,
} from "./decisions.ts";
import {
  type Decision,
  type ExplanationRun,
  type ExplanationStatus,
  NO_TRADE_REASONS,
} from "./types.ts";

const common = {
  contract_version: "1",
  mode: "research",
  decision_key: "a".repeat(64),
  strategy: { strategy_id: 1, version_number: 2, spec_hash: "b".repeat(64) },
  instrument: "BTC-USDT",
  market_type: "spot",
  timeframe: "1h",
  bar_open_time: "2026-12-11T08:00:00Z",
  decided_at: "2026-12-11T09:00:05Z",
} as const;

const noTrade: Decision = {
  ...common,
  kind: "no_trade",
  reason: "insufficient_edge",
  detail: "target 1.2% against 0.8% costs",
  data_as_of: "2026-12-11T09:00:00Z",
  market_snapshot: null,
};

const intent: Decision = {
  ...common,
  kind: "trade_intent",
  action: "open_long",
  side: "buy",
  entry: { order: "market_next_open", reference_price: "100", worst_price: "100.5" },
  exit_policy: null,
  data_as_of: "2026-12-11T09:00:00Z",
  expires_at: "2026-12-11T10:00:00Z",
  market_snapshot: { snapshot_id: 3, content_sha256: "c".repeat(64) },
  thesis: "breakout",
  invalidation_conditions: ["close below 95"],
  evidence_refs: [],
  proposed_risk_budget: null,
  expected_costs: { fee_bps: "10", half_spread_bps: "5", slippage_bps: "5", round_trip_bps: "40" },
  expected_holding_bars: null,
  ai_contribution: null,
};

test("every no-trade reason the contract allows has a label", () => {
  for (const reason of NO_TRADE_REASONS) {
    assert.ok(REASON_LABELS[reason], reason);
  }
  assert.equal(Object.keys(REASON_LABELS).length, NO_TRADE_REASONS.length);
});

test("the headline says what was decided, and why not when nothing was", () => {
  assert.equal(headline(noTrade), `No trade. ${REASON_LABELS.insufficient_edge}`);
  assert.equal(headline(intent), "Trade intent: open long (buy)");
  assert.equal(headline({ ...intent, action: "close_long", side: "sell" }), "Trade intent: close long (sell)");
});

test("a trade intent expires at its expiry; a no-trade never does", () => {
  assert.equal(isExpired(intent, new Date("2026-12-11T09:59:59Z")), false);
  assert.equal(isExpired(intent, new Date("2026-12-11T10:00:00Z")), true);
  assert.equal(isExpired(noTrade, new Date("2100-01-01T00:00:00Z")), false);
});

test("times are shown in UTC to the minute", () => {
  assert.equal(utc("2026-12-11T08:00:00Z"), "2026-12-11 08:00 UTC");
  assert.equal(utc("2026-12-11T09:30:00+01:00"), "2026-12-11 08:30 UTC");
  assert.equal(utc("not a time"), "not a time");
});

test("instruments are trimmed, upper-cased and must match the API's format", () => {
  assert.equal(parseInstrument(" btc-usdt "), "BTC-USDT");
  for (const bad of ["", "BTC/USDT", "BTCUSDT", "B-USDT", "BTC-USDT1", "BTC-USDTUSDT"]) {
    assert.equal(parseInstrument(bad), null, bad);
  }
});

function run(status: ExplanationStatus): ExplanationRun {
  return {
    id: 1,
    decision_id: 1,
    decision_sha256: "d".repeat(64),
    label: "AI explanation",
    status,
    provider: "anthropic",
    requested_model: "m",
    served_model: null,
    prompt_version: "decision-explain-v1",
    effort: "low",
    input_sha256: "e".repeat(64),
    model_calls: 0,
    input_tokens: 0,
    output_tokens: 0,
    explanation: null,
    content_sha256: null,
    outcome_detail: null,
    requested_by: "owner",
    created_at: "2026-12-11T09:01:00Z",
    started_at: null,
    finished_at: null,
  };
}

test("an explanation may be asked for only when none is pending or done", () => {
  assert.equal(canRequestExplanation([]), true);
  assert.equal(canRequestExplanation([run("failed"), run("rejected")]), true);
  for (const s of ["queued", "running", "succeeded"] as const) {
    assert.equal(canRequestExplanation([run("failed"), run(s)]), false, s);
  }
  assert.deepEqual(
    (["queued", "running", "succeeded", "failed", "rejected"] as const).filter(isExplanationActive),
    ["queued", "running"],
  );
});
