# ADR 0005: Milestone 2: authentication and knowledge ingestion

- Status: Accepted (sections 1–3 implemented; later sections land with their slices)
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

## 2. Knowledge sources and upload (implemented)

**Storage.** Files go to a content-addressed local store, `<root>/<aa>/<bb>/<sha256>` (D8).
A write streams to a temporary file, fsyncs it and renames it into place, so a crash never
leaves a partial file under a valid name. Stored files are read-only (0440). Names are
validated hex digests, so no request can choose a path. File-system calls run in worker
threads. In Docker the store is the `blob-data` volume at `/data/blobs`, shared by the API
and the worker (text extraction, slice C).

**Upload** (`POST /knowledge/sources`, owner only, CSRF-protected). In order:
- authenticate;
- require `Content-Length` (411), and refuse a declared size above the limit (413), before
  the multipart body is parsed;
- parse with at most one file, ten fields and 16 KiB per field;
- stream the file into the store, hashing and counting as it goes. Passing
  `MAX_UPLOAD_BYTES` (default 50 MiB) stops the stream (413).

Types are decided by content, not by the client's `Content-Type`. A PDF must start with
`%PDF-`. `.txt` and `.md` must be valid UTF-8 without NUL bytes. Anything else is refused
(415), and an empty file gets 422. A refused or empty upload leaves no file behind.
Filenames are kept for display only, stripped of path parts and control or bidi characters.
Audio and video arrive with transcription (slice F).

**Rights and AI permission.** Each source records `rights_basis`, the owner's attestation
of why they may hold it: `own_work`, `licensed_personal_use`, `public_domain`,
`open_license` or `permission_granted`. It also records optional author, origin and a
note. `allow_ai_processing` has no default: the form must say `true` or `false`, so nothing
reaches an LLM by omission. Slice D refuses AI extraction for sources where it is false.
This is how CLAUDE.md rule 11 is applied: provenance and permission are stored, and the
owner, not the system, attests to rights.

**Duplicates.** The same bytes uploaded twice return the existing source (200,
`duplicate: true`). They do not create a second row.

**Access.** Listing and reading need the `knowledge:read` scope, so a research agent can
read. Upload and delete are owner-only, whatever scopes an agent holds. Uploads and
deletions write audit events.

**Deletion** removes the row, commits, then removes the file. A crash in between leaves an
orphan file. That is harmless and can be reclaimed, and it never leaves a row pointing at
a missing file.

**Backup.** The database holds only hashes, so the store is backed up separately
(`scripts/blob-backup.sh`, which first runs `scripts/blob-verify.sh`). See the runbook.

## 3. Text extraction, chunks and full-text retrieval (implemented)

**Flow.** An upload enqueues a `knowledge.extract` job in the same transaction as its
source row. The job queue is the M1 Postgres queue, and the compose `worker` runs it. The
source moves `uploaded → extracting → extracted`, or to `failed` with a reason.
`python -m app.cli knowledge-extract` enqueues any source still at `uploaded`.

**Extractors.** PDFs use `pypdf` (text layer only), and `.txt`/`.md` are decoded as UTF-8.
Text is normalised to NFC with `\n` line endings and no NULs or trailing spaces. Limits:
3000 pages and 20 M characters. The following end in `failed` once, and are not retried:
- an encrypted PDF;
- a corrupt file;
- a file with no text layer (a scanned PDF; OCR is not supported);
- a missing stored file.

Unexpected errors are retried with the queue's backoff.

**Chunks** are the citation unit. They hold whole lines, close at a paragraph break after
about 1200 characters, are never longer than 2000, never overlap, and never span a page.
Each stores its page, first and last line (1-based, within the page for PDFs) and
character offsets, with `full_text[char_start:char_end] == text`. Tests check this
invariant on random input. Chunks are immutable (an update trigger) so that a citation
keeps its meaning. A new extractor version writes a new `knowledge_extractions` row, and
retrieval reads only the newest one. Deleting a source cascades to its extractions and
chunks (D8).

**Retrieval.** `GET /knowledge/search?q=` (scope `knowledge:read`) uses Postgres
full-text search: a stored English `tsvector` with a GIN index, `websearch_to_tsquery`
and `ts_rank_cd`. It returns chunks with their source title and citation anchors.
`GET /knowledge/sources/{id}/chunks` lists a source's chunks in order. Vector embeddings
(pgvector) add semantic recall in the next slice. Full-text search stays as the exact-term
half of a hybrid ranking.

