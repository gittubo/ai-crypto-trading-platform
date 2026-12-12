// Display and input helpers for the strategy pages, kept out of components so they can be
// unit-tested with node --test. Whether a move is allowed is decided by the API; these
// only describe what it said.

import { compareDecimal } from "./risk.ts";
import type { PaperEvidence } from "./types.ts";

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
};

/** One line on whether the paper record counts as evidence, and if not, why. */
export function paperEvidenceLine(p: PaperEvidenceView): string {
  const head = `Paper evidence (policy ${p.policy_version}, ${p.basis}, not live)`;
  return p.met ? `${head}: met.` : `${head}: not met. ${p.reasons.join("; ")}`;
}

/** The measurements behind a policy v2 verdict, one line each. A v1 verdict has none. */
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
    lines.push(
      dd.max_drawdown_pct === null
        ? `Paper drawdown: not measurable (${dd.problem ?? "unknown"}).`
        : `Paper drawdown: ${dd.max_drawdown_pct}% of NAV, marked to completed 5m lows ` +
            `(${dd.candles_valued} candles).`,
    );
  }
  const sf = p.shortfall ?? null;
  if (sf !== null) {
    lines.push(
      sf.weighted_adverse_bps === null
        ? `Execution shortfall: not measurable (${sf.problem ?? "unknown"}).`
        : `Execution shortfall: ${sf.weighted_adverse_bps} bps weighted over ${sf.fills} ` +
            `fills (limit ${sf.limit_bps ?? "unknown"} bps; worst ${sf.max_adverse_bps} bps; ` +
            `${sf.over_model_pct}% of fills above the modelled cost). Stop gaps: ` +
            `${sf.stop_gap_fills} fills, ${sf.stop_gap_bps ?? "0"} bps, loss ${sf.stop_gap_loss ?? "0"}.`,
    );
  }
  const promo = p.promotion ?? null;
  if (promo !== null) {
    lines.push(
      promo.run_id === null
        ? "Promotion backtest: none found."
        : `Promotion backtest: run ${promo.run_id} (${promo.source}), modelled ` +
            `${promo.modelled_per_side_bps ?? "unknown"} bps per side.`,
    );
  }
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
