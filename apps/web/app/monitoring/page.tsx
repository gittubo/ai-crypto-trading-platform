"use client";

// Strategy monitoring (ADR 0011): holds, each paper version's health, and the owner's
// monitoring policy. Every rule is enforced by the API; this page shows its state and sends
// the owner's requests. Passwords and TOTP codes are read from the form on submit, sent
// once, and cleared: nothing is kept in state or storage. Every health figure is simulated.

import Link from "next/link";
import { type FormEvent, useCallback, useEffect, useState } from "react";

import { ApiError, api, getSession } from "@/lib/client";
import { utc } from "@/lib/decisions";
import {
  ACTION_LABELS,
  breachText,
  CEILING_LABEL,
  closeRequest,
  DRIFT_FIELDS,
  driftText,
  MIN_TRADES_LABEL,
  buildMonitoringPolicy,
  conditionLabel,
  holdLine,
  type MonitoringForm,
  monitoringForm,
  monitoringUnavailable,
  netCell,
  valuationCell,
  OUTCOMES,
  parseVersionId,
  taskLine,
  THRESHOLD_FIELDS,
} from "@/lib/monitoring";
import { figure, recordLabel, requirePaper, SIMULATED } from "@/lib/paper";
import { MARKET_DATA_NOTICE } from "@/lib/strategies";
import { parseTotp } from "@/lib/risk";
import type {
  ActiveMonitoringPolicy,
  HealthView,
  HoldsView,
  Recommendation,
  ResearchTask,
  StoredMonitoringPolicy,
} from "@/lib/types";

type View = {
  signedIn: boolean;
  holds: HoldsView | null;
  health: HealthView | null;
  policy: ActiveMonitoringPolicy | null;
  history: StoredMonitoringPolicy[];
  tasks: ResearchTask[];
  recommendations: Recommendation[];
};

const SIGNED_OUT: View = {
  signedIn: false,
  holds: null,
  health: null,
  policy: null,
  history: [],
  tasks: [],
  recommendations: [],
};

type Request = { path: string; body: object };

const box = { border: "1px solid #ccc", padding: "1rem", marginBottom: "1.5rem" } as const;
const grid = { display: "grid", gap: "0.5rem", maxWidth: 560 } as const;
const NEED_CREDENTIALS = "Enter your password and a fresh 6-digit code.";

function credentials(form: FormData): { password: string; totp_code: string } | null {
  const password = String(form.get("password") ?? "");
  const totp = parseTotp(String(form.get("totp_code") ?? ""));
  if (!password || totp === null) return null;
  return { password, totp_code: totp };
}

function Reauth() {
  return (
    <>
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
    </>
  );
}

export default function MonitoringPage() {
  const [view, setView] = useState<View | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [draft, setDraft] = useState<MonitoringForm>(monitoringForm(null));

  const fetchView = useCallback(async (): Promise<View> => {
    if ((await getSession()) === null) return SIGNED_OUT;
    const [holds, health, policy, history, tasks, recommendations] = await Promise.all([
      api<HoldsView>("/risk/holds"),
      api<HealthView>("/monitoring/health"),
      api<ActiveMonitoringPolicy>("/monitoring/policy"),
      api<StoredMonitoringPolicy[]>("/monitoring/policies"),
      api<ResearchTask[]>("/research/tasks"),
      api<Recommendation[]>("/research/recommendations"),
    ]);
    // Health figures are shown only when the API says they are simulated.
    return {
      signedIn: true,
      holds,
      health: requirePaper(health),
      policy,
      history,
      tasks,
      recommendations,
    };
  }, []);

  const load = useCallback(async () => {
    const v = await fetchView();
    setView(v);
    setDraft(monitoringForm(v.policy?.active?.policy ?? null));
  }, [fetchView]);

  useEffect(() => {
    let live = true;
    fetchView().then(
      (v) => {
        if (!live) return;
        setView(v);
        setDraft(monitoringForm(v.policy?.active?.policy ?? null));
      },
      () => live && setMessage("Could not load monitoring."),
    );
    return () => {
      live = false;
    };
  }, [fetchView]);

  async function send(
    event: FormEvent<HTMLFormElement>,
    build: (form: FormData) => Request | string,
    done: string,
  ) {
    event.preventDefault();
    const element = event.currentTarget;
    const request = build(new FormData(element));
    if (typeof request === "string") {
      setMessage(request);
      return;
    }
    try {
      await api(request.path, { method: "POST", body: JSON.stringify(request.body) });
      element.reset();
      setMessage(done);
      await load();
    } catch (e) {
      // A used or refused code is no good for a retry, and the password is not kept.
      for (const name of ["password", "totp_code"]) {
        const input = element.elements.namedItem(name);
        if (input instanceof HTMLInputElement) input.value = "";
      }
      setMessage(e instanceof ApiError ? `${e.message} (${e.status})` : "The request failed.");
    }
  }

  if (view?.signedIn === false) {
    return (
      <main>
        <h1>Monitoring</h1>
        <p>
          <Link href="/login">Sign in</Link> as the owner to see strategy monitoring.
        </p>
      </main>
    );
  }

  const held = view?.holds?.held ?? [];
  const health = view?.health ?? null;
  const active = view?.policy?.active ?? null;
  const latestVersion = view?.history[0]?.version ?? null;
  const tasks = view?.tasks ?? [];
  const openTasks = tasks.filter((t) => t.status === "open");
  const recommendations = view?.recommendations ?? [];

  return (
    <main>
      <h1>Monitoring</h1>
      <p>
        A held strategy version opens no new positions: its approvals are refused and the
        executor places none of its entries. Its exits and protective orders continue, and its
        lifecycle state does not change. The monitor holds a version when it reaches a condition
        of your monitoring policy; only you release one. Alerts are on{" "}
        <Link href="/paper">Paper trading</Link>.
      </p>
      {message && <p role="alert">{message}</p>}
      {view === null && <p>Loading…</p>}

      <section style={box}>
        <h2>Holds</h2>
        {view?.holds && held.length === 0 && <p>No strategy version is held.</p>}
        {held.length > 0 && (
          <ul>
            {held.map((e) => (
              <li key={e.id}>
                <strong>
                  Strategy {e.strategy_id} v{e.version_number} (version {e.version_id})
                </strong>{" "}
                held {utc(e.created_at)} by{" "}
                {e.source === "monitor" ? `the monitor: ${conditionLabel(e.condition)}` : e.by}.{" "}
                {e.reason}
              </li>
            ))}
          </ul>
        )}
        {held.length > 0 && (
          <>
            <h3>Release a hold</h3>
            <p>
              Releasing lets the version open positions again and asks for your password and a
              fresh code. The monitor then measures it afresh from the release, so a condition
              you have looked at does not hold it again straight away.
            </p>
            <form
              style={grid}
              onSubmit={(e) =>
                send(
                  e,
                  (f) => {
                    const id = Number(f.get("version_id"));
                    const reason = String(f.get("reason") ?? "").trim();
                    const creds = credentials(f);
                    if (!held.some((h) => h.version_id === id)) return "Choose a held version.";
                    if (!reason) return "Give a reason.";
                    if (!creds) return NEED_CREDENTIALS;
                    return { path: "/risk/holds/release", body: { version_id: id, reason, ...creds } };
                  },
                  "Hold released.",
                )
              }
            >
              <select name="version_id" defaultValue="">
                <option value="" disabled>
                  Held version
                </option>
                {held.map((h) => (
                  <option key={h.version_id} value={h.version_id}>
                    Strategy {h.strategy_id} v{h.version_number} (version {h.version_id})
                  </option>
                ))}
              </select>
              <input name="reason" placeholder="Why is it safe to resume?" maxLength={2000} />
              <Reauth />
              <span>
                <button type="submit">Release hold</button>
              </span>
            </form>
          </>
        )}
        <h3>Hold a version by hand</h3>
        <form
          style={grid}
          onSubmit={(e) =>
            send(
              e,
              (f) => {
                const id = parseVersionId(String(f.get("version_id") ?? ""));
                const reason = String(f.get("reason") ?? "").trim();
                if (id === null) return "Give a version number from the table below.";
                if (!reason) return "Give a reason.";
                return { path: "/risk/holds", body: { version_id: id, reason } };
              },
              "Version held.",
            )
          }
        >
          <input name="version_id" placeholder="Version number" inputMode="numeric" required />
          <input name="reason" placeholder="Why hold it?" maxLength={2000} required />
          <span>
            <button type="submit">Hold version</button>
          </span>
        </form>
        {view?.holds && view.holds.history.length > 0 && (
          <details>
            <summary>History ({view.holds.history.length})</summary>
            <ul>
              {view.holds.history.map((e) => (
                <li key={e.id}>
                  {utc(e.created_at)}: {holdLine(e)}
                </li>
              ))}
            </ul>
          </details>
        )}
      </section>

      <section style={box}>
        <h2>Research tasks and recommendations</h2>
        <p>
          Each hold by the monitor opens a research task with a hypothesis in the strategy&apos;s
          research ledger. A finding is an observed association between a version and a
          condition, measured in simulated (paper) trading; no cause has been shown. Research
          never changes the version it is about: a revision is a new draft version, requested
          through the API from an open task. The recommendations below are advisory: nothing
          is paused, released or retired until you do it.
        </p>
        {view && recommendations.length === 0 && <p>No recommendation.</p>}
        {recommendations.length > 0 && (
          <ul>
            {recommendations.map((r) => (
              <li key={r.task_id}>
                <strong>
                  Strategy {r.strategy_id} v{r.version_number}: {ACTION_LABELS[r.action]}
                </strong>{" "}
                ({r.reason}). {r.caveat}
              </li>
            ))}
          </ul>
        )}
        {view && tasks.length === 0 && <p>No research task has been opened.</p>}
        {tasks.length > 0 && (
          <ul>
            {tasks.map((t) => (
              <li key={t.id}>
                {taskLine(t)}, opened {utc(t.created_at)}.{" "}
                {t.breaches.map((b) => `${b.detail} (threshold ${b.threshold})`).join("; ")}
                {t.close_reason && ` Closed ${utc(t.closed_at ?? "")}: ${t.close_reason}`}
              </li>
            ))}
          </ul>
        )}
        {openTasks.length > 0 && (
          <>
            <h3>Close a task</h3>
            <form
              style={grid}
              onSubmit={(e) =>
                send(
                  e,
                  (f) =>
                    closeRequest(
                      openTasks,
                      String(f.get("task_id") ?? ""),
                      String(f.get("outcome") ?? ""),
                      String(f.get("reason") ?? ""),
                    ),
                  "Task closed.",
                )
              }
            >
              <select name="task_id" defaultValue="">
                <option value="" disabled>
                  Open task
                </option>
                {openTasks.map((t) => (
                  <option key={t.id} value={t.id}>
                    {taskLine(t)}
                  </option>
                ))}
              </select>
              <select name="outcome" defaultValue="">
                <option value="" disabled>
                  Outcome
                </option>
                {OUTCOMES.map((o) => (
                  <option key={o} value={o}>
                    {o}
                  </option>
                ))}
              </select>
              <input name="reason" placeholder="What did the research show?" maxLength={2000} />
              <span>
                <button type="submit">Close task</button>
              </span>
            </form>
          </>
        )}
      </section>

      <section style={box}>
        <h2>Strategy health · {SIMULATED}</h2>
        {health && (
          <p>
            As of {utc(health.as_of)}.{" "}
            {health.policy_version !== null
              ? `Conditions of monitoring policy version ${health.policy_version}.`
              : monitoringUnavailable(health.policy_unavailable_reason)}{" "}
            {MARKET_DATA_NOTICE} Open positions are valued from those marks; a valuation
            older than{" "}
            {health.max_valuation_age_seconds !== undefined
              ? `${Math.round(health.max_valuation_age_seconds / 60)} minutes`
              : "the configured maximum age"}{" "}
            is labelled stale and its Net is not current. {health.drawdown_method}{" "}
            This is not the allocated-capital NAV drawdown that paper evidence judges (shown on
            each strategy page). Drawdown, streaks and gaps count from your newest release of a
            version, where there is one. A blank figure could not be measured (a position without a price). A
            condition that needs current prices is listed as unmeasured while they are stale:
            never a pass and never &ldquo;none&rdquo;. If open positions go without a current
            price for longer than{" "}
            {health.persistent_staleness_seconds !== undefined
              ? `${Math.round(health.persistent_staleness_seconds / 60)} minutes`
              : "the configured limit"}
            , the monitor holds their version and raises a halting alert. Prices that resume
            release nothing: you release the version, and only once its prices are current. Drift sets paper results since the version entered paper trading
            (or your newest release) against the walk-forward test windows of the backtest it
            was promoted on. Below the policy&apos;s minimum sample there is no drift verdict,
            and a difference is an association, not a shown cause.
          </p>
        )}
        {health && health.versions.length === 0 && <p>No version is paper trading.</p>}
        {health && health.versions.length > 0 && (
          <table>
            <thead>
              <tr>
                <th>Version</th>
                <th>State</th>
                <th>Held</th>
                <th>Trades (W/L)</th>
                <th>Net (quote currency)</th>
                <th>Valuation</th>
                <th>P&amp;L drawdown (quote currency)</th>
                <th>Losing streak</th>
                <th>No-data streak</th>
                <th>Bars without a decision</th>
                <th>Measured since</th>
                <th>Drift: simulated (paper) against backtest</th>
                <th>Breaches</th>
              </tr>
            </thead>
            <tbody>
              {health.versions.map((h) => (
                <tr key={h.version_id}>
                  <td>
                    <Link href={`/strategies/${h.strategy_id}`}>
                      Strategy {h.strategy_id} v{h.version_number}
                    </Link>{" "}
                    ({h.version_id}, {h.timeframe}; {recordLabel(h)})
                  </td>
                  <td>{h.state}</td>
                  <td>{h.held ? "HELD" : "no"}</td>
                  <td>
                    {h.closed_trades} ({h.wins}/{h.losses})
                  </td>
                  <td>{netCell(h.net, h.valuation)}</td>
                  <td>{valuationCell(h.valuation, h.valued_at)}</td>
                  <td>{figure(h.drawdown)}</td>
                  <td>{h.consecutive_losses}</td>
                  <td>{h.consecutive_data_no_trades}</td>
                  <td>{h.decision_gap_bars}</td>
                  <td>{h.measured_since ? utc(h.measured_since) : "start"}</td>
                  <td>{driftText(h)}</td>
                  <td>{breachText(h)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section style={box}>
        <h2>Monitoring policy</h2>
        {view?.policy && !view.policy.available && (
          <p role="status">
            <strong>{monitoringUnavailable(view.policy.unavailable_reason)}</strong>
          </p>
        )}
        {active?.policy && (
          <>
            <p>
              Version {active.version}, published by {active.created_by} on{" "}
              {utc(active.created_at)}: {active.rationale}
            </p>
            <table>
              <tbody>
                <tr>
                  <td>Quote currency</td>
                  <td>{active.policy.quote_currency}</td>
                </tr>
                {THRESHOLD_FIELDS.map((f) => (
                  <tr key={f.key}>
                    <td>{f.label}</td>
                    <td>{String(active.policy?.[f.key])}</td>
                  </tr>
                ))}
                <tr>
                  <td>{MIN_TRADES_LABEL}</td>
                  <td>{active.policy.drift?.min_trades ?? "no drift section (contract 1)"}</td>
                </tr>
                {DRIFT_FIELDS.map((f) => (
                  <tr key={f.key}>
                    <td>{f.label}</td>
                    <td>{active.policy?.drift?.[f.key] ?? "not set: measured, never holds"}</td>
                  </tr>
                ))}
                <tr>
                  <td>{CEILING_LABEL}</td>
                  <td>
                    {active.policy.max_strategy_drawdown_pct ??
                      "none (contract 1 or 2): no strategy can meet paper evidence v2"}
                  </td>
                </tr>
              </tbody>
            </table>
          </>
        )}
        <h3>{active ? "Publish a new version" : "Publish the first policy"}</h3>
        <p>
          The thresholds are yours to choose, and no field has a default
          {active ? " (the form starts from the active version)" : ""}. A version is held when a
          measured value reaches its threshold. Publishing asks for your password and a fresh
          code, and adds a version; earlier versions are kept.
        </p>
        <form
          style={grid}
          onSubmit={(e) =>
            send(
              e,
              (f) => {
                const built = buildMonitoringPolicy(draft);
                if ("error" in built) return built.error;
                const rationale = String(f.get("rationale") ?? "").trim();
                const creds = credentials(f);
                if (!rationale) return "Give a rationale.";
                if (!creds) return NEED_CREDENTIALS;
                return {
                  path: "/monitoring/policies",
                  body: {
                    policy: built.policy,
                    rationale,
                    expected_version: latestVersion,
                    ...creds,
                  },
                };
              },
              "Monitoring policy published.",
            )
          }
        >
          <label>
            Quote currency{" "}
            <input
              value={draft.quote_currency}
              onChange={(e) => setDraft({ ...draft, quote_currency: e.target.value })}
              placeholder="e.g. USD"
              maxLength={6}
            />
          </label>
          {THRESHOLD_FIELDS.map((field) => (
            <label key={field.key}>
              {field.label}{" "}
              <input
                value={draft[field.key]}
                onChange={(e) => setDraft({ ...draft, [field.key]: e.target.value })}
                inputMode={field.kind === "int" ? "numeric" : "decimal"}
              />
            </label>
          ))}
          <label>
            {MIN_TRADES_LABEL}{" "}
            <input
              value={draft.min_trades}
              onChange={(e) => setDraft({ ...draft, min_trades: e.target.value })}
              inputMode="numeric"
            />
          </label>
          {DRIFT_FIELDS.map((field) => (
            <label key={field.key}>
              {field.label} (optional: leave empty to measure without holding){" "}
              <input
                value={draft[field.key]}
                onChange={(e) => setDraft({ ...draft, [field.key]: e.target.value })}
                inputMode="decimal"
              />
            </label>
          ))}
          <label>
            {CEILING_LABEL} (a strategy declaring more is refused, not clamped){" "}
            <input
              value={draft.max_strategy_drawdown_pct}
              onChange={(e) => setDraft({ ...draft, max_strategy_drawdown_pct: e.target.value })}
              inputMode="decimal"
            />
          </label>
          <textarea name="rationale" placeholder="Why these thresholds?" rows={2} maxLength={2000} />
          <Reauth />
          <span>
            <button type="submit">Publish monitoring policy</button>
          </span>
        </form>
        {view && view.history.length > 0 && (
          <details>
            <summary>All versions ({view.history.length})</summary>
            <ul>
              {view.history.map((p) => (
                <li key={p.id}>
                  Version {p.version} by {p.created_by}, {utc(p.created_at)}
                  {p.verified ? "" : " (FAILED VERIFICATION)"}: {p.rationale}
                </li>
              ))}
            </ul>
          </details>
        )}
      </section>
    </main>
  );
}
