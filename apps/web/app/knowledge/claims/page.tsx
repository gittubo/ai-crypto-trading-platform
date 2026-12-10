"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { type FormEvent, Suspense, useCallback, useEffect, useState } from "react";

import { ApiError, api, getSession } from "@/lib/client";
import { CLAIM_KINDS, type Claim } from "@/lib/types";

const FILTERS = ["unreviewed", "accepted", "corrected", "rejected", "all"] as const;

export default function ClaimsPage() {
  return (
    <Suspense>
      <Claims />
    </Suspense>
  );
}

function Claims() {
  const sourceId = useSearchParams().get("source_id");
  const [filter, setFilter] = useState<(typeof FILTERS)[number]>("unreviewed");
  const [view, setView] = useState<{ signedIn: boolean; claims: Claim[] } | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const signedIn = view?.signedIn ?? null;
  const claims = view?.claims ?? null;

  const fetchClaims = useCallback(async () => {
    if ((await getSession()) === null) return { signedIn: false, claims: [] };
    const params = new URLSearchParams({ limit: "500" });
    if (sourceId && /^\d+$/.test(sourceId)) params.set("source_id", sourceId);
    if (filter !== "all") params.set("review_status", filter);
    return { signedIn: true, claims: await api<Claim[]>(`/knowledge/claims?${params}`) };
  }, [sourceId, filter]);

  useEffect(() => {
    let live = true;
    fetchClaims().then(
      (v) => live && setView(v),
      () => live && setMessage("Could not load claims."),
    );
    return () => {
      live = false;
    };
  }, [fetchClaims]);

  const load = async () => setView(await fetchClaims());

  async function review(claim: Claim, body: Record<string, string>) {
    try {
      await api(`/knowledge/claims/${claim.id}/reviews`, {
        method: "POST",
        body: JSON.stringify(body),
      });
      setMessage(null);
      await load();
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : "Review failed.");
    }
  }

  if (signedIn === false) {
    return (
      <main>
        <h1>Claims</h1>
        <p>
          <Link href="/login">Sign in</Link> to review claims.
        </p>
      </main>
    );
  }

  return (
    <main>
      <h1>Claims</h1>
      <p>
        AI-proposed and unverified until you review them. Each quote was checked to appear
        word for word in the cited passage; whether the statement is a fair reading of it is
        for you to judge.
      </p>
      <p>
        Show:{" "}
        {FILTERS.map((f) => (
          <button key={f} type="button" disabled={f === filter} onClick={() => setFilter(f)}>
            {f}
          </button>
        ))}
        {sourceId && (
          <>
            {" "}
            · source {sourceId} · <Link href="/knowledge/claims">all sources</Link>
          </>
        )}
      </p>
      {message && <p role="alert">{message}</p>}
      {claims === null ? (
        <p>Loading…</p>
      ) : claims.length === 0 ? (
        <p>No claims here.</p>
      ) : (
        claims.map((c) => <ClaimCard key={c.id} claim={c} onReview={(b) => review(c, b)} />)
      )}
    </main>
  );
}

function ClaimCard({
  claim,
  onReview,
}: {
  claim: Claim;
  onReview: (body: Record<string, string>) => Promise<void>;
}) {
  const [editing, setEditing] = useState(false);
  const corrected = claim.corrected_statement !== null || claim.corrected_kind !== null;

  async function submitCorrection(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const body: Record<string, string> = { action: "correct" };
    const statement = String(form.get("statement") ?? "").trim();
    const kind = String(form.get("kind") ?? "");
    const note = String(form.get("note") ?? "").trim();
    if (statement && statement !== (claim.corrected_statement ?? claim.statement)) body.statement = statement;
    if (kind && kind !== (claim.corrected_kind ?? claim.kind)) body.kind = kind;
    if (note) body.note = note;
    await onReview(body);
    setEditing(false);
  }

  const where = [
    claim.page_start !== null ? `page ${claim.page_start}` : null,
    `lines ${claim.line_start}–${claim.line_end}`,
  ]
    .filter(Boolean)
    .join(", ");

  return (
    <article style={{ border: "1px solid #ccc", padding: "0.75rem", marginBottom: "0.75rem" }}>
      <p style={{ margin: 0 }}>
        <strong>{claim.corrected_kind ?? claim.kind}</strong> · {claim.review_status} · source{" "}
        {claim.source_id}, {where}
      </p>
      <p>{claim.corrected_statement ?? claim.statement}</p>
      {corrected && (
        <p>
          <small>
            AI original ({claim.kind}): {claim.statement}
          </small>
        </p>
      )}
      <blockquote style={{ borderLeft: "3px solid #999", margin: 0, paddingLeft: "0.75rem" }}>
        “{claim.quote}”
      </blockquote>
      {(claim.instruments.length > 0 || claim.timeframes.length > 0) && (
        <p>
          <small>
            {claim.instruments.join(", ")} {claim.timeframes.join(", ")}
          </small>
        </p>
      )}
      <p>
        <small>
          Model {claim.served_model ?? "unknown"}, prompt {claim.prompt_version}
        </small>
      </p>
      {editing ? (
        <form onSubmit={submitCorrection} style={{ display: "grid", gap: "0.5rem" }}>
          <textarea
            name="statement"
            defaultValue={claim.corrected_statement ?? claim.statement}
            rows={3}
            maxLength={1000}
          />
          <select name="kind" defaultValue={claim.corrected_kind ?? claim.kind}>
            {CLAIM_KINDS.map((k) => (
              <option key={k} value={k}>
                {k}
              </option>
            ))}
          </select>
          <input name="note" placeholder="Note (optional)" maxLength={2000} />
          <span>
            <button type="submit">Save correction</button>{" "}
            <button type="button" onClick={() => setEditing(false)}>
              Cancel
            </button>
          </span>
        </form>
      ) : (
        <p style={{ display: "flex", gap: "0.5rem" }}>
          <button type="button" onClick={() => onReview({ action: "accept" })}>
            Accept
          </button>
          <button type="button" onClick={() => onReview({ action: "reject" })}>
            Reject
          </button>
          <button type="button" onClick={() => setEditing(true)}>
            Correct…
          </button>
        </p>
      )}
    </article>
  );
}
