"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { type FormEvent, useCallback, useEffect, useState } from "react";

import { isActive } from "@/lib/backtests";
import { ApiError, api, getSession } from "@/lib/client";
import { parseTotp } from "@/lib/risk";
import {
  accountLine,
  criterionLine,
  describeStep,
  MARKET_DATA_NOTICE,
  NOT_LIVE_READY_NOTICE,
  paperEvidenceLine,
  paperMeasureLines,
  SIMULATED_NOTICE,
  stateLabel,
} from "@/lib/strategies";
import {
  type Hypothesis,
  type ReportVersion,
  type ResearchReport,
  STANCES,
} from "@/lib/types";

import { AllocationSection } from "./allocation";
import { BacktestSection } from "./backtests";
import { CompareSection } from "./compare";
import { DecisionSection } from "./decisions";

const REFRESH_MS = 5000;

const box = { border: "1px solid #ccc", padding: "0.75rem", marginBottom: "0.75rem" } as const;

export default function StrategyPage() {
  const raw = useParams<{ id: string }>().id;
  const id = /^\d+$/.test(raw) ? raw : null;
  const [report, setReport] = useState<ResearchReport | null>(null);
  const [signedIn, setSignedIn] = useState<boolean | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const fetchReport = useCallback(async () => {
    if (id === null) throw new ApiError(404, "No such strategy.");
    if ((await getSession()) === null) return null;
    return api<ResearchReport>(`/strategies/${id}/report`);
  }, [id]);

  useEffect(() => {
    let live = true;
    fetchReport().then(
      (r) => {
        if (!live) return;
        setSignedIn(r !== null);
        setReport(r);
      },
      (e) => live && setMessage(e instanceof ApiError ? e.message : "Could not load the report."),
    );
    return () => {
      live = false;
    };
  }, [fetchReport]);

  // While a backtest is queued or running, reload the report until it finishes.
  const waiting = report?.results.backtest.some((run) => isActive(run.status)) ?? false;
  useEffect(() => {
    if (!waiting) return;
    let live = true;
    const timer = setTimeout(() => {
      fetchReport().then(
        (r) => {
          if (live && r !== null) setReport(r);
        },
        () => undefined, // keep the last report; the next change or reload retries
      );
    }, REFRESH_MS);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [waiting, report, fetchReport]);

  /** Sends a change, then reloads the report; the API decides whether it is allowed. */
  async function send(path: string, body: Record<string, unknown>): Promise<boolean> {
    try {
      await api(`/strategies/${id}${path}`, { method: "POST", body: JSON.stringify(body) });
      setMessage(null);
      setReport(await fetchReport());
      return true;
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : "The request failed.");
      return false;
    }
  }

  if (signedIn === false) {
    return (
      <main>
        <p>
          <Link href="/login">Sign in</Link> to see this strategy.
        </p>
      </main>
    );
  }
  if (report === null) {
    return <main>{message ? <p role="alert">{message}</p> : <p>Loading…</p>}</main>;
  }

  return (
    <main>
      <p>
        <Link href="/strategies">All strategies</Link>
      </p>
      <h1>{report.strategy.name}</h1>
      <p role="note" style={{ ...box, borderColor: "#b45309", background: "#fffbeb" }}>
        <strong>{report.results.statement}</strong>
      </p>
      <p>
        <a href={`/api/strategies/${report.strategy.id}/report.md`} download>
          Download this report (Markdown)
        </a>
      </p>
      {message && <p role="alert">{message}</p>}

      <h2>Versions</h2>
      {[...report.versions].reverse().map((v) => (
        <VersionCard key={v.number} version={v} onMove={send} />
      ))}

      <BacktestSection report={report} onSend={send} />
      <CompareSection strategyId={report.strategy.id} versions={report.versions} />
      <DecisionSection strategyId={report.strategy.id} versions={report.versions} />
      <AllocationSection strategyId={report.strategy.id} versions={report.versions} />

      <h2>Hypotheses</h2>
      {!report.knowledge_text_included && (
        <p>Cited text is withheld: this sign-in may not read the knowledge base.</p>
      )}
      {report.hypotheses.length === 0 && <p>None recorded.</p>}
      {report.hypotheses.map((h) => (
        <HypothesisCard key={h.id} hypothesis={h} onCite={send} />
      ))}
      <HypothesisForm onAdd={send} />

      <h2>Experiment ledger</h2>
      <p>
        {report.ledger.experiments} experiments, {report.ledger.trials_total} trials. Every
        trial counts, including abandoned and failed ones.
      </p>
      <ul>
        {report.ledger.items.map((x) => (
          <li key={x.id}>
            Experiment {x.id} ({x.status}): {x.purpose}; {x.trials_used} of {x.trial_budget}{" "}
            trials used
          </li>
        ))}
      </ul>

      <h2>AI drafts</h2>
      {report.drafts.length === 0 ? (
        <p>None.</p>
      ) : (
        <ul>
          {report.drafts.map((d) => (
            <li key={d.id}>
              Run {d.id}: {d.version_number ? `version ${d.version_number}` : d.status}
              {d.outcome_detail ? ` (${d.outcome_detail})` : ""} · claims{" "}
              {d.claim_ids.join(", ")} · model {d.served_model ?? "none"}, prompt{" "}
              {d.prompt_version}
            </li>
          ))}
        </ul>
      )}
    </main>
  );
}

type Send = (path: string, body: Record<string, unknown>) => Promise<boolean>;

function VersionCard({ version: v, onMove }: { version: ReportVersion; onMove: Send }) {
  const [reason, setReason] = useState("");
  return (
    <article style={box}>
      <h3 style={{ marginTop: 0 }}>
        Version {v.number}: {v.name}
      </h3>
      <p>
        <strong>{stateLabel(v.state)}</strong> · {v.executable ? "executable" : "not executable"}{" "}
        · {v.market.instruments.join(", ")} {v.market.timeframe} {v.market.market_type} · by{" "}
        {v.created_by}
        {v.ai_draft_run !== null && ` · AI draft run ${v.ai_draft_run}`}
      </p>
      <p>{accountLine(v)}</p>
      {v.summary && <p>{v.summary}</p>}
      <p>
        <small>Rationale: {v.rationale}</small>
      </p>
      {v.open_questions.length > 0 && (
        <>
          <p>Open questions (answer these in a new version before it can be backtested):</p>
          <ul>
            {v.open_questions.map((q) => (
              <li key={q.path}>
                <code>{q.path}</code>: {q.question}
              </li>
            ))}
          </ul>
        </>
      )}
      {v.paper_evidence && (
        <>
          <p>{paperEvidenceLine(v.paper_evidence)}</p>
          <p>
            {SIMULATED_NOTICE} {MARKET_DATA_NOTICE} {NOT_LIVE_READY_NOTICE}
          </p>
          {v.paper_evidence.criteria && v.paper_evidence.criteria.length > 0 && (
            <>
              <p>Mandatory criteria (policy {v.paper_evidence.policy_version}):</p>
              <ul>
                {v.paper_evidence.criteria.map((c) => (
                  <li key={c.name}>{criterionLine(c)}</li>
                ))}
              </ul>
            </>
          )}
          {paperMeasureLines(v.paper_evidence).length > 0 && (
            <ul>
              {paperMeasureLines(v.paper_evidence).map((line) => (
                <li key={line}>{line}</li>
              ))}
            </ul>
          )}
        </>
      )}
      {v.next_steps.length > 0 && (
        <div style={{ display: "grid", gap: "0.4rem" }}>
          <input
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            placeholder="Reason for a move (required)"
            maxLength={1000}
          />
          {v.next_steps.map((step) =>
            step.allowed ? (
              <span key={step.to_state}>
                <button
                  type="button"
                  disabled={!reason.trim()}
                  onClick={async () => {
                    const moved = await onMove(`/versions/${v.number}/transitions`, {
                      from_state: v.state,
                      to_state: step.to_state,
                      reason: reason.trim(),
                    });
                    if (moved) setReason("");
                  }}
                >
                  {describeStep(step)}
                </button>
              </span>
            ) : step.reauthenticate ? (
              <ConfirmStep
                key={step.to_state}
                label={describeStep(step)}
                disabled={!reason.trim()}
                onConfirm={async (credentials) => {
                  const moved = await onMove(`/versions/${v.number}/transitions`, {
                    from_state: v.state,
                    to_state: step.to_state,
                    reason: reason.trim(),
                    ...credentials,
                  });
                  if (moved) setReason("");
                  return moved;
                }}
              />
            ) : (
              <small key={step.to_state}>{describeStep(step)}</small>
            ),
          )}
        </div>
      )}
      {v.transitions.length > 0 && (
        <details>
          <summary>History</summary>
          <ul>
            {v.transitions.map((t) => (
              <li key={t.created_at + t.to_state}>
                {t.created_at}: {stateLabel(t.from_state)} → {stateLabel(t.to_state)} by{" "}
                {t.created_by} ({t.reason})
              </li>
            ))}
          </ul>
        </details>
      )}
    </article>
  );
}

/** A step the API takes only with the owner's password and a fresh TOTP code. They are
 *  read from the form on submit, sent once, and cleared either way: nothing is kept. */
function ConfirmStep({
  label,
  disabled,
  onConfirm,
}: {
  label: string;
  disabled: boolean;
  onConfirm: (credentials: { password: string; totp_code: string }) => Promise<boolean>;
}) {
  const [hint, setHint] = useState<string | null>(null);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const element = event.currentTarget;
    const form = new FormData(element);
    const password = String(form.get("password") ?? "");
    const totp = parseTotp(String(form.get("totp_code") ?? ""));
    element.reset();
    if (!password || totp === null) {
      setHint("Enter your password and a fresh 6-digit code.");
      return;
    }
    setHint(null);
    await onConfirm({ password, totp_code: totp });
  }
  return (
    <form onSubmit={submit} style={{ display: "grid", gap: "0.3rem", maxWidth: 420 }}>
      <input
        name="password"
        type="password"
        placeholder="Your password"
        autoComplete="current-password"
        required
      />
      <input
        name="totp_code"
        placeholder="Fresh 6-digit code"
        inputMode="numeric"
        autoComplete="one-time-code"
        maxLength={7}
        required
      />
      <button type="submit" disabled={disabled}>
        {label}
      </button>
      {hint && <small>{hint}</small>}
    </form>
  );
}

function HypothesisCard({ hypothesis: h, onCite }: { hypothesis: Hypothesis; onCite: Send }) {
  async function cite(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const formElement = event.currentTarget;
    const form = new FormData(formElement);
    const claim = String(form.get("claim_id") ?? "").trim();
    const note = String(form.get("note") ?? "").trim();
    if (!/^[1-9]\d*$/.test(claim)) return;
    const ok = await onCite(`/hypotheses/${h.id}/evidence`, {
      claim_id: Number(claim),
      stance: String(form.get("stance")),
      ...(note ? { note } : {}),
    });
    if (ok) formElement.reset();
  }

  return (
    <article style={box}>
      <p style={{ marginTop: 0 }}>
        <strong>Hypothesis {h.id}:</strong> {h.statement}
      </p>
      <p>Falsified if: {h.falsification}</p>
      {h.evidence.map((e) => (
        <div key={e.id} style={{ marginBottom: "0.5rem" }}>
          <small>
            {e.stance} · {e.source_title}, lines {e.line_start}–{e.line_end}
            {e.claim_id === null ? " · source deleted" : ` · claim ${e.claim_id}`}
          </small>
          {e.quote !== null && (
            <blockquote
              style={{ borderLeft: "3px solid #999", margin: 0, paddingLeft: "0.75rem" }}
            >
              “{e.quote}”
            </blockquote>
          )}
        </div>
      ))}
      <form onSubmit={cite} style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap" }}>
        <input name="claim_id" placeholder="Claim number" size={10} required />
        <select name="stance" defaultValue="supports">
          {STANCES.map((s) => (
            <option key={s} value={s}>
              {s}
            </option>
          ))}
        </select>
        <input name="note" placeholder="Note (optional)" maxLength={1000} />
        <button type="submit">Cite claim</button>
      </form>
    </article>
  );
}

function HypothesisForm({ onAdd }: { onAdd: Send }) {
  async function add(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const formElement = event.currentTarget;
    const form = new FormData(formElement);
    const ok = await onAdd("/hypotheses", {
      statement: String(form.get("statement") ?? "").trim(),
      falsification: String(form.get("falsification") ?? "").trim(),
    });
    if (ok) formElement.reset();
  }

  return (
    <form onSubmit={add} style={{ display: "grid", gap: "0.5rem", maxWidth: 560 }}>
      <textarea name="statement" placeholder="New hypothesis" rows={2} maxLength={2000} required />
      <textarea
        name="falsification"
        placeholder="What result would prove it wrong?"
        rows={2}
        maxLength={2000}
        required
      />
      <span>
        <button type="submit">Add hypothesis</button>
      </span>
    </form>
  );
}
