"use client";

// Backtest views for one strategy. Every figure here is a simulation and is labelled so;
// the API decides what may run and what counts as evidence.

import { type FormEvent, useState } from "react";

import {
  COST_FIELDS,
  type CostField,
  DEFAULT_COSTS,
  describeConfiguration,
  magnitude,
  num,
  parseCosts,
  parseSearchSpace,
  pct,
  requirementLabel,
  trialsPerBacktest,
  uniqueCaveats,
} from "@/lib/backtests";
import { stateLabel } from "@/lib/strategies";
import type { BacktestRun, Evaluation, ResearchReport } from "@/lib/types";

type Send = (path: string, body: Record<string, unknown>) => Promise<boolean>;

const box = { border: "1px solid #ccc", padding: "0.75rem", marginBottom: "0.75rem" } as const;
const cell = { border: "1px solid #ddd", padding: "0.25rem 0.5rem", textAlign: "left" } as const;

export function BacktestSection({ report, onSend }: { report: ResearchReport; onSend: Send }) {
  const runs = [...report.results.backtest].reverse();
  return (
    <>
      <h2>Backtests (simulated)</h2>
      <p>
        <small>
          Backtests replay history with simulated fills and costs. They are not paper or live
          results, and a backtest alone does not show that a strategy works. Every backtest
          counts against its experiment&apos;s trial budget, whatever its outcome.
        </small>
      </p>
      {runs.length === 0 && <p>No backtest has been run.</p>}
      {runs.map((run) => (
        <RunCard key={run.id} run={run} />
      ))}
      <BacktestForm report={report} onSend={onSend} />
      <ExperimentForm onSend={onSend} />
    </>
  );
}

function RunCard({ run }: { run: BacktestRun }) {
  const result = run.result;
  return (
    <article style={box} aria-label={`Backtest ${run.id}`}>
      <h3 style={{ marginTop: 0 }}>
        Backtest {run.id} (simulated): version {run.version_number}, snapshot {run.snapshot}
      </h3>
      <p>
        <strong>{stateLabel(run.status)}</strong> · experiment {run.experiment_id}, trials{" "}
        {run.first_ordinal}–{run.first_ordinal + run.trial_count - 1} · requested by{" "}
        {run.requested_by} at {run.created_at}
      </p>
      {(run.status === "queued" || run.status === "running") && (
        <p>Waiting for the worker. This page refreshes on its own.</p>
      )}
      {run.status === "failed" && (
        <p role="alert">
          Failed: {run.error}. Its {run.trial_count} trials are recorded as failed and still
          count.
        </p>
      )}
      {result && (
        <>
          <p>
            {result.bars} bars, {result.from.slice(0, 10)} to {result.to.slice(0, 10)}. {result.split.configurations}{" "}
            configuration{result.split.configurations === 1 ? "" : "s"} searched
            {result.split.profitable_grid_fraction === null
              ? "."
              : `; ${Math.round(result.split.profitable_grid_fraction * 100)}% profitable in sample.`}
          </p>
          <SegmentTable
            rows={[
              ["In sample, chosen configuration", result.split.in_sample],
              ["Out of sample (holdout, run once)", result.split.out_of_sample],
            ]}
          />
          <h4>Walk-forward</h4>
          <p>
            Compounded across the test windows: {pct(result.walk_forward.stitched_return_pct)},{" "}
            {result.walk_forward.test_trades} trades
            {result.walk_forward.profitable_fold_fraction === null
              ? "."
              : `, ${Math.round(result.walk_forward.profitable_fold_fraction * 100)}% of windows profitable.`}
          </p>
          <SegmentTable
            rows={result.walk_forward.folds.map(
              (f, i): [string, Evaluation | null] => [`Test window ${i + 1}`, f.test],
            )}
          />
          <Caveats run={run} />
        </>
      )}
      {run.verdicts && (
        <>
          <h4>Evidence (policy {run.policy_version})</h4>
          <ul>
            {run.verdicts.map((v) => (
              <li key={v.requirement}>
                {requirementLabel(v.requirement)}:{" "}
                <strong>{v.satisfied ? "met" : "not met"}</strong>
                {v.reasons.length > 0 && ` (${v.reasons.join("; ")})`}
              </li>
            ))}
          </ul>
          <p>
            <small>
              Only the latest successful backtest of a version counts as evidence for promotion.
            </small>
          </p>
        </>
      )}
      <details>
        <summary>Provenance</summary>
        <ul>
          <li>
            Snapshot SHA-256 <code>{run.snapshot_sha256}</code>
          </li>
          <li>
            Spec hash <code>{run.spec_hash}</code>
          </li>
          <li>
            Engine {run.engine_version}, code {run.code_revision ?? "not recorded"}, policy{" "}
            {run.policy_version}
          </li>
          <li>
            Costs per side: fee {run.costs.fee_bps} bps, half-spread {run.costs.half_spread_bps}{" "}
            bps, slippage {run.costs.slippage_bps} bps
          </li>
          <li>
            Search space <code>{JSON.stringify(run.search_space)}</code>
          </li>
        </ul>
      </details>
    </article>
  );
}

const COLUMNS = [
  "Segment",
  "Period",
  "Configuration",
  "Net return",
  "Max drawdown",
  "Trades",
  "Expectancy",
  "Buy and hold",
  "No trade",
];

function SegmentTable({ rows }: { rows: [string, Evaluation | null][] }) {
  return (
    <table style={{ borderCollapse: "collapse", marginBottom: "0.5rem" }}>
      <thead>
        <tr>
          {COLUMNS.map((h) => (
            <th key={h} style={cell} scope="col">
              {h}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.map(([name, e]) =>
          e === null ? (
            <tr key={name}>
              <th style={cell} scope="row">
                {name}
              </th>
              <td style={cell} colSpan={COLUMNS.length - 1}>
                Not run: no configuration made enough trades in sample.
              </td>
            </tr>
          ) : (
            <tr key={name}>
              <th style={cell} scope="row">
                {name}
              </th>
              <td style={cell}>
                {e.from.slice(0, 10)} to {e.to.slice(0, 10)}
              </td>
              <td style={cell}>{describeConfiguration(e.configuration)}</td>
              <td style={cell}>{pct(e.strategy.net_return_pct)}</td>
              <td style={cell}>{magnitude(e.strategy.max_drawdown_pct)}</td>
              <td style={cell}>{e.strategy.trade_count}</td>
              <td style={cell}>{pct(e.strategy.expectancy_pct)}</td>
              <td style={cell}>{pct(e.buy_and_hold_net_return_pct)}</td>
              <td style={cell}>{pct(e.no_trade_net_return_pct)}</td>
            </tr>
          ),
        )}
      </tbody>
    </table>
  );
}

function Caveats({ run }: { run: BacktestRun }) {
  const split = run.result?.split;
  if (!split) return null;
  const notes = uniqueCaveats(
    split.caveats,
    split.in_sample?.strategy.caveats,
    split.out_of_sample?.strategy.caveats,
  );
  const sharpe = split.out_of_sample?.strategy.sharpe;
  return (
    <>
      {notes.length > 0 && (
        <>
          <h4>Caveats</h4>
          <ul>
            {notes.map((c) => (
              <li key={c}>{c}</li>
            ))}
          </ul>
        </>
      )}
      {sharpe !== undefined && (
        <p>
          <small>Holdout Sharpe {num(sharpe)}. Read it with the caveats above.</small>
        </p>
      )}
    </>
  );
}

function BacktestForm({ report, onSend }: { report: ResearchReport; onSend: Send }) {
  const [error, setError] = useState<string | null>(null);
  const versions = report.versions.filter(
    (v) => v.executable && v.state !== "draft" && v.state !== "retired",
  );
  const experiments = report.ledger.items.filter((x) => x.status === "open");

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const formElement = event.currentTarget;
    const form = new FormData(formElement);
    const costInput = Object.fromEntries(
      COST_FIELDS.map(([k]) => [k, String(form.get(k) ?? "")]),
    ) as Record<CostField, string>;
    const costs = parseCosts(costInput);
    if (!costs.ok) {
      setError(costs.error);
      return;
    }
    const snapshot = String(form.get("snapshot") ?? "").trim();
    if (snapshot === "") {
      setError("Name the dataset snapshot to run on.");
      return;
    }
    setError(null);
    const ok = await onSend(`/experiments/${String(form.get("experiment"))}/backtests`, {
      version_number: Number(form.get("version")),
      snapshot,
      ...(costs.value ? { costs: costs.value } : {}),
    });
    if (ok) formElement.reset();
  }

  if (versions.length === 0 || experiments.length === 0) {
    return (
      <p>
        To run a backtest you need an executable version past Draft
        {versions.length === 0 ? " (none yet)" : ""} and an open experiment
        {experiments.length === 0 ? " (declare one below)" : ""}.
      </p>
    );
  }

  return (
    <form onSubmit={submit} style={{ ...box, display: "grid", gap: "0.5rem", maxWidth: 560 }}>
      <strong>Run a backtest</strong>
      <label>
        Version{" "}
        <select name="version" defaultValue={versions[versions.length - 1]?.number}>
          {versions.map((v) => (
            <option key={v.number} value={v.number}>
              {v.number}: {v.name} ({stateLabel(v.state)})
            </option>
          ))}
        </select>
      </label>
      <label>
        Experiment{" "}
        <select name="experiment">
          {experiments.map((x) => (
            <option key={x.id} value={x.id}>
              {x.id}: {x.purpose} ({x.trial_budget - x.trials_used} trials left)
            </option>
          ))}
        </select>
      </label>
      <label>
        Snapshot <input name="snapshot" maxLength={200} required placeholder="snapshot name" />
      </label>
      <small>
        Snapshots are created and verified with the command line (<code>snapshot create</code>
        ). The run checks the snapshot&apos;s hash before using it.
      </small>
      <fieldset>
        <legend>Costs per side in basis points (blank: the defaults; never lower)</legend>
        {COST_FIELDS.map(([key, label]) => (
          <label key={key} style={{ marginRight: "0.75rem" }}>
            {label}{" "}
            <input
              name={key}
              inputMode="decimal"
              size={6}
              placeholder={String(DEFAULT_COSTS[key])}
            />
          </label>
        ))}
      </fieldset>
      {error && <p role="alert">{error}</p>}
      <span>
        <button type="submit">Queue backtest</button>
      </span>
    </form>
  );
}

function ExperimentForm({ onSend }: { onSend: Send }) {
  const [space, setSpace] = useState("{}");
  const [error, setError] = useState<string | null>(null);
  const parsed = parseSearchSpace(space);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const formElement = event.currentTarget;
    const form = new FormData(formElement);
    if (!parsed.ok) {
      setError(parsed.error);
      return;
    }
    const budget = String(form.get("budget") ?? "").trim();
    if (!/^[1-9]\d{0,4}$/.test(budget) || Number(budget) > 10_000) {
      setError("The trial budget must be a whole number from 1 to 10000.");
      return;
    }
    setError(null);
    const ok = await onSend("/experiments", {
      purpose: String(form.get("purpose") ?? "").trim(),
      search_space: parsed.value,
      trial_budget: Number(budget),
    });
    if (ok) {
      formElement.reset();
      setSpace("{}");
    }
  }

  return (
    <form onSubmit={submit} style={{ ...box, display: "grid", gap: "0.5rem", maxWidth: 560 }}>
      <strong>Declare an experiment</strong>
      <small>
        Declare what you will search and how many trials you allow before looking at any
        result. A declaration cannot be changed afterwards, only closed.
      </small>
      <textarea name="purpose" placeholder="Purpose" rows={2} maxLength={2000} required />
      <label>
        Search space (JSON: entry or exit paths to lists of numbers)
        <textarea
          value={space}
          onChange={(e) => setSpace(e.target.value)}
          rows={3}
          style={{ width: "100%", fontFamily: "monospace" }}
        />
      </label>
      <small>
        {parsed.ok
          ? `Each backtest of this search uses ${trialsPerBacktest(parsed.value)} trials.`
          : parsed.error}
      </small>
      <label>
        Trial budget <input name="budget" inputMode="numeric" size={6} required />
      </label>
      {error && <p role="alert">{error}</p>}
      <span>
        <button type="submit">Declare experiment</button>
      </span>
    </form>
  );
}
