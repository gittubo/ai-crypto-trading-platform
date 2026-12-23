// Input and display helpers for the risk page (ADR 0009), kept out of components so they
// can be unit-tested with node --test. The API is the authority on every rule here: these
// checks only catch mistakes before a TOTP code is spent on a request that would fail.
//
// No limit has a default. The values are the owner's to choose (blueprint §15.6), so an
// empty field is an error, never a filled-in suggestion.

import type { EntryPause, RiskCheck, RiskPolicy } from "./types.ts";

type DecimalField = { kind: "decimal"; max: string; places: number };
type IntField = { kind: "int"; min: number; max: number };

export type PolicyKey =
  | "max_risk_per_trade_pct"
  | "max_open_risk_pct"
  | "max_position_notional_pct"
  | "max_position_notional"
  | "max_asset_exposure_pct"
  | "max_concurrent_positions"
  | "max_daily_loss_pct"
  | "max_drawdown_pct"
  | "max_state_age_seconds";

export type PolicyField = { key: PolicyKey; label: string } & (DecimalField | IntField);

// Bounds copied from services/api/app/risk/policy.py. They refuse impossible values; they
// are not recommendations.
export const POLICY_FIELDS: readonly PolicyField[] = [
  { key: "max_risk_per_trade_pct", label: "Risk per trade, % of equity", kind: "decimal", max: "5", places: 4 },
  { key: "max_open_risk_pct", label: "Open risk across positions, % of equity", kind: "decimal", max: "20", places: 4 },
  { key: "max_position_notional_pct", label: "One position, % of equity", kind: "decimal", max: "100", places: 4 },
  { key: "max_position_notional", label: "One position, in the quote currency", kind: "decimal", max: "1000000000000", places: 8 },
  { key: "max_asset_exposure_pct", label: "All positions in one asset, % of equity", kind: "decimal", max: "100", places: 4 },
  { key: "max_concurrent_positions", label: "Open positions at once", kind: "int", min: 1, max: 50 },
  { key: "max_daily_loss_pct", label: "Daily loss since 00:00 UTC, %", kind: "decimal", max: "20", places: 4 },
  { key: "max_drawdown_pct", label: "Drawdown from the high-water mark, %", kind: "decimal", max: "50", places: 4 },
  { key: "max_state_age_seconds", label: "Oldest usable account state, seconds", kind: "int", min: 1, max: 3600 },
];

export type PolicyForm = Record<PolicyKey | "quote_currency" | "allowed_instruments", string>;

const INSTRUMENT = /^[A-Z0-9]{2,10}-[A-Z]{2,6}$/;
const CURRENCY = /^[A-Z]{2,6}$/;

/** Compare two non-negative decimal strings exactly, without floating point. */
export function compareDecimal(a: string, b: string): -1 | 0 | 1 {
  const [ai = "", af = ""] = a.split(".");
  const [bi = "", bf = ""] = b.split(".");
  const aInt = ai.replace(/^0+(?=\d)/, "");
  const bInt = bi.replace(/^0+(?=\d)/, "");
  if (aInt.length !== bInt.length) return aInt.length < bInt.length ? -1 : 1;
  const width = Math.max(af.length, bf.length);
  const x = aInt + af.padEnd(width, "0");
  const y = bInt + bf.padEnd(width, "0");
  return x === y ? 0 : x < y ? -1 : 1;
}

/** A positive decimal with at most ``places`` decimals, no greater than ``max``. */
export function parseDecimal(text: string, max: string, places: number): string | null {
  const value = text.trim();
  if (!new RegExp(`^\\d{1,13}(\\.\\d{1,${places}})?$`).test(value)) return null;
  if (compareDecimal(value, "0") <= 0 || compareDecimal(value, max) > 0) return null;
  return value;
}

/** "btc-usd, ETH-USD" → ["BTC-USD", "ETH-USD"]; null if any is malformed or repeated. */
export function parseInstruments(text: string): string[] | null {
  const parts = text.split(/[\s,]+/).filter((p) => p !== "").map((p) => p.toUpperCase());
  if (parts.length === 0 || parts.length > 50) return null;
  if (new Set(parts).size !== parts.length) return null;
  return parts.every((p) => INSTRUMENT.test(p)) ? parts : null;
}

/** The form's values as a policy, or the first problem found. */
export function buildPolicy(form: PolicyForm): { policy: RiskPolicy } | { error: string } {
  const currency = form.quote_currency.trim().toUpperCase();
  if (!CURRENCY.test(currency)) return { error: "Quote currency: 2 to 6 letters, e.g. USD." };
  const instruments = parseInstruments(form.allowed_instruments);
  if (instruments === null) {
    return { error: 'Instruments: one or more like "BTC-USD", separated by commas, no repeats.' };
  }
  const foreign = instruments.filter((i) => i.split("-")[1] !== currency);
  if (foreign.length > 0) return { error: `Not quoted in ${currency}: ${foreign.join(", ")}.` };

  const values: Partial<Record<PolicyKey, string | number>> = {};
  for (const field of POLICY_FIELDS) {
    const raw = form[field.key].trim();
    if (raw === "") return { error: `${field.label}: required. There is no default.` };
    if (field.kind === "int") {
      const n = /^\d{1,5}$/.test(raw) ? Number(raw) : NaN;
      if (!(n >= field.min && n <= field.max)) {
        return { error: `${field.label}: a whole number from ${field.min} to ${field.max}.` };
      }
      values[field.key] = n;
    } else {
      const d = parseDecimal(raw, field.max, field.places);
      if (d === null) {
        return {
          error: `${field.label}: above 0, at most ${field.max}, at most ${field.places} decimals.`,
        };
      }
      values[field.key] = d;
    }
  }
  const v = values as Record<PolicyKey, string | number>;
  if (compareDecimal(String(v.max_risk_per_trade_pct), String(v.max_open_risk_pct)) > 0) {
    return { error: "Risk per trade may not exceed open risk." };
  }
  if (compareDecimal(String(v.max_daily_loss_pct), String(v.max_drawdown_pct)) > 0) {
    return { error: "Daily loss may not exceed drawdown." };
  }
  return {
    policy: {
      contract_version: "1",
      environment: "paper",
      quote_currency: currency,
      allowed_instruments: instruments,
      max_leverage: 1,
      max_risk_per_trade_pct: String(v.max_risk_per_trade_pct),
      max_open_risk_pct: String(v.max_open_risk_pct),
      max_position_notional_pct: String(v.max_position_notional_pct),
      max_position_notional: String(v.max_position_notional),
      max_asset_exposure_pct: String(v.max_asset_exposure_pct),
      max_concurrent_positions: Number(v.max_concurrent_positions),
      max_daily_loss_pct: String(v.max_daily_loss_pct),
      max_drawdown_pct: String(v.max_drawdown_pct),
      max_state_age_seconds: Number(v.max_state_age_seconds),
    },
  };
}

/** The form for editing a policy: the active one's values, or all blank for the first. */
export function policyForm(policy: RiskPolicy | null): PolicyForm {
  const form = { quote_currency: "", allowed_instruments: "" } as PolicyForm;
  for (const field of POLICY_FIELDS) form[field.key] = policy ? String(policy[field.key]) : "";
  if (policy) {
    form.quote_currency = policy.quote_currency;
    form.allowed_instruments = policy.allowed_instruments.join(", ");
  }
  return form;
}

/** A six-digit TOTP code, spaces allowed. */
export function parseTotp(text: string): string | null {
  const code = text.replace(/\s/g, "");
  return /^\d{6}$/.test(code) ? code : null;
}

/** A positive decision number. */
export function parseDecisionId(text: string): number | null {
  const value = text.trim().replace(/^#/, "");
  return /^[1-9]\d{0,15}$/.test(value) ? Number(value) : null;
}

export const UNAVAILABLE_LABELS: Record<string, string> = {
  no_policy: "No policy has been published. Nothing can be approved until you publish one.",
  invalid_policy: "The active policy failed verification. Nothing can be approved.",
  database_unavailable: "The database could not be reached. Nothing can be approved.",
  no_account: "The paper account has no money yet. Nothing can be sized until you deposit.",
  invalid_account: "The newest account snapshot is inconsistent. Nothing can be sized.",
  stale_account: "Positions are valued at old prices. Nothing can be sized until they update.",
};

export function unavailableLabel(reason: string | null): string {
  if (reason === null) return "Unavailable.";
  return UNAVAILABLE_LABELS[reason] ?? `Unavailable: ${reason}.`;
}

export const CHECK_LABELS: Record<string, string> = {
  kill_switch: "Kill switch engaged",
  policy: "No usable risk policy",
  account: "No usable account state",
  decision_integrity: "The stored intent failed verification",
  mode: "Not a paper intent",
  timing: "Outside the intent's validity window",
  strategy_state: "The strategy is no longer paper trading",
  strategy_hold: "The strategy version is held",
  instrument_allowed: "Instrument not in the policy",
  instrument_rules: "No venue rules, or the venue has halted trading",
  duplicate: "Duplicate of an open position or a pending approval",
  conflict: "Conflicts with a pending approval",
  concurrent_positions: "Too many open or pending positions",
  daily_loss: "Daily-loss breaker tripped",
  drawdown: "Drawdown breaker tripped",
  no_position: "No position to close",
  sizing: "No size fits the limits",
};

export const LIMIT_LABELS: Record<string, string> = {
  risk_per_trade: "risk per trade",
  open_risk: "open risk left",
  position_notional_pct: "position size, % of equity",
  position_notional: "position size limit",
  asset_exposure: "asset exposure left",
  cash: "cash left",
};

/** One line saying what a check decided. Quantities are shown exactly as the API sent them. */
export function verdictLine(check: RiskCheck): string {
  const side = check.action === "open_long" ? "buy" : "sell";
  if (check.outcome === "approved") {
    const limit = check.binding_limit
      ? `, limited by ${LIMIT_LABELS[check.binding_limit] ?? check.binding_limit}`
      : "";
    return `Approved: ${side} ${check.quantity} ${check.instrument} (notional ${check.notional}, risk ${check.risk_amount}${limit})`;
  }
  const reasons = check.failures.map((f) => CHECK_LABELS[f.check] ?? f.check);
  return `Rejected: ${side} ${check.instrument}. ${[...new Set(reasons)].join("; ")}`;
}

/** An approval can be acted on only until its intent expires; a rejection never. */
export function isActionable(check: RiskCheck, now: Date): boolean {
  return (
    check.outcome === "approved" &&
    check.expires_at !== null &&
    Date.parse(check.expires_at) > now.getTime()
  );
}

/** The legacy account's entry pause in one line, with what is left before it is in force. */
export function pauseLine(p: EntryPause): string {
  if (p.label === null) return `Account ${p.account_id}: entries open.`;
  if (p.entries_state === "in_force") return `Account ${p.account_id}: ${p.label}; in force.`;
  const left = `${p.buys_working} buys open or of unknown outcome, ${p.fills_unbooked} fills not booked`;
  return `Account ${p.account_id}: ${p.label}; not yet in force (${left}).`;
}

/** Whether the owner may declare the pause in force now. The API checks again. */
export function canDeclare(p: EntryPause): boolean {
  return p.entries_state === "draining" && p.buys_working === 0 && p.fills_unbooked === 0;
}
