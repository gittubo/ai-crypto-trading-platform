// Pure rules for the same-origin API proxy (app/api/[...path]/route.ts). The browser only
// ever talks to this app; these functions decide what may pass through to the API.

export const SESSION_COOKIE = "__Host-session";

// Only these API areas are reachable from the browser. Market data, health internals and
// anything added later stay unreachable until listed here on purpose.
const ALLOWED_ROOTS = new Set([
  "auth",
  "execution",
  "knowledge",
  "monitoring",
  "risk",
  "strategies",
  "strategy-drafts",
]);

const REQUEST_HEADERS = ["accept", "content-type", "content-length", "x-csrf-token", "user-agent"];
// content-disposition lets a report export download as a file.
const RESPONSE_HEADERS = [
  "content-type",
  "content-disposition",
  "retry-after",
  "x-request-id",
];

/** The API path for the given route segments, or null if it must not be proxied. */
export function apiPath(segments: readonly string[]): string | null {
  if (segments.length === 0 || !ALLOWED_ROOTS.has(segments[0] ?? "")) return null;
  for (const s of segments) {
    if (s === "" || s === "." || s === ".." || /[/\\?#]/.test(s)) return null;
  }
  return "/" + segments.map(encodeURIComponent).join("/");
}

/** Headers sent upstream: a short allowlist, plus only the session cookie. Never an
 *  Authorization header: agent tokens are for programs, not for the browser. */
export function upstreamHeaders(incoming: Headers): Headers {
  const out = new Headers();
  for (const name of REQUEST_HEADERS) {
    const value = incoming.get(name);
    if (value !== null) out.set(name, value);
  }
  const session = readCookie(incoming.get("cookie"), SESSION_COOKIE);
  if (session !== null) out.set("cookie", `${SESSION_COOKIE}=${session}`);
  return out;
}

/** Headers returned to the browser: content metadata and the session cookie only. */
export function downstreamHeaders(upstream: Headers): Headers {
  const out = new Headers();
  for (const name of RESPONSE_HEADERS) {
    const value = upstream.get(name);
    if (value !== null) out.set(name, value);
  }
  for (const cookie of upstream.getSetCookie()) {
    if (cookie.startsWith(`${SESSION_COOKIE}=`)) out.append("set-cookie", cookie);
  }
  out.set("cache-control", "no-store");
  return out;
}

/** State-changing requests must come from this app's own pages (defence in depth: the
 *  API also requires the CSRF token, and the cookie is SameSite=Strict). */
export function originAllowed(method: string, origin: string | null, host: string | null): boolean {
  if (method === "GET" || method === "HEAD") return true;
  if (origin === null || host === null) return false;
  try {
    return new URL(origin).host === host;
  } catch {
    return false;
  }
}

function readCookie(header: string | null, name: string): string | null {
  if (header === null) return null;
  for (const part of header.split(";")) {
    const eq = part.indexOf("=");
    if (eq > 0 && part.slice(0, eq).trim() === name) return part.slice(eq + 1).trim();
  }
  return null;
}
