"use client";

// Two versions side by side (ADR 0011 §8). Read only. Each table holds one basis: a
// backtest figure and a paper figure never share a table, and none of it is a live result.

import { type FormEvent, useState } from "react";

import { ApiError, api } from "@/lib/client";
import {
  changeLine,
  type Comparison,
  paperRows,
  parsePair,
  type Row,
  segmentRows,
  walkForwardRows,
} from "@/lib/comparison";
import { stateLabel } from "@/lib/strategies";
import type { ReportVersion } from "@/lib/types";

const box = { border: "1px solid #ccc", padding: "0.75rem", marginBottom: "0.75rem" } as const;
const cell = { border: "1px solid #ddd", padding: "0.25rem 0.5rem", textAlign: "left" } as const;

function Table({ caption, rows, a, b }: { caption: string; rows: Row[]; a: number; b: number }) {
  return (
    <table style={{ borderCollapse: "collapse", marginBottom: "0.75rem" }}>
      <caption style={{ textAlign: "left" }}>{caption}</caption>
      <thead>
        <tr>
          <th style={cell} />
          <th style={cell}>Version {a}</th>
          <th style={cell}>Version {b}</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.label}>
            <th style={cell}>{r.label}</th>
            <td style={cell}>{r.a}</td>
            <td style={cell}>{r.b}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export function CompareSection({
  strategyId,
  versions,
}: {
  strategyId: number;
  versions: ReportVersion[];
}) {
  const [result, setResult] = useState<Comparison | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  if (versions.length < 2) return null;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const pair = parsePair(String(form.get("a") ?? ""), String(form.get("b") ?? ""));
    if (typeof pair === "string") {
      setMessage(pair);
      return;
    }
    try {
      const path = `/strategies/${strategyId}/compare?a=${pair[0]}&b=${pair[1]}`;
      setResult(await api<Comparison>(path));
      setMessage(null);
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : "Could not compare the versions.");
    }
  }

  const options = versions.map((v) => (
    <option key={v.number} value={v.number}>
      Version {v.number} ({stateLabel(v.state)})
    </option>
  ));
  const tables = (r: Comparison) => ({ a: r.a.number, b: r.b.number });

  return (
    <section>
      <h2>Compare versions</h2>
      <form onSubmit={submit} style={{ display: "flex", gap: "0.5rem", marginBottom: "0.75rem" }}>
        <select name="a" defaultValue={versions.at(-2)?.number} aria-label="Version a">
          {options}
        </select>
        <select name="b" defaultValue={versions.at(-1)?.number} aria-label="Version b">
          {options}
        </select>
        <button type="submit">Compare</button>
      </form>
      {message && <p role="alert">{message}</p>}
      {result && (
        <div style={box}>
          <p role="note">
            <strong>{result.statement}</strong>
          </p>
          <h3>
            Spec changes, version {result.a.number} to version {result.b.number}
          </h3>
          {result.spec_diff.length === 0 ? (
            <p>None.</p>
          ) : (
            <ul>
              {result.spec_diff.map((c) => (
                <li key={`${c.op}:${c.path}`}>
                  <code>{changeLine(c)}</code>
                </li>
              ))}
            </ul>
          )}
          <h3>Backtest · {result.a.backtest.basis}</h3>
          <p>
            Version {result.a.number}:{" "}
            {result.a.backtest.missing ?? `run ${result.a.backtest.run_id}`}. Version{" "}
            {result.b.number}: {result.b.backtest.missing ?? `run ${result.b.backtest.run_id}`}.
            The runs may use different data and costs; each run is listed above.
          </p>
          <Table
            caption="In sample"
            rows={segmentRows(result.a.backtest.in_sample, result.b.backtest.in_sample)}
            {...tables(result)}
          />
          <Table
            caption="Out of sample"
            rows={segmentRows(result.a.backtest.out_of_sample, result.b.backtest.out_of_sample)}
            {...tables(result)}
          />
          <Table
            caption="Walk-forward"
            rows={walkForwardRows(result.a.backtest, result.b.backtest)}
            {...tables(result)}
          />
          <h3>Paper · {result.a.paper.basis}</h3>
          {[result.a, result.b]
            .filter((s) => s.paper.missing)
            .map((s) => (
              <p key={s.number}>
                Version {s.number}: {s.paper.missing}.
              </p>
            ))}
          <Table
            caption="Paper results since entry or your newest release"
            rows={paperRows(result.a.paper, result.b.paper)}
            {...tables(result)}
          />
        </div>
      )}
    </section>
  );
}
