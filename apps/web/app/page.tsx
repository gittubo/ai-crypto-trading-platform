// System status page. Server-rendered: the browser talks only to this app, never to
// the API directly and never to an exchange.

export const dynamic = "force-dynamic";

type Safety = {
  trading_mode: string;
  live_trading_supported: boolean;
  live_trading_permitted: boolean;
};

type Readiness = {
  status: "ready" | "not_ready";
  dependencies: { name: string; status: "ok" | "unavailable"; detail: string | null }[];
  safety: Safety;
};

async function fetchReadiness(): Promise<Readiness | null> {
  const base = process.env.API_BASE_URL ?? "http://localhost:8000";
  try {
    const res = await fetch(`${base}/health/ready`, {
      cache: "no-store",
      signal: AbortSignal.timeout(3000),
    });
    // 503 still carries a valid body describing which dependency is down.
    if (!res.ok && res.status !== 503) return null;
    const body: unknown = await res.json();
    return isReadiness(body) ? body : null;
  } catch {
    return null;
  }
}

// Any reply that is not a well-formed readiness body is treated as "unknown",
// never rendered as if it reported a safety state.
function isReadiness(value: unknown): value is Readiness {
  if (typeof value !== "object" || value === null) return false;
  const v = value as Record<string, unknown>;
  const safety = v.safety as Record<string, unknown> | undefined;
  return (
    (v.status === "ready" || v.status === "not_ready") &&
    Array.isArray(v.dependencies) &&
    typeof safety === "object" &&
    safety !== null &&
    typeof safety.trading_mode === "string" &&
    typeof safety.live_trading_permitted === "boolean"
  );
}

export default async function StatusPage() {
  const readiness = await fetchReadiness();

  return (
    <main>
      <h1>Trading Platform</h1>
      <p>Milestone 0 foundation. Research and paper trading only.</p>

      <h2>Safety</h2>
      {readiness ? (
        <ul>
          <li>
            Trading mode: <strong>{readiness.safety.trading_mode}</strong>
          </li>
          <li>
            Live trading:{" "}
            <strong>{readiness.safety.live_trading_permitted ? "PERMITTED" : "disabled"}</strong>
          </li>
        </ul>
      ) : (
        <p>
          <strong>API unreachable.</strong> Safety state unknown. Nothing can trade.
        </p>
      )}

      <h2>System</h2>
      {readiness ? (
        <ul>
          <li>
            API: <strong>{readiness.status}</strong>
          </li>
          {readiness.dependencies.map((d) => (
            <li key={d.name}>
              {d.name}: <strong>{d.status}</strong>
              {d.detail ? ` (${d.detail})` : null}
            </li>
          ))}
        </ul>
      ) : (
        <p>API: unreachable</p>
      )}
    </main>
  );
}
