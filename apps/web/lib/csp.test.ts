import assert from "node:assert/strict";
import { test } from "node:test";

import { buildCsp, newNonce } from "./csp.ts";

test("scripts need the nonce; no inline scripts or eval in production", () => {
  const csp = buildCsp("abc123", false);
  const script = csp.split("; ").find((d) => d.startsWith("script-src "));
  assert.equal(script, "script-src 'self' 'nonce-abc123' 'strict-dynamic'");
  assert.ok(!csp.includes("unsafe-eval"));
  assert.ok(!/script-src[^;]*unsafe-inline/.test(csp));
  for (const d of ["object-src 'none'", "frame-ancestors 'none'", "base-uri 'self'", "connect-src 'self'"]) {
    assert.ok(csp.includes(d), d);
  }
});

test("development adds unsafe-eval for React's debugging only", () => {
  assert.ok(buildCsp("n", true).includes("'unsafe-eval'"));
});

test("nonces are unique and long enough", () => {
  const seen = new Set(Array.from({ length: 100 }, newNonce));
  assert.equal(seen.size, 100);
  assert.equal(Buffer.from(newNonce(), "base64").length, 16);
});
