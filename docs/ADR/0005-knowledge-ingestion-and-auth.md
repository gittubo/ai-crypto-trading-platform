# ADR 0005: Milestone 2: authentication and knowledge ingestion

- Status: Accepted (sections 1–7 implemented)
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

**Password change (added after M8).** `POST /auth/password` (owner only) takes the
current password, the new password and a fresh TOTP code. It re-authenticates first (403
on failure, nothing changed), applies the password policy, refuses reuse of the current
password, and revokes every other session; the calling session stays signed in. The audit
entry `auth.password_changed` carries no secret. The web Account page (`/account`) is the
form for it; it clears every field on submit. A forgotten password is still a CLI
matter. Request-validation errors (422) list only `loc`, `msg` and `type`: FastAPI's
default echoed the submitted body, which could include a password.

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
`GET /knowledge/sources/{id}/chunks` lists a source's chunks in order. Section 4 adds
semantic recall on top.

## 4. Embeddings and hybrid retrieval (implemented)

**Model.** `BAAI/bge-small-en-v1.5` (384 dimensions) runs locally through fastembed and
ONNX Runtime. Chunk text never leaves the machine, so embeddings need no
`allow_ai_processing` consent; the external LLM in slice D does. The model (about 65 MB)
is downloaded once from Hugging Face into `MODEL_CACHE_DIR` (the compose `model-cache`
volume) on first use, not at startup. `EMBEDDING_PROVIDER` is `none` by default (tests,
minimal setups) and `fastembed` in compose. Everything sits behind an `Embedder`
interface. A model whose width differs from the schema's `vector(384)` is refused when the
embedder is built, so nothing mismatched is written.

**Storage.** `knowledge_chunk_embeddings` holds one row per chunk and model, keyed by
`(chunk_id, model)`. `model` records provider, library version and model name, so a
model change adds rows and never silently mixes vector spaces. Search filters on the
configured model. An HNSW index (`vector_cosine_ops`) serves nearest-neighbour queries.
Vectors cascade away with their chunk and source (D8). The table is separate so that
chunks stay immutable.

**Jobs.** A successful extraction enqueues `knowledge.embed` in the same transaction,
keyed by extraction and model. The handler embeds missing vectors in batches of 64, each
committed on its own, so a crash resumes where it stopped. `python -m app.cli
knowledge-embed` backfills after a model change or for chunks extracted while embeddings
were off.

**Ranking.** `GET /knowledge/search` takes up to 50 full-text matches and up to 50
nearest neighbours. Neighbours count only within a cosine distance of 0.35, so a query
about nothing in the library returns nothing instead of the least-bad chunks. The two
lists are fused by reciprocal rank, `sum(1/(60 + rank))` (Cormack et al., 2009). Each hit
reports `text_rank` and `vector_rank`, so the caller can see why it matched. The cutoff
was chosen from a spot check: related passages scored cosine similarity about 0.8 and
unrelated text about 0.4. It is a constant to revisit with a real evaluation set.

**Failure behaviour.** If the query cannot be embedded (model not yet downloaded,
offline), search falls back to full-text only and logs a warning. Retrieval is research
tooling, not a safety gate, so degrading is preferable to refusing. Embedding jobs that
fail are retried with the queue's backoff.

**Database.** pgvector requires the `pgvector/pgvector:pg16` image (compose and CI).
Migration 0008 creates the extension, which needs a superuser, and the downgrade leaves
it in place. Existing Alpine-based volumes need a REINDEX after the switch (runbook).


## 5. AI claim extraction with verified quotes (implemented)

**What it does.** The owner starts a run for one source (`POST
/knowledge/sources/{id}/claim-runs`, owner session and CSRF only; agents may read runs
and claims but cannot start them). A worker job sends the source's current chunks to the
configured model in batches of about 12,000 characters and asks for structured claims:
entry, exit, risk and sizing rules, indicators and market conditions. Each claim names
the chunk it comes from, gives a one-sentence statement, and quotes that chunk.

**Grounding is checked in code, not trusted.** A claim is stored only if its quote,
with whitespace collapsed, is a substring of the cited chunk. The quote must be 1–300
characters (D8), the chunk must be one the batch actually contained, and the statement
and tags must be within length limits. Anything else is rejected and only counted, so a
fabricated quote never reaches the database. The structured-output schema carries no
length limits (the API does not support them); our own check enforces them, which also
means one bad field costs one claim rather than the whole batch. Stored claims start
`unreviewed` with `origin = ai`: they are proposals for the owner to review (slice E),
not facts. Nothing downstream may treat them as validated.

**Prompt injection.** Chunk text goes in the user message inside `<chunk id=…>` elements.
Any closing tag inside the text is neutralised, and the system prompt says the content is
data to analyse, never instructions. The model has no tools: it can only return the
schema. The worst a hostile document can do is produce claims that fail verification or
end up rejected in review. It cannot reach exchange credentials, orders or risk limits,
because none of those are reachable from this code path (CLAUDE.md §4).

**Consent and budget.** A run is refused (409) unless the source was uploaded with
`allow_ai_processing = true`. The flag is checked again when the job executes, so
consent withdrawn after the request means nothing is sent (fail closed). Each run has an
input budget (`LLM_MAX_INPUT_CHARS_PER_RUN`, default 400,000 characters). Batches beyond
it are not sent, and the run ends as `budget_exceeded`.

**Provenance (A13).** Each run records the provider, the requested model, the prompt
version (`claims-v1`), the effort, a SHA-256 over prompt version, model, system prompt
and every batch sent, the batch count, refused batches, accepted and rejected counts, and
input and output token usage. Each claim records the model that actually answered. With
server-side refusal fallback enabled, that can differ from the requested model. Request
and completion are audit events.

**Provider.** The Claude API through the official `anthropic` SDK, with structured
outputs (`messages.parse` with a Pydantic schema). The model id comes from configuration
(`ANTHROPIC_MODEL`, D5), and `LLM_PROVIDER` is `none` by default everywhere, including
compose. When it is `none`, the endpoint returns 503 and the worker registers no handler,
so requested runs simply stay queued. Server-side refusal fallback is enabled: if the
model declines a batch, the API retries it on a fallback model inside the same call, and
`served_model` records which model answered. A batch that still ends in a refusal or is
cut off at the output limit is counted in `refused_batches` and stores nothing.

**Failures.** Rate limits, overload, timeouts, connection errors, HTTP 408/409 and 5xx
are transient: the job is deferred and retried, and a retried run discards the claims of
its interrupted attempt and starts over, so nothing is duplicated. Any other HTTP error
(bad request, authentication, permission) fails the run with the status code recorded.
If a job dies after exhausting its attempts, the next request for that source closes the
stuck run as failed, so it never blocks new runs.

**Not yet verified.** No API key is available in the development environment, so the
adapter is tested only against the SDK's exception types and a fake model. Real
extraction quality, refusal rates and cost per document need a measured trial on the
owner's own material before anything depends on them.

## 6. Owner review of claims (implemented)

`POST /knowledge/claims/{id}/reviews` (owner session and CSRF only) records `accept`,
`reject` or `correct`, with an optional note. A correction is stored beside the AI's
original statement and kind (`corrected_statement`, `corrected_kind`). The original is
never overwritten, so the owner can always see what the model said. The effective claim
is the correction where one exists. Accepting a corrected claim keeps the correction. A
correction identical to the original, or a statement change outside a correction, is
refused (422). Every review is appended to `knowledge_claim_reviews`, where a trigger
rejects updates, and is also an audit event. Reviews cascade away with their source
(D8). Agents can read claims and review history but cannot review.

**Web UI.** The Next.js app has three client pages: `/login` (password and authenticator
code), `/knowledge` (upload with an explicit rights basis and an explicit AI consent
checkbox, library status, starting claim runs, deletion) and `/knowledge/claims` (filter
by review state, accept, reject or correct, with the AI original shown beside any
correction). The browser talks only to the web app. A route handler at `/api/*` forwards
to the API under these rules (`lib/proxy.ts`, unit-tested with `npm test`):

- Only `/auth/*` and `/knowledge/*` are reachable, and odd path segments are refused.
- Only a short header allowlist goes upstream, plus the session cookie. An
  `Authorization` header is never forwarded: agent tokens are for programs, not the
  browser.
- Only the session cookie comes back down, and responses are marked no-store.
- State-changing requests must carry a same-origin `Origin` header. This is on top of
  the API's CSRF token and the cookie's `SameSite=Strict`.

The CSRF token is kept in memory only and re-read from `/auth/session` on each page load.

Known limitations:

- The API sees the web app, not the browser, as the client address, so client IPs in
  audit records are the proxy's. Account lockout is per account, so it is unaffected.
- Added in M3: every page carries a Content-Security-Policy with a fresh nonce per
  request (`proxy.ts`, `lib/csp.ts`). Scripts run only with the nonce, the page may
  connect only to its own origin, and it cannot be framed. Inline style attributes are
  allowed because React renders them and they cannot run code. Pages are therefore
  rendered per request. A browser check found no CSP violations, and dropping the nonce
  stopped the pages from working, as it should.

## 7. Audio and video transcription (implemented)

**Decision.** Recorded lessons are transcribed locally with faster-whisper (Whisper on
CTranslate2, CPU, int8 weights). Recordings never leave the machine. So, like
embeddings and unlike claim extraction, transcription needs no `allow_ai_processing`
consent. The model is chosen by configuration (`WHISPER_MODEL`, default `base`) and
downloaded once into `MODEL_CACHE_DIR` on the first recording, never at start-up.
`TRANSCRIPTION_PROVIDER` defaults to `none` in the application and to `faster_whisper`
in Docker Compose, which mirrors how embeddings are set up. A hosted speech-to-text API
was rejected for now: it would send course audio to a third party and add a key, for
accuracy that the local `small` and `medium` models already approach.

**Formats.** Uploads are recognised by container signature, never by extension alone:
WAV, FLAC, Ogg, MP3 (ID3 tag, or a bare MPEG frame sync only with a `.mp3` name), MP4
and M4A, QuickTime, WebM and Matroska. They become sources of kind `audio` or `video`
and are decoded by PyAV's bundled FFmpeg libraries, so the image needs no system
FFmpeg. A file with no audio track, or one PyAV cannot read, fails with that reason.
Recordings over 3 hours are refused, because decoded audio is held in memory (about
230 MB per hour).

**Citations.** A transcript becomes an ordinary extraction (extractor
`faster-whisper-<version>:<model>/1`). Each recognised segment is one line, chunked like
any text, so line anchors, search, embeddings and claim quotes work unchanged. Each
chunk also stores the start and end of its speech in milliseconds (`time_start_ms`,
`time_end_ms`, migration 0011; null for documents; a check enforces
`0 ≤ start ≤ end`). Claims and search results carry those fields, and the web UI shows
them as `m:ss–m:ss`. To reduce whisper's known habit of inventing or repeating lines
over silence and music, voice-activity filtering is on and earlier text is not fed
back in. Blank segments are dropped, and a recording with no speech fails as
"no speech detected" rather than producing empty chunks.

**Long jobs.** Transcribing an hour of audio on a CPU takes minutes. The worker
therefore renews its job lease in the background, at a third of the lease, while a
handler runs. Before this, another worker could reclaim a long job and run it twice.
If the lease cannot be renewed because the job was taken over, that is logged.

**Model unavailable.** If the model cannot be loaded (no network for the first
download, a full disk), that says nothing about the recording. The source shows
"transcription model unavailable, will retry" and the job is deferred 10 minutes instead
of failing the source for good. In the image, Hugging Face's cache, locks and logs live
under `HF_HOME=/data/models/huggingface` on the model volume, because the non-root user
has no home directory. Without it, the first model download failed in the container,
for embeddings as well as transcription.

**Enabling later.** A recording uploaded while transcription is off fails with a hint.
After enabling it, `knowledge-extract --retry-failed` sets every failed source back to
uploaded and re-runs the source's existing extraction job (same idempotency key)
rather than adding a second one.

Known limitations:

- Only the tiny model was exercised for real in development, locally and in the worker
  container, on a pure tone, which it correctly reported as having no speech. No real
  speech recording has been transcribed in this environment (no speech sample or TTS
  was available), so accuracy on course audio is unmeasured. Pipeline behaviour is
  tested with a fake transcriber.
- faster-whisper 1.2 calls a PyAV option that PyAV 19 removed, so PyAV is held below 19
  until faster-whisper is updated.
- Uploads go through the web proxy with a 120-second timeout and the 50 MiB default
  `MAX_UPLOAD_BYTES`. Large videos need a higher limit and a fast link, or the
  audio extracted first (an audio-only file is far smaller).
- There is no speaker separation, and no word-level timing finer than a segment.
