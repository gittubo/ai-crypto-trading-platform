// Browser-side calls to the same-origin proxy. The CSRF token is held in memory only and
// re-read from /api/auth/session on each page load; nothing is written to storage.

export type Session = { principal: string; kind: string; csrf_token: string | null };

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

let csrfToken: string | null = null;

export function setCsrf(token: string | null): void {
  csrfToken = token;
}

export async function getSession(): Promise<Session | null> {
  const res = await fetch("/api/auth/session", { cache: "no-store" });
  if (res.status === 401) return null;
  if (!res.ok) throw new ApiError(res.status, "could not read the session");
  const session = (await res.json()) as Session;
  setCsrf(session.csrf_token);
  return session;
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  const method = (init.method ?? "GET").toUpperCase();
  if (method !== "GET" && csrfToken) headers.set("X-CSRF-Token", csrfToken);
  if (typeof init.body === "string") headers.set("Content-Type", "application/json");
  const res = await fetch(`/api${path}`, { ...init, headers, cache: "no-store" });
  if (!res.ok) throw new ApiError(res.status, await errorDetail(res));
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

async function errorDetail(res: Response): Promise<string> {
  try {
    const body = (await res.json()) as { detail?: unknown };
    if (typeof body.detail === "string") return body.detail;
    if (Array.isArray(body.detail)) return "invalid input";
  } catch {
    // not JSON
  }
  return `request failed (${res.status})`;
}
