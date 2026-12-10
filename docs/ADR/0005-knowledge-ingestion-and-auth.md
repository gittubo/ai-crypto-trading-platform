# ADR 0005: Milestone 2: authentication and knowledge ingestion

- Status: Accepted (section 1 implemented; later sections land with their slices)
- Date: 2026-12-10
- Context: M2 adds the first state-changing endpoints (uploads, corrections). ADR 0003
  D10 requires authentication before any such endpoint, D8 fixes storage and retention,
  and D5 fixes the AI and transcription providers.

## 1. Authentication and principals (implemented)

**Principals.** `principals.kind` is `owner`, `agent` or `system`. A partial unique index
allows exactly one owner (personal-first product; multi-user is a later, reviewed change).
Agents have their own identity, so "agents cannot edit risk policy" is enforceable:
owner-only routes use `require_owner`, and no scope can grant them (finding A2).

**Owner login** is one step: username, password and a 6-digit TOTP code together. A
two-step flow would need a half-authenticated state to protect, for no benefit with one
user.
- Passwords: argon2id (argon2-cffi defaults), length 12–256. The cap bounds hashing cost.
- TOTP: RFC 6238, ±1 step window. The highest accepted step is stored, so a code works
  once. The secret is encrypted with AES-256-GCM under a key derived (HKDF) from
  `APP_SECRET_KEY`; the principal id is associated data, so a ciphertext copied to another
  row does not decrypt.
- Every failure (unknown user, wrong password, wrong or replayed code, locked, disabled)
  returns the same `401 invalid credentials`. Unknown users still cost one argon2
  verification. The real reason goes to `audit_events` only.
- Five consecutive failures lock the account for 15 minutes.

**Sessions.** A 256-bit random token in the `__Host-session` cookie (`Secure`,
`HttpOnly`, `SameSite=Strict`, `Path=/`, no `Domain`). Only its SHA-256 is stored, so a
database leak yields no usable sessions. Sessions end 12 h after login or 2 h after last
use, and logout revokes server-side.

**CSRF.** State-changing requests authenticated by the cookie must send `X-CSRF-Token`,
an HMAC of the session token under a separate derived key. It is recomputable from the
cookie (`GET /auth/session`), so it needs no storage. `SameSite=Strict` is a second layer.
Bearer-token requests need no CSRF token: the token is not ambient.

**Agent tokens.** `tpa_` + 256 random bits; only the SHA-256 is stored. Each token has
explicit scopes (`knowledge:read`, `knowledge:write`, `market_data:read`), always expires
(at most 90 days), and is issued and revoked only through the operator CLI. Its
non-secret prefix identifies it for revocation.

**Fail closed.** Without `APP_SECRET_KEY`, auth endpoints answer 503 and the CLI refuses
to create credentials. Production refuses to start without it, and the `.env.example`
placeholder is rejected everywhere.

**Bootstrap and recovery** are CLI-only, because whoever can run them already has
database access: `create-owner` (password read from the TTY or stdin, never argv; the
TOTP URI is printed once), `reset-owner-mfa` (new secret, all sessions revoked),
`create-agent-token`, `revoke-agent-token`.

**Web access.** The browser talks only to the Next.js origin, which proxies `/api/*` to
the API (slice E). The session cookie is therefore first-party, and the API keeps CORS
credentialed requests disabled.

**Deferred.** Re-authentication for sensitive actions (D10) lands with its first
consumer, the risk policy in M6. Passkeys stay deferred (D10). Per-IP rate limiting is not
needed while the API binds to 127.0.0.1; it is required before any public exposure (M7).
