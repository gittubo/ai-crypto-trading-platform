// Display and input helpers for stored trade decisions and their AI explanations, kept out of
// components so they can be unit-tested with node --test. The decisions are made by the API's
// deterministic engine; these only describe what it stored. Nothing here can place an order.

import type {
  Decision,
  DecisionMode,
  ExplanationRun,
  ExplanationStatus,
  NoTradeReason,
} from "./types.ts";

export const MODE_LABELS: Record<DecisionMode, string> = {
  research: "Research decision: made on request, not a paper-trading record",
  paper: "Paper decision: made on schedule and recorded; nothing is filled yet",
};

export const REASON_LABELS: Record<NoTradeReason, string> = {
  no_signal: "No signal: the entry rule did not fire on this bar",
  stale_data: "Stale data: the newest candle was too old to act on",
  invalid_data: "Invalid data: the candles failed validation",
  insufficient_history: "Not enough history for the strategy's indicators",
  strategy_not_eligible: "The strategy version may not make decisions in this mode",
  outside_strategy_scope: "The instrument or timeframe is outside the strategy",
  conflicting_signals: "Entry and exit rules fired together",
  excessive_costs: "Expected costs were too high",
  insufficient_edge: "The target did not cover the costs by enough",
  risk_budget_exhausted: "No risk budget was left",
};

/** One line saying what the engine decided. */
export function headline(d: Decision): string {
  if (d.kind === "no_trade") return `No trade. ${REASON_LABELS[d.reason] ?? d.reason}`;
  return d.action === "open_long" ? "Trade intent: open long (buy)" : "Trade intent: close long (sell)";
}

/** A trade intent may not be acted on after its expiry; a no-trade never expires. */
export function isExpired(d: Decision, now: Date): boolean {
  return d.kind === "trade_intent" && Date.parse(d.expires_at) <= now.getTime();
}

/** "2026-12-11T09:00:00Z" → "2026-12-11 09:00 UTC". Unparseable input is shown as given. */
export function utc(iso: string): string {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return iso;
  return `${new Date(t).toISOString().slice(0, 16).replace("T", " ")} UTC`;
}

/** The API's instrument format, e.g. "BTC-USDT". Input is trimmed and upper-cased. */
export function parseInstrument(text: string): string | null {
  const value = text.trim().toUpperCase();
  return /^[A-Z0-9]{2,10}-[A-Z]{2,6}$/.test(value) ? value : null;
}

export const EXPLANATION_STATUS_LABELS: Record<ExplanationStatus, string> = {
  queued: "Queued",
  running: "Running",
  succeeded: "Done",
  rejected: "Rejected: the model's answer failed the checks and was not kept",
  failed: "Failed",
};

/** Whether an explanation run is still to finish, so its list is worth reloading. */
export function isExplanationActive(status: ExplanationStatus): boolean {
  return status === "queued" || status === "running";
}

/** A new explanation is worth asking for only when no run is pending or has succeeded. The
 *  API enforces this per model and prompt version, returning the existing run instead. */
export function canRequestExplanation(runs: readonly ExplanationRun[]): boolean {
  return !runs.some((r) => r.status === "succeeded" || isExplanationActive(r.status));
}
