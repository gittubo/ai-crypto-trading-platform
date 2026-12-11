"use client";

import { useCallback, useEffect, useState } from "react";
import { ApiError, api } from "@/lib/client";
import {
  canRequestExplanation,
  EXPLANATION_STATUS_LABELS,
  headline,
  isExpired,
  isExplanationActive,
  MODE_LABELS,
  parseInstrument,
  utc,
} from "@/lib/decisions";
import type {
  ExplanationRun,
  ReportVersion,
  StoredDecision,
  TradeIntent,
} from "@/lib/types";

const REFRESH_MS = 5000;
const LIST_LIMIT = 50;
const box = { border: "1px solid #ccc", padding: "0.75rem", marginBottom: "0.75rem" } as const;

function errorText(e: unknown, fallback: string): string {
  return e instanceof ApiError ? e.message : fallback;
}

/** Decisions the API's deterministic engine stored for this strategy, newest first. */
export function DecisionSection({
  strategyId,
  versions,
}: {
  strategyId: number;
  versions: ReportVersion[];
}) {
  const [decisions, setDecisions] = useState<StoredDecision[] | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const fetchDecisions = useCallback(
    () => api<StoredDecision[]>(`/strategies/${strategyId}/decisions?limit=${LIST_LIMIT}`),
    [strategyId],
  );
  const failed = (e: unknown) => setMessage(errorText(e, "Could not load the decisions."));

  useEffect(() => {
    let live = true;
    fetchDecisions().then(
      (d) => live && setDecisions(d),
      (e) => live && setMessage(errorText(e, "Could not load the decisions.")),
    );
    return () => {
      live = false;
    };
  }, [fetchDecisions]);

  async function load() {
    try {
      setDecisions(await fetchDecisions());
    } catch (e) {
      failed(e);
    }
  }

  return (
    <section>
      <h2>Decisions</h2>
      <p>
        Each decision is made by the deterministic decision engine from closed candles. It is a
        proposal only: no order is placed, and paper decisions are recorded but not filled. Live
        trading is off.
      </p>
      <DecideForm
        strategyId={strategyId}
        versions={versions}
        onDecided={async (note) => {
          setMessage(note);
          await load();
        }}
      />
      {message && <p role="alert">{message}</p>}
      {decisions === null ? (
        <p>Loading…</p>
      ) : decisions.length === 0 ? (
        <p>None yet.</p>
      ) : (
        decisions.map((d) => <DecisionCard key={d.id} strategyId={strategyId} stored={d} />)
      )}
    </section>
  );
}

function DecideForm({
  strategyId,
  versions,
  onDecided,
}: {
  strategyId: number;
  versions: ReportVersion[];
  onDecided: (note: string) => Promise<void>;
}) {
  const executable = versions.filter((v) => v.executable);
  const latest = executable.at(-1);
  const [number, setNumber] = useState<number | null>(latest?.number ?? null);
  const [instrument, setInstrument] = useState(latest?.market.instruments[0] ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (latest === undefined || number === null) {
    return <p>No executable version yet, so no research decision can be asked for.</p>;
  }
  const parsed = parseInstrument(instrument);

  async function decide() {
    if (parsed === null) return;
    setBusy(true);
    setError(null);
    try {
      const out = await api<StoredDecision>(
        `/strategies/${strategyId}/versions/${number}/decisions`,
        { method: "POST", body: JSON.stringify({ instrument: parsed }) },
      );
      await onDecided(
        out.created
          ? `Decision ${out.id} made.`
          : `The newest closed bar already had decision ${out.id}; it is shown below.`,
      );
    } catch (e) {
      setError(errorText(e, "The request failed."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div style={{ ...box, display: "grid", gap: "0.4rem", maxWidth: "32rem" }}>
      <strong>Ask for a research decision on the newest closed bar</strong>
      <label>
        Version{" "}
        <select
          value={number}
          onChange={(e) => {
            const n = Number(e.target.value);
            setNumber(n);
            const v = executable.find((x) => x.number === n);
            if (v) setInstrument(v.market.instruments[0] ?? "");
          }}
        >
          {executable.map((v) => (
            <option key={v.number} value={v.number}>
              {v.number}: {v.name}
            </option>
          ))}
        </select>
      </label>
      <label>
        Instrument{" "}
        <input
          value={instrument}
          onChange={(e) => setInstrument(e.target.value)}
          placeholder="BTC-USDT"
          maxLength={20}
        />
      </label>
      {instrument.trim() !== "" && parsed === null && (
        <small>Use the form BASE-QUOTE, for example BTC-USDT.</small>
      )}
      <button type="button" disabled={busy || parsed === null} onClick={decide}>
        {busy ? "Deciding…" : "Decide"}
      </button>
      {error && <p role="alert">{error}</p>}
    </div>
  );
}

function DecisionCard({ strategyId, stored }: { strategyId: number; stored: StoredDecision }) {
  const d = stored.decision;
  const expired = isExpired(d, new Date());
  return (
    <article style={box}>
      <h3 style={{ marginTop: 0 }}>
        {headline(d)}
        {expired && " (expired)"}
      </h3>
      <p>
        <small>{MODE_LABELS[d.mode]}</small>
      </p>
      <p>
        Decision {stored.id} · version {d.strategy.version_number} · {d.instrument} {d.timeframe}{" "}
        {d.market_type} · bar opening {utc(d.bar_open_time)} · decided {utc(d.decided_at)}
      </p>
      {d.kind === "no_trade" ? <p>{d.detail}</p> : <IntentDetails intent={d} />}
      <details>
        <summary>Provenance</summary>
        <ul>
          <li>
            Engine {stored.engine_version}, policy {stored.policy_version}, contract{" "}
            {d.contract_version}
          </li>
          <li>
            Data as of: {d.data_as_of ? utc(d.data_as_of) : "no usable data"}
            {d.market_snapshot &&
              ` · market snapshot ${d.market_snapshot.snapshot_id} (${d.market_snapshot.content_sha256.slice(0, 12)}…)`}
          </li>
          <li>
            Spec hash <code>{d.strategy.spec_hash.slice(0, 12)}…</code> · decision key{" "}
            <code>{d.decision_key.slice(0, 12)}…</code>
          </li>
          <li>Stored {utc(stored.created_at)}</li>
        </ul>
      </details>
      <ExplanationPanel strategyId={strategyId} decisionId={stored.id} />
    </article>
  );
}

function IntentDetails({ intent: t }: { intent: TradeIntent }) {
  const exit = t.exit_policy;
  const c = t.expected_costs;
  return (
    <>
      <p>{t.thesis}</p>
      <ul>
        <li>
          Entry: market at the next bar&apos;s open; reference price {t.entry.reference_price},
          worst acceptable {t.entry.worst_price}
        </li>
        {exit && (
          <li>
            Stop loss {exit.stop_loss.distance_pct}% away (about {exit.stop_loss.indicative_price}
            {", "}
            {exit.stop_loss.kind.replaceAll("_", " ")})
            {exit.take_profit
              ? `; take profit ${exit.take_profit.distance_pct}% away (about ${exit.take_profit.indicative_price})`
              : "; no take-profit level"}
            {exit.exit_rule && "; the strategy's exit rule also applies"}
            {exit.max_holding_bars !== null && `; at most ${exit.max_holding_bars} bars`}
          </li>
        )}
        <li>
          Expected costs: {c.round_trip_bps} bps round trip (fee {c.fee_bps}, half spread{" "}
          {c.half_spread_bps}, slippage {c.slippage_bps} bps per side)
        </li>
        {t.proposed_risk_budget && (
          <li>
            Proposed risk budget: {t.proposed_risk_budget.fraction} of the account, advisory only.
            The risk service sizes any order from its own limits.
          </li>
        )}
        <li>Expires {utc(t.expires_at)}: nothing may act on it after that.</li>
      </ul>
      <p>Invalidated if:</p>
      <ul>
        {t.invalidation_conditions.map((x) => (
          <li key={x}>{x}</li>
        ))}
      </ul>
      {t.evidence_refs.length > 0 && (
        <p>
          <small>
            Evidence:{" "}
            {t.evidence_refs
              .map((r) => `${r.kind === "backtest_run" ? "backtest run" : "hypothesis"} ${r.id}`)
              .join(", ")}
          </small>
        </p>
      )}
    </>
  );
}

function ExplanationPanel({ strategyId, decisionId }: { strategyId: number; decisionId: number }) {
  const [open, setOpen] = useState(false);
  const [runs, setRuns] = useState<ExplanationRun[] | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const path = `/strategies/${strategyId}/decisions/${decisionId}/explanations`;

  const fetchRuns = useCallback(() => api<ExplanationRun[]>(path), [path]);
  const failed = (e: unknown) => setMessage(errorText(e, "Could not load the explanations."));

  // Load when opened, and while a run is queued or running, reload until it finishes.
  const waiting = runs?.some((r) => isExplanationActive(r.status)) ?? false;
  useEffect(() => {
    if (!open || (runs !== null && !waiting)) return;
    let live = true;
    const timer = setTimeout(
      () =>
        fetchRuns().then(
          (r) => live && setRuns(r),
          (e) => live && setMessage(errorText(e, "Could not load the explanations.")),
        ),
      runs === null ? 0 : REFRESH_MS,
    );
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [open, waiting, runs, fetchRuns]);

  async function load() {
    try {
      setRuns(await fetchRuns());
    } catch (e) {
      failed(e);
    }
  }

  async function request() {
    setBusy(true);
    setMessage(null);
    try {
      await api(path, { method: "POST", body: "{}" });
      await load();
    } catch (e) {
      setMessage(
        e instanceof ApiError && e.status === 503
          ? "No AI provider is configured, so explanations are unavailable."
          : errorText(e, "The request failed."),
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <details onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary>AI explanations</summary>
      <p>
        <small>
          An explanation restates the stored decision in plain words. It cannot change the
          decision, adds no evidence, and is not advice.
        </small>
      </p>
      {runs !== null && canRequestExplanation(runs) && (
        <button type="button" disabled={busy} onClick={request}>
          {busy ? "Asking…" : "Ask the AI to explain this decision"}
        </button>
      )}
      {message && <p role="alert">{message}</p>}
      {runs === null ? (
        open && <p>Loading…</p>
      ) : runs.length === 0 ? (
        <p>None yet.</p>
      ) : (
        runs.map((r) => <ExplanationCard key={r.id} run={r} />)
      )}
    </details>
  );
}

function ExplanationCard({ run: r }: { run: ExplanationRun }) {
  return (
    <div style={{ ...box, borderColor: "#6b7280", background: "#f9fafb" }}>
      <p>
        <strong>{r.label}</strong>
      </p>
      <p>
        Run {r.id}: {EXPLANATION_STATUS_LABELS[r.status] ?? r.status}
        {r.outcome_detail ? ` (${r.outcome_detail})` : ""}
      </p>
      {r.explanation && (
        <>
          <p>{r.explanation.summary}</p>
          <ul>
            {r.explanation.points.map((p) => (
              <li key={p.text}>
                {p.text}{" "}
                <small>
                  (from{" "}
                  {p.cites.map((c, i) => (
                    <span key={c}>
                      {i > 0 && ", "}
                      <code>{c}</code>
                    </span>
                  ))}
                  )
                </small>
              </li>
            ))}
          </ul>
          {r.explanation.caveats.length > 0 && (
            <>
              <p>Caveats:</p>
              <ul>
                {r.explanation.caveats.map((c) => (
                  <li key={c}>{c}</li>
                ))}
              </ul>
            </>
          )}
        </>
      )}
      <p>
        <small>
          {r.provider} · asked for {r.requested_model}, served by {r.served_model ?? "none yet"} ·
          prompt {r.prompt_version}, effort {r.effort} · {r.model_calls} model call
          {r.model_calls === 1 ? "" : "s"}, {r.input_tokens} in / {r.output_tokens} out tokens ·
          requested by {r.requested_by} {utc(r.created_at)}
        </small>
      </p>
    </div>
  );
}
