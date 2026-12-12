// Run with: node --test lib/   (Node 22 strips the TypeScript types itself.)
import assert from "node:assert/strict";
import { test } from "node:test";

import { apiPath, downstreamHeaders, originAllowed, upstreamHeaders } from "./proxy.ts";

test("only allowlisted API areas are reachable", () => {
  assert.equal(apiPath(["knowledge", "sources"]), "/knowledge/sources");
  assert.equal(apiPath(["auth", "login"]), "/auth/login");
  assert.equal(apiPath(["knowledge", "claims", "7", "reviews"]), "/knowledge/claims/7/reviews");
  assert.equal(apiPath(["strategies", "3", "report.md"]), "/strategies/3/report.md");
  assert.equal(apiPath(["strategy-drafts"]), "/strategy-drafts");
  assert.equal(apiPath(["risk", "kill-switch", "engage"]), "/risk/kill-switch/engage");
  assert.equal(apiPath(["execution", "pnl"]), "/execution/pnl");
  assert.equal(apiPath(["monitoring", "health"]), "/monitoring/health");
  for (const bad of [[], ["health", "ready"], ["market_data", "candles"], ["knowledge", ".."],
    ["knowledge", "."], ["knowledge", ""], ["knowledge", "a/../../x"], ["knowledge", "a\\b"],
    ["knowledge", "a?b"], ["Knowledge"]]) {
    assert.equal(apiPath(bad), null, JSON.stringify(bad));
  }
});

test("upstream gets the session cookie and CSRF header, never other credentials", () => {
  const out = upstreamHeaders(new Headers({
    cookie: "theme=dark; __Host-session=abc.def; other=1",
    authorization: "Bearer tpa_should_not_pass",
    "x-csrf-token": "csrf",
    "content-type": "application/json",
    "x-forwarded-host": "evil.example",
  }));
  assert.equal(out.get("cookie"), "__Host-session=abc.def");
  assert.equal(out.get("authorization"), null);
  assert.equal(out.get("x-forwarded-host"), null);
  assert.equal(out.get("x-csrf-token"), "csrf");
  assert.equal(upstreamHeaders(new Headers({ cookie: "x=1" })).get("cookie"), null);
});

test("downstream keeps only the session cookie and is never cached", () => {
  const upstream = new Headers({
    "content-type": "text/markdown; charset=utf-8",
    "content-disposition": 'attachment; filename="strategy-1-report.md"',
    server: "uvicorn",
  });
  upstream.append("set-cookie", "__Host-session=t; Path=/; Secure; HttpOnly; SameSite=strict");
  upstream.append("set-cookie", "tracking=1; Path=/");
  const out = downstreamHeaders(upstream);
  assert.deepEqual(out.getSetCookie(), [
    "__Host-session=t; Path=/; Secure; HttpOnly; SameSite=strict",
  ]);
  assert.equal(out.get("server"), null);
  assert.equal(out.get("content-disposition"), 'attachment; filename="strategy-1-report.md"');
  assert.equal(out.get("cache-control"), "no-store");
});

test("state-changing requests need a same-origin Origin header", () => {
  assert.ok(originAllowed("GET", null, "localhost:3000"));
  assert.ok(originAllowed("POST", "http://localhost:3000", "localhost:3000"));
  assert.ok(!originAllowed("POST", null, "localhost:3000"));
  assert.ok(!originAllowed("POST", "https://evil.example", "localhost:3000"));
  assert.ok(!originAllowed("DELETE", "null", "localhost:3000"));
});
