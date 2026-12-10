import { type NextRequest, NextResponse } from "next/server";

import { buildCsp, newNonce } from "./lib/csp";

// Next.js request proxy (file convention): a fresh CSP nonce for every page request.
// Next reads the nonce from the request's CSP header and puts it on its own scripts.
export function proxy(request: NextRequest) {
  const csp = buildCsp(newNonce(), process.env.NODE_ENV === "development");
  const requestHeaders = new Headers(request.headers);
  requestHeaders.set("Content-Security-Policy", csp);
  const response = NextResponse.next({ request: { headers: requestHeaders } });
  response.headers.set("Content-Security-Policy", csp);
  return response;
}

export const config = {
  matcher: [
    {
      // Pages only: /api responses are JSON from the API proxy, static assets need none.
      source: "/((?!api|_next/static|_next/image|favicon.ico).*)",
      missing: [
        { type: "header", key: "next-router-prefetch" },
        { type: "header", key: "purpose", value: "prefetch" },
      ],
    },
  ],
};
