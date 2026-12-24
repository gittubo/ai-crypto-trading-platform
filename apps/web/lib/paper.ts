// Display and input helpers for paper execution (ADR 0010 §14), kept out of components so
// they can be unit-tested with node --test. Every figure on the paper page is simulated, and
// the page says so on each section. The API is the authority: these helpers only describe
// what it reports. Nothing here can place, change or cancel an order.

import type { Alert, AlertKind, PaperFill, PaperOrder, Protection } from "./types.ts";

/** Shown on every section of the paper page, and in its title. */
export const SIMULATED = "Simulated (paper)";

/** The basis the API stamps on every execution report. */
export const PAPER_BASIS = "simulated (paper)";

/** Thrown when a report does not say it is paper: its figures are not shown at all. */
export class BasisError extends Error {}

/** Refuse a report whose basis is missing or is not paper, rather than show it unlabelled. */
export function requirePaper<T extends { basis?: unknown }>(report: T): T {
  if (report.basis !== PAPER_BASIS) {
    throw new BasisError(`expected a ${PAPER_BASIS} report, got ${JSON.stringify(report.basis)}`);
  }
  return report;
}

/** A decimal string as reported, or "n/a" where there is no figure (an unmarked lot). */
export function figure(value: string | null | undefined): string {
  return value === null || value === undefined || value === "" ? "n/a" : value;
}

/** What an order was for: the decision's entry or exit, or the entry's protection. */
export function orderRole(o: Pick<PaperOrder, "purpose" | "side">): string {
  if (o.purpose === "stop") return "Stop";
  if (o.purpose === "take_profit") return "Take profit";
  return o.side === "buy" ? "Entry" : "Exit";
}

/** A fill's role, with the label the API gives a buy whose fill was booked after the pause. */
export function fillRole(f: Pick<PaperFill, "purpose" | "side" | "label">): string {
  return f.label ? `${orderRole(f)} (${f.label})` : orderRole(f);
}

/** The account a paper record or result belongs to, and the venue profile it was made under. */
export function recordLabel(r: { account_id: string; venue_profile: string }): string {
  return `${r.account_id} (${r.venue_profile})`;
}

/** What the page says of a position's stops. A legacy position is never called protected or
 *  covered, whatever its stops: protective halt does not manage it (D-A10). */
export function protectionLabel(p: Pick<Protection, "account_id" | "status">): string {
  if (p.account_id === "legacy" || p.status === "legacy_managed") {
    return "Legacy: outside protective halt";
  }
  switch (p.status) {
    case "protected":
      return "Protected by stops the venue has acknowledged";
    case "pending":
      return "Stops sent, not yet acknowledged";
    case "unprotected":
      return "NOT protected";
    default:
      return "Unverified: an open alert casts doubt";
  }
}

/** The price an order was triggered or limited at; a market order's limit is its worst price. */
export function orderPrice(o: Pick<PaperOrder, "order_type" | "limit_price" | "stop_price">): string {
  if (o.stop_price !== null) return `stop ${o.stop_price}`;
  if (o.limit_price !== null) {
    return o.order_type === "market" ? `worst ${o.limit_price}` : `limit ${o.limit_price}`;
  }
  return "market";
}

export const ALERT_KIND_LABELS: Record<AlertKind, string> = {
  order_mismatch: "An order differs from the venue",
  unknown_venue_order: "The venue works an order we never placed",
  holdings_mismatch: "Holdings differ from the venue",
  reconciliation_failed: "A reconciliation pass could not finish",
  unprotected_position: "A position has no working stop",
  strategy_held: "The monitor held a strategy version",
  monitoring_unconfigured: "No monitoring policy is in force",
  stale_valuation: "Open positions have had no current price for too long",
  protection_failed: "A protective stop could not be placed or confirmed active",
  stop_gapped: "A stop filled below its stop price",
  ledger_freeze: "A balance is not explained by the asset ledger",
  ledger_unchecked: "The asset ledger could not be checked against the venue",
  snapshot_inconclusive: "The venue could not be read consistently ten times in a row",
};

/** One line per alert: severity, subject, and how often it has been seen. */
export function alertLine(a: Pick<Alert, "severity" | "subject" | "occurrences">): string {
  const seen = a.occurrences > 1 ? ` (seen ${a.occurrences} times)` : "";
  return `${a.severity.toUpperCase()}: ${a.subject}${seen}`;
}

/** Open alerts first, then newest first. */
export function sortAlerts(alerts: readonly Alert[]): Alert[] {
  return [...alerts].sort((x, y) => {
    const open = Number(x.acknowledged_at !== null) - Number(y.acknowledged_at !== null);
    return open !== 0 ? open : y.id - x.id;
  });
}

const MAX_NOTE = 2000; // services/api/app/risk/alerts.py

/** An acknowledgement note: what the owner looked at and decided. Required, trimmed. */
export function parseNote(text: string): string | null {
  const note = text.trim();
  return note.length >= 1 && note.length <= MAX_NOTE ? note : null;
}
