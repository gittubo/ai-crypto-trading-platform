// Same-origin proxy to the API. The browser never calls the API directly: this keeps the
// session cookie first-party, lets the API stay unexposed, and limits what is reachable.
import type { NextRequest } from "next/server";

import { apiPath, downstreamHeaders, originAllowed, upstreamHeaders } from "@/lib/proxy";

export const dynamic = "force-dynamic";

const API_BASE_URL = process.env.API_BASE_URL ?? "http://localhost:8000";
const UPSTREAM_TIMEOUT_MS = 120_000; // uploads of up to MAX_UPLOAD_BYTES

type Context = { params: Promise<{ path: string[] }> };

async function proxy(request: NextRequest, context: Context): Promise<Response> {
  const path = apiPath((await context.params).path);
  if (path === null) return Response.json({ detail: "not found" }, { status: 404 });
  if (!originAllowed(request.method, request.headers.get("origin"), request.headers.get("host"))) {
    return Response.json({ detail: "cross-origin request refused" }, { status: 403 });
  }
  const hasBody = request.method !== "GET" && request.method !== "HEAD";
  let upstream: Response;
  try {
    upstream = await fetch(`${API_BASE_URL}${path}${request.nextUrl.search}`, {
      method: request.method,
      headers: upstreamHeaders(request.headers),
      body: hasBody ? request.body : undefined,
      // Required by Node's fetch to stream a request body.
      ...(hasBody ? { duplex: "half" } : {}),
      redirect: "manual",
      cache: "no-store",
      signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
    } as RequestInit);
  } catch {
    return Response.json({ detail: "API unreachable" }, { status: 502 });
  }
  return new Response(upstream.body, {
    status: upstream.status,
    headers: downstreamHeaders(upstream.headers),
  });
}

export const GET = proxy;
export const POST = proxy;
export const DELETE = proxy;
