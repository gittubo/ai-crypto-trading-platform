// Input and display helpers for the monitoring page (ADR 0011), kept out of components so
// they can be unit-tested with node --test. The API is the authority on every rule here:
// these checks only catch mistakes before a TOTP code is spent on a request that would fail.
//
// No threshold has a default. The values are the owner's to choose (blueprint §5), so an
// empty field is an error, never a filled-in suggestion.

import { parseDecimal } from "./risk.ts";
import type { HoldEvent, MonitoringPolicy, VersionHealth } from "./types.ts";

export type ThresholdKey =
  | "hold_at_version_drawdown"
  | "hold_at_consecutive_losses"
  | "hold_at_consecutive_data_no_trades"
  | "hold_at_decision_gap_bars";

type DecimalField = { kind: "decimal"; max: string; places: number };
type IntField = { kind: "int"; min: number; max: number };
export type ThresholdField = { key: ThresholdKey; label: string } & (DecimalField | IntField);

// Bounds copied from services/api/app/monitoring/policy.py (and the risk policy's Notional).
// They refuse impossible values; they are not recommendations.
export const THRESHOLD_FIELDS: readonly ThresholdField[] = [
  {
    key: "hold_at_version_drawdown",
    label: "Hold at a drawdown from the version's own peak, in the quote currency",
    kind: "decimal",
    max: "1000000000000",
    places: 8,
  },
  {
    key: "hold_at_consecutive_losses",
    label: "Hold at this many losing trades in a row",
    kind: "int",
    min: 1,
    max: 100,
  },
  {
    key: "hold_at_consecutive_data_no_trades",
    label: "Hold at this many decisions in a row without usable market data",
    kind: "int",
    min: 1,
    max: 1000,
  },
  {
    key: "hold_at_decision_gap_bars",
    label: "Hold at this many closed bars without a decision",
    kind: "int",
    min: 1,
    max: 1000,
  },
];

export type MonitoringForm = Record<ThresholdKey | "quote_currency", string>;

/** The form's values as a policy, or the first problem found. */
export function buildMonitoringPolicy(
  form: MonitoringForm,
): { policy: MonitoringPolicy } | { error: string } {
  const currency = form.quote_currency.trim().toUpperCase();
  if (!/^[A-Z]{2,6}$/.test(currency)) return { error: "Quote currency: 2 to 6 letters, e.g. USD." };
  const values: Partial<Record<ThresholdKey, string | number>> = {};
  for (const field of THRESHOLD_FIELDS) {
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
        return { error: `${field.label}: above 0, at most ${field.places} decimals.` };
      }
      values[field.key] = d;
    }
  }
  const v = values as Record<ThresholdKey, string | number>;
  return {
    policy: {
      contract_version: "1",
      environment: "paper",
      quote_currency: currency,
      hold_at_version_drawdown: String(v.hold_at_version_drawdown),
      hold_at_consecutive_losses: Number(v.hold_at_consecutive_losses),
      hold_at_consecutive_data_no_trades: Number(v.hold_at_consecutive_data_no_trades),
      hold_at_decision_gap_bars: Number(v.hold_at_decision_gap_bars),
    },
  };
}

/** The form for editing: the active policy's values, or all blank for the first. */
export function monitoringForm(policy: MonitoringPolicy | null): MonitoringForm {
  const form = { quote_currency: policy?.quote_currency ?? "" } as MonitoringForm;
  for (const field of THRESHOLD_FIELDS) form[field.key] = policy ? String(policy[field.key]) : "";
  return form;
}

export const CONDITION_LABELS: Record<string, string> = {
  version_drawdown: "Drawdown",
  consecutive_losses: "Losing streak",
  data_no_trades: "No usable data",
  decision_gap: "No decisions",
};

export function conditionLabel(condition: string | null): string {
  if (condition === null) return "by hand";
  return CONDITION_LABELS[condition] ?? condition;
}

export const MONITORING_UNAVAILABLE: Record<string, string> = {
  no_policy: "No monitoring policy has been published. The monitor holds nothing.",
  invalid_policy: "The active monitoring policy failed verification. The monitor holds nothing.",
  database_unavailable: "The database could not be reached.",
};

export function monitoringUnavailable(reason: string | null): string {
  if (reason === null) return "Unavailable.";
  return MONITORING_UNAVAILABLE[reason] ?? `Unavailable: ${reason}.`;
}

/** Who held or released a version, and why. */
export function holdLine(e: HoldEvent): string {
  const who = e.source === "monitor" ? `the monitor (${conditionLabel(e.condition)})` : e.by;
  const what = e.action === "hold" ? "Held" : "Released";
  return `${what} strategy ${e.strategy_id} v${e.version_number} by ${who}: ${e.reason}`;
}

/** The breaches column: none evaluated (no policy), none reached, or the conditions. */
export function breachText(h: Pick<VersionHealth, "breaches">): string {
  if (h.breaches === null) return "not evaluated";
  if (h.breaches.length === 0) return "none";
  return h.breaches.map((b) => `${conditionLabel(b.condition)} ${b.measured} ≥ ${b.threshold}`).join("; ");
}

/** A positive version id typed by the owner. */
export function parseVersionId(text: string): number | null {
  const value = text.trim();
  return /^[1-9]\d{0,15}$/.test(value) ? Number(value) : null;
}
