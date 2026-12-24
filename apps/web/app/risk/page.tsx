"use client";

// The owner's risk controls (ADR 0009): the kill switch, the paper risk policy, the paper
// account and pre-trade checks. Every rule is enforced by the API; this page only shows its
// state and sends the owner's requests. Passwords and TOTP codes are read from the form on
// submit, sent once, and cleared: nothing is kept in state or storage.

import Link from "next/link";
import { type FormEvent, useCallback, useEffect, useState } from "react";

import { ApiError, api, getSession } from "@/lib/client";
import { utc } from "@/lib/decisions";
import {
  buildPolicy,
  canDeclare,
  CHECK_LABELS,
  isActionable,
  parseDecimal,
  parseDecisionId,
  parseTotp,
  pauseLine,
  POLICY_FIELDS,
  type PolicyForm,
  policyForm,
  unavailableLabel,
  verdictLine,
} from "@/lib/risk";
import type {
  AccountView,
  ActivePolicy,
  EntryPause,
  KillSwitch,
  RiskCheck,
  StoredPolicy,
} from "@/lib/types";

type View = {
  signedIn: boolean;
  killSwitch: KillSwitch | null;
  pause: EntryPause | null;
  policy: ActivePolicy | null;
  history: StoredPolicy[];
  account: AccountView | null;
  checks: RiskCheck[];
};

const SIGNED_OUT: View = {
  signedIn: false,
  killSwitch: null,
  pause: null,
  policy: null,
  history: [],
  account: null,
  checks: [],
};

type Request = { path: string; body: object };

const box = { border: "1px solid #ccc", padding: "1rem", marginBottom: "1.5rem" } as const;
const grid = { display: "grid", gap: "0.5rem", maxWidth: 560 } as const;
const NEED_CREDENTIALS = "Enter your password and a fresh 6-digit code.";

/** Password and a TOTP code from a form, or null if either is missing or malformed. */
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

/** The request for a step of the entry pause, or what the form still needs. */
function pauseStep(step: "engage" | "declare") {
  return (form: FormData): Request | string => {
    const reason = String(form.get("reason") ?? "").trim();
    const creds = credentials(form);
    if (!reason) return "Give a reason.";
    if (!creds) return NEED_CREDENTIALS;
    return { path: `/risk/entry-pause/${step}`, body: { reason, ...creds } };
  };
}

function PauseForm({
  label,
  onSubmit,
}: {
  label: string;
  onSubmit: (event: FormEvent<HTMLFormElement>) => void;
}) {
  return (
    <form style={grid} onSubmit={onSubmit}>
      <input name="reason" placeholder="Reason" maxLength={2000} required />
      <Reauth />
      <span>
        <button type="submit">{label}</button>
      </span>
    </form>
  );
}

export default function RiskPage() {
  const [view, setView] = useState<View | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [draft, setDraft] = useState<PolicyForm>(policyForm(null));

  const fetchView = useCallback(async (): Promise<View> => {
    if ((await getSession()) === null) return SIGNED_OUT;
    const [killSwitch, pause, policy, history, account, checks] = await Promise.all([
      api<KillSwitch>("/risk/kill-switch"),
      api<EntryPause>("/risk/entry-pause"),
      api<ActivePolicy>("/risk/policy"),
      api<StoredPolicy[]>("/risk/policies"),
      api<AccountView>("/risk/account"),
      api<RiskCheck[]>("/risk/checks"),
    ]);
    return { signedIn: true, killSwitch, pause, policy, history, account, checks };
  }, []);

  useEffect(() => {
    let live = true;
    fetchView().then(
      (v) => {
        if (!live) return;
        setView(v);
        setDraft(policyForm(v.policy?.active?.policy ?? null));
      },
      () => live && setMessage("Could not load the risk controls."),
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
      const v = await fetchView();
      setView(v);
      setDraft(policyForm(v.policy?.active?.policy ?? null));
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
        <h1>Risk</h1>
        <p>
          <Link href="/login">Sign in</Link> as the owner to see the risk controls.
        </p>
      </main>
    );
  }

  const ks = view?.killSwitch ?? null;
  const pause = view?.pause ?? null;
  const active = view?.policy?.active ?? null;
  const latestVersion = view?.history[0]?.version ?? null;
  const acct = view?.account ?? null;
  const now = new Date();

  return (
    <main>
      <h1>Risk</h1>
      <p>
        Paper trading only. Nothing on this page places an order: a check approves or rejects a
        stored paper intent, and only the execution worker acts on an approval, on paper,
        until it expires. Its orders, fills, PnL and alerts are on{" "}
        <Link href="/paper">Paper trading</Link>.
      </p>
      {message && <p role="alert">{message}</p>}
      {view === null && <p>Loading…</p>}

      <section style={box}>
        <h2>Kill switch</h2>
        {ks && (
          <p>
            <strong>{ks.engaged ? "ENGAGED: no new orders" : "Off"}</strong>
            {ks.last &&
              ` · last ${ks.last.action} by ${ks.last.by} via ${ks.last.via}, ` +
                `${utc(ks.last.created_at)}: ${ks.last.reason}`}
          </p>
        )}
        <p>
          Engaging stops new orders, exits included. Open positions are left as they are: closing
          them is your decision. Engaging needs no code, so it is quick; releasing needs your
          password and a fresh code.
        </p>
        <form
          style={grid}
          onSubmit={(e) =>
            send(
              e,
              (f) => {
                const reason = String(f.get("reason") ?? "").trim();
                if (!reason) return "Give a reason.";
                return { path: "/risk/kill-switch/engage", body: { reason } };
              },
              "Kill switch engaged.",
            )
          }
        >
          <input name="reason" placeholder="Why stop trading?" maxLength={2000} required />
          <span>
            <button type="submit">Engage kill switch</button>
          </span>
        </form>
        {ks?.engaged && (
          <form
            style={{ ...grid, marginTop: "1rem" }}
            onSubmit={(e) =>
              send(
                e,
                (f) => {
                  const reason = String(f.get("reason") ?? "").trim();
                  const creds = credentials(f);
                  if (!reason) return "Give a reason.";
                  if (!creds) return NEED_CREDENTIALS;
                  return { path: "/risk/kill-switch/release", body: { reason, ...creds } };
                },
                "Kill switch released.",
              )
            }
          >
            <input
              name="reason"
              placeholder="Why is it safe to resume?"
              maxLength={2000}
              required
            />
            <Reauth />
            <span>
              <button type="submit">Release kill switch</button>
            </span>
          </form>
        )}
        {ks && ks.history.length > 0 && (
          <details>
            <summary>History ({ks.history.length})</summary>
            <ul>
              {ks.history.map((e) => (
                <li key={e.id}>
                  {utc(e.created_at)}: {e.action} by {e.by} via {e.via}: {e.reason}
                </li>
              ))}
            </ul>
          </details>
        )}
      </section>

      <section style={box}>
        <h2>Pause of the legacy account</h2>
        {pause && (
          <p>
            <strong>{pauseLine(pause)}</strong>
          </p>
        )}
        <p>
          Pausing refuses every new buy of the legacy account and holds its versions that trade.
          Stops, exits and take-profits go on, and a buy the venue already accepted is left to
          finish. It cannot be undone here. Declare it in force once nothing is left to finish.
        </p>
        {pause?.entries_state === "open" && (
          <PauseForm
            label="Pause legacy entries"
            onSubmit={(e) => send(e, pauseStep("engage"), "Legacy entries paused.")}
          />
        )}
        {pause && canDeclare(pause) && (
          <PauseForm
            label="Declare in force"
            onSubmit={(e) => send(e, pauseStep("declare"), "The pause is in force.")}
          />
        )}
      </section>

      <section style={box}>
        <h2>Paper risk policy</h2>
        {view?.policy && !view.policy.available && (
          <p role="status">
            <strong>{unavailableLabel(view.policy.unavailable_reason)}</strong>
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
                <tr>
                  <td>Instruments</td>
                  <td>{active.policy.allowed_instruments.join(", ")}</td>
                </tr>
                <tr>
                  <td>Leverage</td>
                  <td>none (spot only)</td>
                </tr>
                {POLICY_FIELDS.map((f) => (
                  <tr key={f.key}>
                    <td>{f.label}</td>
                    <td>{String(active.policy?.[f.key])}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </>
        )}

        <h3>{active ? "Publish a new version" : "Publish the first policy"}</h3>
        <p>
          The limits are yours to choose, and no field has a default
          {active ? " (the form starts from the active version)" : ""}. Publishing asks for your
          password and a fresh code, and adds a version; earlier versions are kept.
        </p>
        <form
          style={grid}
          onSubmit={(e) =>
            send(
              e,
              (f) => {
                const built = buildPolicy(draft);
                if ("error" in built) return built.error;
                const rationale = String(f.get("rationale") ?? "").trim();
                const creds = credentials(f);
                if (!rationale) return "Give a rationale.";
                if (!creds) return NEED_CREDENTIALS;
                return {
                  path: "/risk/policies",
                  body: {
                    policy: built.policy,
                    rationale,
                    expected_version: latestVersion,
                    ...creds,
                  },
                };
              },
              "Policy published.",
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
          <label>
            Instruments{" "}
            <input
              value={draft.allowed_instruments}
              onChange={(e) => setDraft({ ...draft, allowed_instruments: e.target.value })}
              placeholder="e.g. BTC-USD, ETH-USD"
            />
          </label>
          {POLICY_FIELDS.map((field) => (
            <label key={field.key}>
              {field.label}{" "}
              <input
                value={draft[field.key]}
                onChange={(e) => setDraft({ ...draft, [field.key]: e.target.value })}
                inputMode={field.kind === "int" ? "numeric" : "decimal"}
              />
            </label>
          ))}
          <textarea name="rationale" placeholder="Why these limits?" rows={2} maxLength={2000} />
          <Reauth />
          <span>
            <button type="submit">Publish policy</button>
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

      <section style={box}>
        <h2>
          Paper account{acct ? ` ${acct.account_id} (${acct.accounting_model} accounting)` : ""}
        </h2>
        {acct && !acct.available && (
          <p role="status">
            <strong>{unavailableLabel(acct.unavailable_reason)}</strong>
          </p>
        )}
        {acct?.account && (
          <>
            <p>
              Simulated. Cash {acct.account.cash} {acct.account.quote_currency} · equity{" "}
              {acct.account.equity} · high-water mark {acct.account.high_water_mark} · as of{" "}
              {utc(acct.account.as_of)}
            </p>
            {acct.account.positions.length === 0 ? (
              <p>No open positions.</p>
            ) : (
              <table>
                <thead>
                  <tr>
                    <th>Instrument</th>
                    <th>Quantity</th>
                    <th>Entry</th>
                    <th>Stop</th>
                    <th>Mark</th>
                  </tr>
                </thead>
                <tbody>
                  {acct.account.positions.map((p) => (
                    <tr key={p.instrument}>
                      <td>{p.instrument}</td>
                      <td>{p.quantity}</td>
                      <td>{p.entry_price}</td>
                      <td>{p.stop_price ?? "none"}</td>
                      <td>{p.mark_price}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </>
        )}
        <h3>Deposit paper cash</h3>
        <p>
          Simulated money only. The amount is yours to choose, and depositing asks for your
          password and a fresh code. Deposits wait until no position is open.
        </p>
        <form
          style={grid}
          onSubmit={(e) =>
            send(
              e,
              (f) => {
                const amount = parseDecimal(String(f.get("amount") ?? ""), "1000000000000", 8);
                const currency = String(f.get("quote_currency") ?? "").trim().toUpperCase();
                const note = String(f.get("note") ?? "").trim();
                const creds = credentials(f);
                if (amount === null) return "Amount: above 0, at most 8 decimals.";
                if (!/^[A-Z]{2,6}$/.test(currency)) return "Currency: 2 to 6 letters, e.g. USD.";
                if (!note) return "Add a note.";
                if (!creds) return NEED_CREDENTIALS;
                return {
                  path: "/risk/account/deposits",
                  body: { amount, quote_currency: currency, note, ...creds },
                };
              },
              "Deposit recorded.",
            )
          }
        >
          <input name="amount" placeholder="Amount" inputMode="decimal" required />
          <input
            name="quote_currency"
            placeholder="Currency, e.g. USD"
            defaultValue={acct?.account?.quote_currency ?? ""}
            key={acct?.account?.quote_currency ?? "none"}
            maxLength={6}
            required
          />
          <input name="note" placeholder="Note" maxLength={2000} required />
          <Reauth />
          <span>
            <button type="submit">Deposit</button>
          </span>
        </form>
      </section>

      <section style={box}>
        <h2>Pre-trade checks</h2>
        <p>
          Check a stored paper trade intent by its decision number. The first verdict is final:
          checking again shows the same one. An approval is good only until the intent expires.
        </p>
        <form
          style={{ display: "flex", gap: "0.5rem" }}
          onSubmit={(e) =>
            send(
              e,
              (f) => {
                const id = parseDecisionId(String(f.get("decision_id") ?? ""));
                if (id === null) return "Give a decision number.";
                return { path: "/risk/checks", body: { decision_id: id } };
              },
              "Checked. The verdict is below.",
            )
          }
        >
          <input name="decision_id" placeholder="Decision number" inputMode="numeric" required />
          <button type="submit">Run checks</button>
        </form>
        {view && view.checks.length === 0 ? (
          <p>No checks yet.</p>
        ) : (
          <ul>
            {view?.checks.map((c) => (
              <li key={c.id}>
                Decision {c.decision_id}, {utc(c.evaluated_at)}: {verdictLine(c)}
                {c.outcome === "approved" &&
                  (isActionable(c, now)
                    ? ` · valid until ${utc(c.expires_at ?? "")}`
                    : " · expired")}
                {c.failures.length > 0 && (
                  <ul>
                    {c.failures.map((f, i) => (
                      <li key={i}>
                        {CHECK_LABELS[f.check] ?? f.check}: {f.detail}
                      </li>
                    ))}
                  </ul>
                )}
              </li>
            ))}
          </ul>
        )}
      </section>
    </main>
  );
}
