// Display and input helpers for backtest runs, kept out of components so they can be
// unit-tested with node --test. The API validates every request again and decides; these
// only catch obvious mistakes early and describe what the API returned.

/** The API's default cost model (services/api app/quant/backtest.py CostModel). A run may
 *  assume dearer trading than this, never cheaper. */
export const DEFAULT_COSTS = { fee_bps: 10, half_spread_bps: 5, slippage_bps: 5 } as const;
export const MAX_BPS = 500;

export type Costs = { fee_bps: number; half_spread_bps: number; slippage_bps: number };
export type CostField = keyof Costs;
export const COST_FIELDS: readonly [CostField, string][] = [
  ["fee_bps", "Fee"],
  ["half_spread_bps", "Half-spread"],
  ["slippage_bps", "Slippage"],
];

export type Parsed<T> = { ok: true; value: T } | { ok: false; error: string };

/** All three blank → the defaults (null). Otherwise all three are needed, each a number
 *  from its default up to MAX_BPS. */
export function parseCosts(input: Record<CostField, string>): Parsed<Costs | null> {
  const raw = COST_FIELDS.map(([k]) => input[k].trim());
  if (raw.every((v) => v === "")) return { ok: true, value: null };
  if (raw.some((v) => v === "")) {
    return { ok: false, error: "Give all three costs, or leave all three blank for the defaults." };
  }
  const costs = {} as Costs;
  for (const [key, label] of COST_FIELDS) {
    const text = input[key].trim();
    const value = Number(text);
    if (!/^\d+(\.\d+)?$/.test(text) || !Number.isFinite(value)) {
      return { ok: false, error: `${label} must be a number of basis points.` };
    }
    if (value < DEFAULT_COSTS[key]) {
      return {
        ok: false,
        error: `${label} may not be below the default of ${DEFAULT_COSTS[key]} bps.`,
      };
    }
    if (value > MAX_BPS) return { ok: false, error: `${label} may not exceed ${MAX_BPS} bps.` };
    costs[key] = value;
  }
  return { ok: true, value: costs };
}

export type SearchSpace = Record<string, number[]>;

/** `{"exit.max_holding_bars": [3, 4]}`: an object of dotted paths to lists of distinct
 *  numbers. `{}` is a single configuration (the spec as written). */
export function parseSearchSpace(text: string): Parsed<SearchSpace> {
  let data: unknown;
  try {
    data = JSON.parse(text.trim() === "" ? "{}" : text);
  } catch {
    return { ok: false, error: "The search space must be JSON." };
  }
  if (data === null || typeof data !== "object" || Array.isArray(data)) {
    return {
      ok: false,
      error: 'The search space must be an object, e.g. {"exit.max_holding_bars": [3, 4]}.',
    };
  }
  const out: SearchSpace = {};
  for (const [path, values] of Object.entries(data)) {
    if (!/^(entry|exit)(\.[A-Za-z0-9_]+)+$/.test(path)) {
      return { ok: false, error: `"${path}" must be a dotted path under entry or exit.` };
    }
    if (
      !Array.isArray(values) ||
      values.length === 0 ||
      !values.every((v) => typeof v === "number" && Number.isFinite(v))
    ) {
      return { ok: false, error: `"${path}" needs a non-empty list of numbers.` };
    }
    if (new Set(values).size !== values.length) {
      return { ok: false, error: `"${path}" lists a value twice.` };
    }
    out[path] = values as number[];
  }
  return { ok: true, value: out };
}

/** How many configurations the grid holds: the product of the list lengths. */
export function gridSize(space: SearchSpace): number {
  return Object.values(space).reduce((n, values) => n * values.length, 1);
}

/** Trials one backtest charges: per window (the split, then each fold), every
 *  configuration in sample plus one holdout. Mirrors app/research/backtests.trial_plan. */
export function trialsPerBacktest(space: SearchSpace, folds = 4): number {
  return (gridSize(space) + 1) * (folds + 1);
}

/** 1.234 → "+1.23%", -0.5 → "-0.50%", null → "n/a". */
export function pct(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "n/a";
  const sign = value > 0 ? "+" : value < 0 ? "-" : "";
  return `${sign}${Math.abs(value).toFixed(2)}%`;
}

/** A size such as a drawdown, without a sign: -12.5 or 12.5 → "12.50%". */
export function magnitude(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "n/a";
  return `${Math.abs(value).toFixed(2)}%`;
}

/** Each caveat once, in first-seen order. */
export function uniqueCaveats(...lists: (readonly string[] | undefined)[]): string[] {
  return [...new Set(lists.flatMap((l) => l ?? []))];
}

/** A plain number to two places, or "n/a". */
export function num(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return "n/a";
  return value.toFixed(2);
}

export function isActive(status: string): boolean {
  return status === "queued" || status === "running";
}

/** `{"exit.max_holding_bars": 3}` → "exit.max_holding_bars = 3"; empty → "as written". */
export function describeConfiguration(params: Record<string, number> | null | undefined): string {
  const entries = Object.entries(params ?? {});
  if (entries.length === 0) return "as written";
  return entries.map(([k, v]) => `${k} = ${v}`).join(", ");
}

/** "backtest_evidence" → "In-sample evidence", for the three requirements a run judges. */
export function requirementLabel(requirement: string): string {
  const labels: Record<string, string> = {
    backtest_evidence: "In-sample evidence",
    out_of_sample_evidence: "Out-of-sample evidence",
    walk_forward_evidence: "Walk-forward evidence",
  };
  return labels[requirement] ?? requirement.replaceAll("_", " ");
}
