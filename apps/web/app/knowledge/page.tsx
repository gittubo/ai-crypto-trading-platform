"use client";

import Link from "next/link";
import { type FormEvent, useCallback, useEffect, useState } from "react";

import { ApiError, api, getSession } from "@/lib/client";
import { type ClaimRun, RIGHTS_BASES, type Source } from "@/lib/types";

type Library = { signedIn: boolean; sources: Source[]; runs: Record<number, ClaimRun[]> };

async function fetchLibrary(): Promise<Library> {
  if ((await getSession()) === null) return { signedIn: false, sources: [], runs: {} };
  const sources = await api<Source[]>("/knowledge/sources");
  const entries = await Promise.all(
    sources.map(async (s) => [s.id, await api<ClaimRun[]>(`/knowledge/sources/${s.id}/claim-runs`)] as const),
  );
  return { signedIn: true, sources, runs: Object.fromEntries(entries) };
}

export default function SourcesPage() {
  const [library, setLibrary] = useState<Library | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const signedIn = library?.signedIn ?? null;
  const sources = library?.sources ?? [];
  const runs = library?.runs ?? {};

  useEffect(() => {
    let live = true;
    fetchLibrary().then(
      (l) => live && setLibrary(l),
      () => live && setMessage("Could not load sources."),
    );
    return () => {
      live = false;
    };
  }, []);

  const load = useCallback(async () => setLibrary(await fetchLibrary()), []);

  async function upload(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    // Explicit either way: the API refuses an upload that does not state it.
    data.set("allow_ai_processing", data.get("allow_ai_processing") === "on" ? "true" : "false");
    try {
      await api("/knowledge/sources", { method: "POST", body: data });
      form.reset();
      setMessage("Uploaded. Text extraction runs in the background.");
      await load();
    } catch (e) {
      setMessage(e instanceof ApiError ? `Upload refused: ${e.message}` : "Upload failed.");
    }
  }

  async function startRun(source: Source) {
    try {
      await api(`/knowledge/sources/${source.id}/claim-runs`, { method: "POST" });
      setMessage(`Claim extraction queued for “${source.title}”.`);
      await load();
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : "Could not start the run.");
    }
  }

  async function remove(source: Source) {
    if (!window.confirm(`Delete “${source.title}”, its text, claims and reviews?`)) return;
    try {
      await api(`/knowledge/sources/${source.id}`, { method: "DELETE" });
      await load();
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : "Delete failed.");
    }
  }

  if (signedIn === false) {
    return (
      <main>
        <h1>Sources</h1>
        <p>
          <Link href="/login">Sign in</Link> to manage your library.
        </p>
      </main>
    );
  }

  return (
    <main>
      <h1>Sources</h1>
      {message && <p role="status">{message}</p>}

      <h2>Upload</h2>
      <form onSubmit={upload} style={{ display: "grid", gap: "0.5rem", maxWidth: 480 }}>
        <label>
          Title <input name="title" required maxLength={300} />
        </label>
        <label>
          File (PDF, text, audio or video){" "}
          <input
            name="file"
            type="file"
            accept=".pdf,.txt,.md,.wav,.mp3,.m4a,.flac,.ogg,.mp4,.mov,.webm,.mkv,audio/*,video/*"
            required
          />
        </label>
        <label>
          Why I may store this{" "}
          <select name="rights_basis" required defaultValue="">
            <option value="" disabled>
              Choose…
            </option>
            {RIGHTS_BASES.map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </label>
        <label>
          <input name="allow_ai_processing" type="checkbox" /> Allow sending this text to the
          external AI provider for claim extraction
        </label>
        <button type="submit">Upload</button>
      </form>

      <h2>Library</h2>
      {sources.length === 0 ? (
        <p>No sources yet.</p>
      ) : (
        <table cellPadding={6} style={{ borderCollapse: "collapse", width: "100%" }}>
          <thead>
            <tr style={{ textAlign: "left" }}>
              <th>Title</th>
              <th>Status</th>
              <th>AI allowed</th>
              <th>Latest claim run</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {sources.map((s) => {
              const latest = runs[s.id]?.[0];
              const active = latest?.status === "queued" || latest?.status === "running";
              return (
                <tr key={s.id} style={{ borderTop: "1px solid #ddd" }}>
                  <td>
                    {s.title}
                    <br />
                    <small>{s.original_filename}</small>
                  </td>
                  <td>
                    {s.status}
                    {s.status_detail && <small> ({s.status_detail})</small>}
                  </td>
                  <td>{s.allow_ai_processing ? "yes" : "no"}</td>
                  <td>
                    {latest ? (
                      <>
                        {latest.status}: {latest.claims_accepted} kept, {latest.claims_rejected}{" "}
                        rejected
                        {latest.refused_batches > 0 && `, ${latest.refused_batches} refused`}
                        {latest.error && <small> ({latest.error})</small>}
                      </>
                    ) : (
                      "none"
                    )}
                  </td>
                  <td style={{ whiteSpace: "nowrap" }}>
                    <button
                      type="button"
                      disabled={!s.allow_ai_processing || s.status !== "extracted" || active}
                      onClick={() => startRun(s)}
                    >
                      Extract claims
                    </button>{" "}
                    <Link href={`/knowledge/claims?source_id=${s.id}`}>Claims</Link>{" "}
                    <button type="button" onClick={() => remove(s)}>
                      Delete
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </main>
  );
}
