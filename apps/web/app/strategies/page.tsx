"use client";

import Link from "next/link";
import { type FormEvent, useCallback, useEffect, useState } from "react";

import { ApiError, api, getSession } from "@/lib/client";
import { MAX_DRAFT_CLAIMS, parseClaimIds, stateLabel } from "@/lib/strategies";
import type { DraftRun, StrategySummary } from "@/lib/types";

type View = { signedIn: boolean; strategies: StrategySummary[]; drafts: DraftRun[] };

export default function StrategiesPage() {
  const [view, setView] = useState<View | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const fetchView = useCallback(async (): Promise<View> => {
    if ((await getSession()) === null) return { signedIn: false, strategies: [], drafts: [] };
    const [strategies, drafts] = await Promise.all([
      api<StrategySummary[]>("/strategies"),
      api<DraftRun[]>("/strategy-drafts"),
    ]);
    return { signedIn: true, strategies, drafts };
  }, []);

  useEffect(() => {
    let live = true;
    fetchView().then(
      (v) => live && setView(v),
      () => live && setMessage("Could not load strategies."),
    );
    return () => {
      live = false;
    };
  }, [fetchView]);

  async function requestDraft(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const formElement = event.currentTarget;
    const form = new FormData(formElement);
    const claimIds = parseClaimIds(String(form.get("claim_ids") ?? ""));
    const name = String(form.get("name") ?? "").trim();
    const guidance = String(form.get("guidance") ?? "").trim();
    if (claimIds === null) {
      setMessage(`Give between 1 and ${MAX_DRAFT_CLAIMS} claim numbers, e.g. "12, 14".`);
      return;
    }
    if (!name) {
      setMessage("Name the new strategy.");
      return;
    }
    try {
      await api("/strategy-drafts", {
        method: "POST",
        body: JSON.stringify({
          claim_ids: claimIds,
          new_strategy_name: name,
          ...(guidance ? { guidance } : {}),
        }),
      });
      formElement.reset();
      setMessage("Draft requested. It appears below once the worker has run it.");
      setView(await fetchView());
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : "The draft request failed.");
    }
  }

  if (view?.signedIn === false) {
    return (
      <main>
        <h1>Strategies</h1>
        <p>
          <Link href="/login">Sign in</Link> to see strategies.
        </p>
      </main>
    );
  }

  return (
    <main>
      <h1>Strategies</h1>
      <p>
        Research candidates only. No strategy here has a backtest, paper-trading or live
        result yet, and none can trade.
      </p>
      {message && <p role="alert">{message}</p>}
      {view === null ? (
        <p>Loading…</p>
      ) : view.strategies.length === 0 ? (
        <p>No strategies yet.</p>
      ) : (
        <ul>
          {view.strategies.map((s) => (
            <li key={s.id}>
              <Link href={`/strategies/${s.id}`}>{s.name}</Link> · version {s.latest_number},{" "}
              {stateLabel(s.latest_state)} · by {s.created_by}
            </li>
          ))}
        </ul>
      )}

      <h2>Ask the AI for a draft</h2>
      <p>
        From claims you have accepted or corrected (their numbers are shown on the{" "}
        <Link href="/knowledge/claims">claims page</Link>). The draft becomes a new strategy in
        the draft state; anything the claims do not say is left as an open question, and a
        strategy with open questions cannot be backtested.
      </p>
      <form onSubmit={requestDraft} style={{ display: "grid", gap: "0.5rem", maxWidth: 560 }}>
        <input name="claim_ids" placeholder="Claim numbers, e.g. 12, 14" required />
        <input name="name" placeholder="New strategy name" maxLength={120} required />
        <textarea name="guidance" placeholder="Guidance (optional)" rows={3} maxLength={1000} />
        <span>
          <button type="submit">Request draft</button>
        </span>
      </form>

      <h2>Recent drafts</h2>
      {view && view.drafts.length === 0 ? (
        <p>None.</p>
      ) : (
        <ul>
          {view?.drafts.map((d) => (
            <li key={d.id}>
              Run {d.id}: {d.status}
              {d.outcome_detail ? ` (${d.outcome_detail})` : ""} · claims{" "}
              {d.claim_ids.join(", ")} · model {d.served_model ?? "not yet"}
            </li>
          ))}
        </ul>
      )}
    </main>
  );
}
