// Input and display helpers for the monitoring page (ADR 0011), kept out of components so
// they can be unit-tested with node --test. The API is the authority on every rule here:
// these checks only catch mistakes before a TOTP code is spent on a request that would fail.
//
// No threshold has a default. The values are the owner's to choose (blueprint §5), so an
// empty field is an error, never a filled-in suggestion.

import { parseDecimal } from "./risk.ts";
import type {
  DriftPolicy,
  HoldEvent,
  MonitoringPolicy,
  Recommendation,
  ResearchTask,
  TaskOutcome,
  VersionHealth,
} from "./types.ts";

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

export type DriftKey =
  | "hold_at_expectancy_shortfall_pct"
  | "hold_at_frequency_ratio"
  | "hold_at_cost_excess_bps";

type DriftField = { key: DriftKey; label: string; above: number; max: string; places: number };

// Drift thresholds are optional: one left empty is measured and shown but never holds. The
// minimum sample is required. Bounds from services/api/app/monitoring/policy.py.
export const DRIFT_FIELDS: readonly DriftField[] = [
  {
    key: "hold_at_expectancy_shortfall_pct",
    label: "Hold when paper expectancy per trade is this many points below the walk-forward",
    above: 0,
    max: "100",
    places: 4,
  },
  {
    key: "hold_at_frequency_ratio",
    label: "Hold when paper trade frequency is off the walk-forward rate by this factor",
    above: 1,
    max: "100",
    places: 2,
  },
  {
    key: "hold_at_cost_excess_bps",
    label: "Hold when paper cost per trade exceeds the modelled round trip by this many bps",
    above: 0,
    max: "1000",
    places: 2,
  },
];

export const MIN_TRADES_LABEL = "No drift verdict below this many paper trades";

// Contract 3: the platform-wide ceiling on the maximum drawdown a strategy may declare
// (ADR 0011 §9). A strategy declaring more than this is refused paper evidence, never
// clamped. Required, no default; bounds from services/api/app/monitoring/policy.py.
export const CEILING_LABEL =
  "Platform ceiling on a strategy's declared maximum drawdown, in percent";

export type MonitoringForm = Record<
  ThresholdKey | DriftKey | "quote_currency" | "min_trades" | "max_strategy_drawdown_pct",
  string
>;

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
  const minTrades = form.min_trades.trim();
  if (minTrades === "") return { error: `${MIN_TRADES_LABEL}: required. There is no default.` };
  const min = /^\d{1,5}$/.test(minTrades) ? Number(minTrades) : NaN;
  if (!(min >= 1 && min <= 1000)) {
    return { error: `${MIN_TRADES_LABEL}: a whole number from 1 to 1000.` };
  }
  const drift: DriftPolicy = { min_trades: min };
  for (const field of DRIFT_FIELDS) {
    const raw = form[field.key].trim();
    if (raw === "") continue; // measured and shown, never holds
    const d = parseDecimal(raw, field.max, field.places);
    if (d === null || !(Number(d) > field.above)) {
      return {
        error: `${field.label}: above ${field.above}, at most ${field.max}, ${field.places} decimals.`,
      };
    }
    drift[field.key] = d;
  }
  const ceilingRaw = form.max_strategy_drawdown_pct.trim();
  if (ceilingRaw === "") return { error: `${CEILING_LABEL}: required. There is no default.` };
  const ceiling = parseDecimal(ceilingRaw, "100", 4);
  if (ceiling === null) return { error: `${CEILING_LABEL}: above 0, at most 100, 4 decimals.` };
  const v = values as Record<ThresholdKey, string | number>;
  return {
    policy: {
      contract_version: "3",
      environment: "paper",
      quote_currency: currency,
      hold_at_version_drawdown: String(v.hold_at_version_drawdown),
      hold_at_consecutive_losses: Number(v.hold_at_consecutive_losses),
      hold_at_consecutive_data_no_trades: Number(v.hold_at_consecutive_data_no_trades),
      hold_at_decision_gap_bars: Number(v.hold_at_decision_gap_bars),
      drift,
      max_strategy_drawdown_pct: ceiling,
    },
  };
}

/** The form for editing: the active policy's values, or all blank for the first. */
export function monitoringForm(policy: MonitoringPolicy | null): MonitoringForm {
  const form = { quote_currency: policy?.quote_currency ?? "" } as MonitoringForm;
  for (const field of THRESHOLD_FIELDS) form[field.key] = policy ? String(policy[field.key]) : "";
  form.min_trades = policy?.drift ? String(policy.drift.min_trades) : "";
  for (const field of DRIFT_FIELDS) form[field.key] = policy?.drift?.[field.key] ?? "";
  form.max_strategy_drawdown_pct = policy?.max_strategy_drawdown_pct ?? "";
  return form;
}

export const CONDITION_LABELS: Record<string, string> = {
  version_drawdown: "Drawdown",
  consecutive_losses: "Losing streak",
  data_no_trades: "No usable data",
  decision_gap: "No decisions",
  drift_expectancy: "Drift: expectancy",
  drift_frequency: "Drift: frequency",
  drift_cost: "Drift: cost",
  stale_valuation: "Stale prices",
};

export function conditionLabel(condition: string | null): string {
  if (condition === null) return "by hand";
  return CONDITION_LABELS[condition] ?? condition;
}

export const MONITORING_UNAVAILABLE: Record<string, string> = {
  no_policy: "No monitoring policy has been published. The monitor holds only on stale prices.",
  invalid_policy: "The active monitoring policy failed verification. The monitor holds only on stale prices.",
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

/** The breaches column: none evaluated (no policy), none reached, or the conditions, and
 *  then any condition stale prices left unmeasured (never "none"). */
export function breachText(h: Pick<VersionHealth, "breaches" | "unmeasured">): string {
  const gaps = (h.unmeasured ?? []).map(conditionLabel);
  const unmeasured = gaps.length ? `unmeasured (no current price): ${gaps.join(", ")}` : "";
  let found: string;
  if (h.breaches === null) found = "not evaluated";
  else if (h.breaches.length === 0) found = unmeasured ? "" : "none";
  else found = h.breaches.map((b) => `${conditionLabel(b.condition)} ${b.measured} ≥ ${b.threshold}`).join("; ");
  return [found, unmeasured].filter(Boolean).join("; ");
}

/** One line setting paper results against the walk-forward expectation, sample first. */
export function driftText(h: Pick<VersionHealth, "drift">): string {
  const d = h.drift;
  if (d === null) return "not measured";
  if (d.baseline === null) return `no baseline: ${d.no_baseline ?? "unknown"}`;
  return [
    `${d.paper_trades} trades in ${d.paper_bars} bars (expected ${d.expected_trades ?? "?"})`,
    `expectancy ${d.expectancy_pct ?? "–"}% vs ${d.expected_expectancy_pct ?? "–"}%`,
    `cost ${d.cost_bps ?? "–"} vs ${d.modelled_cost_bps ?? "–"} bps`,
    `baseline: backtest run ${d.baseline.run_id}`,
  ].join("; ");
}

/** A positive version id typed by the owner. */
export function parseVersionId(text: string): number | null {
  const value = text.trim();
  return /^[1-9]\d{0,15}$/.test(value) ? Number(value) : null;
}

// -- research tasks (slice E) --------------------------------------------------------------

export const ACTION_LABELS: Record<Recommendation["action"], string> = {
  pause: "Pause it (it is live)",
  keep_held: "Keep it held while the research is open",
  release: "Release the hold",
  retire: "Retire the version",
  decide: "Your call: release or retire",
};

export const OUTCOMES: readonly TaskOutcome[] = ["confirmed", "refuted", "inconclusive"];

export function taskLine(t: ResearchTask): string {
  const state = t.status === "open" ? "open" : `closed, ${t.outcome}`;
  return (
    `Task ${t.id}: strategy ${t.strategy_id} v${t.version_number}, ` +
    `${conditionLabel(t.condition)} (${state}; hypothesis ${t.hypothesis_id})`
  );
}

/** The close request for an open task, or what is wrong with the form. */
export function closeRequest(
  open: readonly Pick<ResearchTask, "id" | "status">[],
  taskId: string,
  outcome: string,
  reason: string,
): { path: string; body: { outcome: TaskOutcome; reason: string } } | string {
  const id = Number(taskId);
  if (!open.some((t) => t.id === id && t.status === "open")) return "Choose an open task.";
  if (!(OUTCOMES as readonly string[]).includes(outcome)) return "Choose an outcome.";
  const text = reason.trim();
  if (!text) return "Give a reason.";
  if (text.length > 2000) return "The reason is limited to 2000 characters.";
  return { path: `/research/tasks/${id}/close`, body: { outcome: outcome as TaskOutcome, reason: text } };
}

/** A health row's valuation, short. Only "current" (or no open positions) makes Net current. */
export function valuationCell(status: string | undefined, valuedAt: string | null | undefined): string {
  switch (status) {
    case "fresh":
      return "current";
    case "stale":
      return `STALE${valuedAt ? ` (marks of ${valuedAt})` : ""}`;
    case "unavailable":
      return "UNAVAILABLE (no mark)";
    case "not_needed":
      return "no open positions";
    default:
      return "not reported";
  }
}

/** The Net figure with its valuation: a figure from stale marks is labelled not current, and
 *  a missing valuation shows no figure. */
export function netCell(net: string | null, status: string | undefined): string {
  if (net === null || status === "unavailable") return "n/a";
  if (status === "stale") return `${net} (stale marks, not current)`;
  return net;
}
