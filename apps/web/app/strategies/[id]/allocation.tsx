"use client";

import { type FormEvent, useCallback, useEffect, useState } from "react";
import { ApiError, api } from "@/lib/client";
import { parseTotp } from "@/lib/risk";
import { ALLOCATABLE_STATES, allocationLine, parseAllocation } from "@/lib/strategies";
import type { AllocationView, ReportVersion } from "@/lib/types";

const box = { border: "1px solid #ccc", padding: "0.75rem", marginBottom: "0.75rem" } as const;

function errorText(e: unknown, fallback: string): string {
  return e instanceof ApiError ? e.message : fallback;
}

/** The owner's paper capital allocation for each version that may trade on paper. Risk
 *  opens nothing for a version without one. Simulated money only. */
export function AllocationSection({
  strategyId,
  versions,
}: {
  strategyId: number;
  versions: ReportVersion[];
}) {
  const shown = versions.filter((v) => ALLOCATABLE_STATES.includes(v.state));
  return (
    <>
      <h2>Paper capital</h2>
      <p>
        Each version trades only the simulated capital you allocate to it. A version without an
        allocation opens nothing. Allocations of all versions may not exceed the paper
        account&apos;s equity. Lowering one blocks new entries but sells nothing. Allocate before
        paper trading starts: fills made before the first allocation leave the version&apos;s
        paper drawdown unmeasurable.
      </p>
      {shown.length === 0 && <p>No version is at or past walk-forward testing.</p>}
      {[...shown].reverse().map((v) => (
        <VersionAllocation key={v.number} strategyId={strategyId} version={v} />
      ))}
    </>
  );
}

function VersionAllocation({
  strategyId,
  version: v,
}: {
  strategyId: number;
  version: ReportVersion;
}) {
  const path = `/strategies/${strategyId}/versions/${v.number}/allocation`;
  const [view, setView] = useState<AllocationView | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const load = useCallback(() => api<AllocationView>(path), [path]);
  useEffect(() => {
    let live = true;
    load().then(
      (a) => live && setView(a),
      (e) => live && setMessage(errorText(e, "Could not load the allocation.")),
    );
    return () => {
      live = false;
    };
  }, [load]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const element = event.currentTarget;
    const form = new FormData(element);
    const amount = parseAllocation(String(form.get("amount") ?? ""));
    const note = String(form.get("note") ?? "").trim();
    const password = String(form.get("password") ?? "");
    const totp = parseTotp(String(form.get("totp_code") ?? ""));
    // The credentials are sent once and never kept.
    (element.elements.namedItem("password") as HTMLInputElement).value = "";
    (element.elements.namedItem("totp_code") as HTMLInputElement).value = "";
    if (amount === null) return setMessage("Amount: 0 or more, at most 8 decimals.");
    if (!note) return setMessage("Add a note.");
    if (!password || totp === null) {
      return setMessage("Enter your password and a fresh 6-digit code.");
    }
    try {
      const updated = await api<AllocationView>(path, {
        method: "POST",
        body: JSON.stringify({ amount, note, password, totp_code: totp }),
      });
      setView(updated);
      setMessage("Allocation recorded.");
      element.reset();
    } catch (e) {
      setMessage(errorText(e, "The allocation was not recorded."));
    }
  }

  const current = view?.current ?? null;
  return (
    <article style={box}>
      <h3 style={{ marginTop: 0 }}>Version {v.number}</h3>
      {view && (
        <p>
          {allocationLine(current ? `${current.amount} ${current.quote_currency}` : null, view.capital)}
          {view.capital_unavailable && ` Capital unavailable: ${view.capital_unavailable}.`}
        </p>
      )}
      {view && view.history.length > 1 && (
        <details>
          <summary>Every change ({view.history.length})</summary>
          <ul>
            {view.history.map((a) => (
              <li key={a.id}>
                {a.created_at}: {a.amount} {a.quote_currency} by {a.by} ({a.note})
              </li>
            ))}
          </ul>
        </details>
      )}
      <form onSubmit={submit} style={{ display: "grid", gap: "0.3rem", maxWidth: 420 }}>
        <input name="amount" placeholder="Amount, e.g. 2500" inputMode="decimal" required />
        <input name="note" placeholder="Note" maxLength={2000} required />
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
        <button type="submit">Set allocation</button>
      </form>
      {message && <p role="status">{message}</p>}
    </article>
  );
}
