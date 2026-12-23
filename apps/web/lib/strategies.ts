// Display and input helpers for the strategy pages, kept out of components so they can be
// unit-tested with node --test. Whether a move is allowed is decided by the API; these
// only describe what it said.

import { compareDecimal } from "./risk.ts";
import type {
  CriterionStatus,
  PaperCriterion,
  PaperEvidence,
  PaperShortfall,
  ValuationStatus,
  ReportVersion,
} from "./types.ts";

export const MAX_DRAFT_CLAIMS = 30;

/** "out_of_sample" → "Out of sample". */
export function stateLabel(state: string): string {
  const words = state.replaceAll("_", " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export type StepView = {
  to_state: string;
  allowed: boolean;
  reauthenticate?: boolean;
  reduces_exposure: boolean;
  unmet: { requirement: string; explanation: string }[];
};

/** One line saying what a lifecycle move would do, or what it still needs. */
export function describeStep(step: StepView): string {
  const target = stateLabel(step.to_state);
  if (step.allowed) {
    return step.reduces_exposure ? `Move back to ${target}` : `Promote to ${target}`;
  }
  if (step.reauthenticate) {
    return `Promote to ${target} (confirm with your password and a fresh code)`;
  }
  const needs = step.unmet.map((u) => u.explanation).join("; ");
  return `${target}: blocked. ${needs || "Not allowed from here."}`;
}

/** "12, 13 14" → [12, 13, 14]. Null if anything is not a positive whole number, or if
 *  there are none or too many. Duplicates are dropped, order kept. */
export function parseClaimIds(text: string): number[] | null {
  const parts = text.split(/[\s,]+/).filter((p) => p !== "");
  if (parts.length === 0) return null;
  const ids: number[] = [];
  for (const part of parts) {
    if (!/^[1-9]\d{0,15}$/.test(part)) return null;
    const id = Number(part);
    if (!ids.includes(id)) ids.push(id);
  }
  return ids.length <= MAX_DRAFT_CLAIMS ? ids : null;
}

export type PaperEvidenceView = {
  met: boolean;
  reasons: string[];
  policy_version: string;
  basis: string;
  account_id?: string | null;
  venue_profile?: string | null;
  profile_note?: string | null;
  entries_paused?: string | null;
};

// Statements every paper-evidence view carries (strategy, monitoring and paper pages).
export const SIMULATED_NOTICE =
  "Simulated (paper) results: no real order was placed and no real money moved.";
export const MARKET_DATA_NOTICE =
  "Paper fills and valuations use Coinbase 5-minute candles. Coinbase data is not proof of " +
  "executable prices or liquidity on any other exchange.";
export const NOT_LIVE_READY_NOTICE =
  "Met paper evidence allows owner review and approval only. It does not establish live " +
  "readiness, and live trading is impossible in this build.";

const CRITERION_LABELS: Record<string, string> = {
  window_days: "Paper window",
  closed_trades: "Closed trades",
  net_after_fees: "Net P&L after fees",
  declared_drawdown_limit: "Declared maximum drawdown",
  platform_ceiling: "Platform drawdown ceiling",
  drawdown: "Allocated-capital NAV drawdown",
  promotion_backtest: "Promotion backtest",
  paper_cost_model: "Modelled costs (paper simulator against candles)",
  execution_shortfall: "Observed execution shortfall",
  monitoring_hold: "Monitoring hold",
  halting_alert: "Halting alert",
  scope: "Scope",
};

const STATUS_LABELS: Record<CriterionStatus, string> = {
  met: "met",
  not_met: "NOT MET",
  unmeasured: "UNMEASURED (never counts as met)",
};

/** "drawdown" → "Allocated-capital NAV drawdown"; an unknown name is shown as it is. */
export function criterionLabel(name: string): string {
  return CRITERION_LABELS[name] ?? name;
}

/** One criterion with its status: met, not met, or unmeasured. */
export function criterionLine(c: PaperCriterion): string {
  return `${criterionLabel(c.name)}: ${STATUS_LABELS[c.status] ?? c.status}. ${c.detail}`;
}

/** Whether the marks behind open-position P&L are current. Only "fresh" is. */
export function valuationLine(
  status: ValuationStatus | undefined,
  valuedAt: string | null | undefined,
): string {
  const at = valuedAt ? ` (marks of ${valuedAt})` : "";
  switch (status) {
    case "fresh":
      return `Open positions valued from current marks${at}.`;
    case "stale":
      return `Valuation STALE${at}: older than the maximum valuation age. Unrealised P&L is not current and is not used.`;
    case "unavailable":
      return "Valuation UNAVAILABLE: an open position has no mark. Unrealised P&L is unknown.";
    case "not_needed":
      return "No open positions: nothing to value.";
    default:
      return "Valuation status not reported.";
  }
}

/** The paper account a version is bound to, and its pause if it has one. */
export function accountLine(
  v: Pick<ReportVersion, "account_id" | "accounting_model" | "venue_profile" | "entries_paused">,
): string {
  const paused = v.entries_paused ? `; ${v.entries_paused}` : "";
  return `Paper account ${v.account_id} (${v.accounting_model} accounting, ${v.venue_profile} venue)${paused}`;
}

/** One line on whether the paper record counts as evidence, and if not, why. */
export function paperEvidenceLine(p: PaperEvidenceView): string {
  const venue = p.venue_profile ? ` under ${p.venue_profile}` : "";
  const account = p.account_id ? `, account ${p.account_id}${venue}` : "";
  const note = p.profile_note ? ` Note: ${p.profile_note}.` : "";
  const paused = p.entries_paused ? ` [${p.entries_paused}]` : "";
  const head = `Paper evidence (policy ${p.policy_version}, ${p.basis}, not live${account})${paused}`;
  return p.met ? `${head}: met.${note}` : `${head}: not met. ${p.reasons.join("; ")}${note}`;
}

function costLine(sf: PaperShortfall): string {
  const head = "Modelled costs (paper simulator fills against Coinbase 5m candle references; not observed execution)";
  if (sf.weighted_adverse_bps === null) return `${head}: not measurable (${sf.problem ?? "unknown"}).`;
  return (
    `${head}: ${sf.weighted_adverse_bps} bps weighted over ${sf.fills} fills ` +
    `(limit ${sf.limit_bps ?? "unknown"} bps; worst ${sf.max_adverse_bps} bps; ` +
    `${sf.over_model_pct}% of fills above the backtest cost model). Stop gaps: ` +
    `${sf.stop_gap_fills} fills, ${sf.stop_gap_bps ?? "0"} bps, loss ${sf.stop_gap_loss ?? "0"}.`
  );
}

/** The measurements behind a policy v2 or v3 verdict, one line each. A v1 verdict has none. */
export function paperMeasureLines(p: PaperEvidence): string[] {
  if (p.drawdown === undefined) return [];
  const lines: string[] = [];
  const declared = p.declared_max_drawdown_pct ?? null;
  const ceiling = p.platform_ceiling_pct ?? null;
  lines.push(
    `Declared maximum drawdown: ${declared === null ? "none" : `${declared}%`}; ` +
      `platform ceiling: ${ceiling === null ? "not configured" : `${ceiling}%`}.`,
  );
  const dd = p.drawdown;
  if (dd !== null) {
    const window = p.since ? `since ${p.since}` : "over the whole paper record";
    lines.push(
      dd.max_drawdown_pct === null
        ? `Allocated-capital NAV drawdown (${window}): not measurable (${dd.problem ?? "unknown"}).`
        : `Allocated-capital NAV drawdown (${window}): ${dd.max_drawdown_pct}% of the running ` +
            `NAV peak, marked to completed 5m lows (${dd.candles_valued} candles).`,
    );
    if (dd.method) lines.push(`Drawdown method: ${dd.method}.`);
    if (dd.max_exposure_pct !== undefined && dd.max_exposure_pct !== null) {
      lines.push(
        `Largest exposure: ${dd.max_exposure_pct}% of NAV held in positions at a close ` +
          "(an exposure measure, not a drawdown).",
      );
    }
  }
  const costs = p.modelled_costs ?? p.shortfall ?? null;
  if (costs !== null) lines.push(costLine(costs));
  const promo = p.promotion ?? null;
  if (promo !== null) {
    lines.push(
      promo.run_id === null
        ? "Promotion backtest: none found."
        : `Promotion backtest: run ${promo.run_id} (${promo.source}), modelled ` +
            `${promo.modelled_per_side_bps ?? "unknown"} bps per side.`,
    );
  }
  if (p.valuation) lines.push(valuationLine(p.valuation.status, p.valuation.valued_at));
  if (p.scope) lines.push(`Scope: ${p.scope}.`);
  return lines;
}

/** The lifecycle states in which the owner may set a version's paper allocation in the
 *  web app: before and during paper trading. Allocate before paper trading starts: fills
 *  made before the first allocation leave paper drawdown unmeasurable. */
export const ALLOCATABLE_STATES: readonly string[] = [
  "walk_forward",
  "paper_trading",
  "eligible_for_review",
  "approved_for_live",
  "paused",
];

/** An allocation amount: 0 up to 1 000 000 000 000, at most 8 decimals. Zero is allowed:
 *  it stops new entries without removing the record. */
export function parseAllocation(text: string): string | null {
  const value = text.trim();
  if (!/^\d{1,13}(\.\d{1,8})?$/.test(value)) return null;
  if (compareDecimal(value, "1000000000000") > 0) return null;
  return value;
}

export type CapitalView = { bought: string; sold: string; fees: string; cash: string | null };

/** One line on what the version may spend, from its allocation and its own paper fills. */
export function allocationLine(amount: string | null, capital: CapitalView | null): string {
  if (amount === null) return "No allocation: this version opens no paper positions.";
  if (capital === null || capital.cash === null) return `Allocated ${amount} (simulated).`;
  return (
    `Allocated ${amount} (simulated). Cash ${capital.cash} after buys ${capital.bought}, ` +
    `sales ${capital.sold} and fees ${capital.fees}. Open positions are not cash.`
  );
}
