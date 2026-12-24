import assert from "node:assert/strict";
import { test } from "node:test";

import {
  ALERT_KIND_LABELS,
  alertLine,
  BasisError,
  figure,
  fillRole,
  orderPrice,
  orderRole,
  PAPER_BASIS,
  parseNote,
  protectionLabel,
  recordLabel,
  requirePaper,
  SIMULATED,
  sortAlerts,
} from "./paper.ts";
import type { Alert, ProtectionStatus } from "./types.ts";

test("only a report that says it is paper is shown", () => {
  const ok = { basis: "simulated (paper)", rows: [] };
  assert.equal(requirePaper(ok), ok);
  for (const basis of [undefined, null, "", "live", "backtest", "Simulated (Paper) "]) {
    assert.throws(() => requirePaper({ basis, rows: [] }), BasisError, String(basis));
  }
  assert.equal(PAPER_BASIS, "simulated (paper)");
  assert.equal(SIMULATED, "Simulated (paper)");
});

test("a missing figure is shown as n/a, never as zero", () => {
  assert.equal(figure(null), "n/a");
  assert.equal(figure(undefined), "n/a");
  assert.equal(figure(""), "n/a");
  assert.equal(figure("0"), "0");
  assert.equal(figure("-12.5"), "-12.5");
});

test("orders say what they were for and at what price", () => {
  assert.equal(orderRole({ purpose: "decision", side: "buy" }), "Entry");
  assert.equal(orderRole({ purpose: "decision", side: "sell" }), "Exit");
  assert.equal(orderRole({ purpose: "stop", side: "sell" }), "Stop");
  assert.equal(orderRole({ purpose: "take_profit", side: "sell" }), "Take profit");
  assert.equal(orderPrice({ order_type: "market", limit_price: "101.2", stop_price: null }), "worst 101.2");
  assert.equal(orderPrice({ order_type: "limit", limit_price: "105", stop_price: null }), "limit 105");
  assert.equal(orderPrice({ order_type: "stop", limit_price: null, stop_price: "99.13" }), "stop 99.13");
  assert.equal(orderPrice({ order_type: "market", limit_price: null, stop_price: null }), "market");
});

function alert(id: number, acknowledged: boolean, over: Partial<Alert> = {}): Alert {
  return {
    id,
    kind: "order_mismatch",
    severity: "critical",
    halts: true,
    subject: `order ${id} differs`,
    detail: "d",
    raised_by: "paper-execution",
    raised_at: "2026-12-11T10:00:00Z",
    last_seen_at: "2026-12-11T10:00:00Z",
    occurrences: 1,
    acknowledged_at: acknowledged ? "2026-12-11T11:00:00Z" : null,
    acknowledged_by: acknowledged ? "owner" : null,
    ack_note: acknowledged ? "looked" : null,
    ...over,
  };
}

test("open alerts come first, newest first", () => {
  const sorted = sortAlerts([alert(1, false), alert(2, true), alert(3, false), alert(4, true)]);
  assert.deepEqual(sorted.map((a) => a.id), [3, 1, 4, 2]);
});

test("an alert line names its severity and repeats", () => {
  assert.equal(alertLine(alert(1, false)), "CRITICAL: order 1 differs");
  assert.equal(
    alertLine(alert(1, false, { severity: "warning", occurrences: 4 })),
    "WARNING: order 1 differs (seen 4 times)",
  );
  assert.equal(Object.keys(ALERT_KIND_LABELS).length, 13); // services/api/app/risk/alerts.py KINDS
});

test("an acknowledgement needs a note", () => {
  assert.equal(parseNote("  checked the venue  "), "checked the venue");
  assert.equal(parseNote("   "), null);
  assert.equal(parseNote("x".repeat(2001)), null);
  assert.equal(parseNote("x".repeat(2000))?.length, 2000);
});

const STATUSES: ProtectionStatus[] = [
  "protected",
  "pending",
  "unprotected",
  "unverified",
  "legacy_managed",
];

test("a legacy position is never called protected or covered", () => {
  for (const status of STATUSES) {
    const label = protectionLabel({ account_id: "legacy", status });
    assert.equal(label, "Legacy: outside protective halt", status);
    assert.doesNotMatch(label, /protected|covered/i);
  }
  assert.doesNotMatch(protectionLabel({ account_id: "x", status: "legacy_managed" }), /protected|covered/i);
});

test("only an acknowledged status reads as protected", () => {
  const label = (status: ProtectionStatus) => protectionLabel({ account_id: "protective_halt", status });
  assert.match(label("protected"), /^Protected/);
  for (const status of STATUSES.filter((s) => s !== "protected")) {
    assert.doesNotMatch(label(status), /^Protected/, status);
  }
});

test("a buy that filled after the pause carries its label", () => {
  const fill = { purpose: "decision", side: "buy" } as const;
  assert.equal(fillRole({ ...fill, label: "pre-pause commitment" }), "Entry (pre-pause commitment)");
  assert.equal(fillRole({ ...fill, label: null }), "Entry");
});

test("a record names its account and the venue profile it was made under", () => {
  assert.equal(recordLabel({ account_id: "legacy", venue_profile: "legacy_paper" }), "legacy (legacy_paper)");
});
