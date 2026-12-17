// Display helpers for comparing two strategy versions (ADR 0011 §8), kept out of the
// component so they can be unit-tested with node --test. The API labels every block with
// its basis; these helpers never put a backtest figure and a paper figure in one table.

import { magnitude, num, pct } from "./backtests.ts";
import { netCell, valuationCell } from "./monitoring.ts";

export type Headline = {
  from: string | null;
  to: string | null;
  net_return_pct: number | null;
  max_drawdown_pct: number | null;
  trade_count: number | null;
  expectancy_pct: number | null;
  profit_factor: number | null;
  sharpe: number | null;
  exposure_pct: number | null;
  buy_and_hold_net_return_pct: number | null;
};

export type BacktestBlock = {
  basis: string;
  run_id: number | null;
  missing: string | null;
  in_sample?: Headline | null;
  out_of_sample?: Headline | null;
  walk_forward?: {
    folds: number;
    stitched_return_pct: number | null;
    test_trades: number | null;
    profitable_fold_fraction: number | null;
  };
};

export type PaperBlock = {
  basis: string;
  missing: string | null;
  closed_trades?: number;
  wins?: number;
  losses?: number;
  net?: string | null;
  fees?: string | null;
  drawdown?: string | null;
  held?: boolean;
  measured_since?: string | null;
  valuation?: string;
  valued_at?: string | null;
};

export type ComparisonSide = {
  number: number;
  parent_number: number | null;
  state: string;
  spec_hash: string;
  executable: boolean;
  name: string;
  created_at: string;
  backtest: BacktestBlock;
  paper: PaperBlock;
};

export type SpecChange = {
  path: string;
  op: "added" | "removed" | "changed";
  old?: unknown;
  new?: unknown;
};

export type Comparison = {
  strategy_id: number;
  statement: string;
  a: ComparisonSide;
  b: ComparisonSide;
  spec_diff: SpecChange[];
};

export type Row = { label: string; a: string; b: string };

/** Two different version numbers chosen in the form, or what is wrong. */
export function parsePair(a: string, b: string): [number, number] | string {
  const x = Number(a);
  const y = Number(b);
  if (!Number.isInteger(x) || x < 1 || !Number.isInteger(y) || y < 1) {
    return "Choose two versions.";
  }
  if (x === y) return "Choose two different versions.";
  return [x, y];
}

function show(value: unknown): string {
  if (value === undefined) return "(none)";
  const text = JSON.stringify(value);
  return text.length > 80 ? `${text.slice(0, 77)}...` : text;
}

export function changeLine(c: SpecChange): string {
  if (c.op === "added") return `${c.path}: added ${show(c.new)}`;
  if (c.op === "removed") return `${c.path}: removed (was ${show(c.old)})`;
  return `${c.path}: ${show(c.old)} → ${show(c.new)}`;
}

const count = (v: number | null) => (v === null ? "n/a" : String(v));

const HEADLINE_ROWS: readonly [keyof Headline, string, (v: number | null) => string][] = [
  ["net_return_pct", "Net return", pct],
  ["max_drawdown_pct", "Max drawdown", magnitude],
  ["trade_count", "Trades", count],
  ["expectancy_pct", "Expectancy per trade", pct],
  ["profit_factor", "Profit factor", num],
  ["sharpe", "Sharpe (see caveats)", num],
  ["buy_and_hold_net_return_pct", "Buy and hold, same window", pct],
];

/** One backtest segment for both versions; a missing segment reads "n/a". */
export function segmentRows(a: Headline | null | undefined, b: Headline | null | undefined): Row[] {
  return HEADLINE_ROWS.map(([key, label, fmt]) => ({
    label,
    a: a ? fmt(a[key] as number | null) : "n/a",
    b: b ? fmt(b[key] as number | null) : "n/a",
  }));
}

export function walkForwardRows(a: BacktestBlock, b: BacktestBlock): Row[] {
  const rows: [string, (x: BacktestBlock) => string][] = [
    ["Folds", (x) => (x.walk_forward ? String(x.walk_forward.folds) : "n/a")],
    ["Stitched test return", (x) => pct(x.walk_forward?.stitched_return_pct ?? null)],
    ["Test trades", (x) => count(x.walk_forward?.test_trades ?? null)],
  ];
  return rows.map(([label, f]) => ({ label, a: f(a), b: f(b) }));
}

export function paperRows(a: PaperBlock, b: PaperBlock): Row[] {
  const rows: [string, (p: PaperBlock) => string][] = [
    ["Closed trades (W/L)", (p) => `${p.closed_trades} (${p.wins}/${p.losses})`],
    ["Net (quote currency)", (p) => netCell(p.net ?? null, p.valuation)],
    ["Valuation", (p) => valuationCell(p.valuation, p.valued_at)],
    ["Fees", (p) => p.fees ?? "n/a"],
    ["P&L drawdown (quote currency)", (p) => p.drawdown ?? "n/a"],
    ["Held", (p) => (p.held ? "yes" : "no")],
  ];
  const cell = (p: PaperBlock, f: (p: PaperBlock) => string) => (p.missing ? "n/a" : f(p));
  return rows.map(([label, f]) => ({ label, a: cell(a, f), b: cell(b, f) }));
}
