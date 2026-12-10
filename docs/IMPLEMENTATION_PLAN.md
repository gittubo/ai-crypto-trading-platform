# Implementation plan

Status as of 2026-12-10: **Milestone 0 complete**, not yet reviewed by the owner. Nothing
beyond M0 is implemented.

This document records (1) gaps and risks found while reviewing the blueprint, (2) the
milestone plan with additions those gaps require, and (3) decisions the owner must make.
The blueprint remains the source of truth; this plan only refines its sequencing.

---

## 1. Architectural problems and missing requirements

Ordered by how early they bite.

| # | Finding | Why it matters | Proposed resolution | When |
|---|---|---|---|---|
| A1 | **No milestone delivers authentication**, although §10 requires MFA/RBAC and M2 adds uploads | The first write endpoint would ship unauthenticated | Owner login (session cookie, TOTP or passkey) and RBAC land **before the first non-health endpoint** | M1 (end) / M2 at the latest |
| A2 | **Agents vs humans are not distinguished as principals.** "Agents cannot edit risk policy" is only enforceable if agents have their own identity | Without it, an agent calling the API with the owner's token *is* the owner | Separate principal types (`owner`, `agent`, `system`); policy and promotion endpoints accept `owner` only, with re-auth | M2 (with auth), enforced in M6/M8 |
| A3 | **Exchange secrets and LLM code would share one process** in a pure monolith | Blueprint §8.1: "no model access to exchange secrets". Same memory and env make this convention, not isolation | Execution runs as a **separate worker process/container** that alone receives exchange keys; the API and LLM workers never get them | Design in M7, mandatory before M9 |
| A4 | **The kill switch must work when the app is unhealthy** | A kill switch implemented as an API endpoint fails exactly when it is needed | Kill state in Postgres, checked by the executor before every order; plus an exchange-side runbook (revoke the key) as an independent backstop | M6 |
| A5 | **"Risk service outage blocks orders" is ambiguous inside a monolith** | In-process risk cannot be "down" independently | Define outage as: risk policy not loadable or invalid, stale portfolio state, or DB unavailable. Each fails closed with a test | M6 |
| A6 | **Point-in-time instrument metadata is missing** (tick size, min notional and fees change over time) | Backtests using today's rules on past data are subtly wrong | Version `market_instruments` rules with validity intervals | M1 |
| A7 | **Dataset immutability for reproducibility.** Backtests over mutable tables cannot be re-run identically | Blueprint §11 reproducibility | Content-hashed dataset snapshots (manifest of candle ranges plus a hash) referenced by every experiment run | M1 (snapshot) / M4 (use) |
| A8 | **Incomplete-candle and close-time conventions** are unspecified | The commonest source of look-ahead bias | Store `open_time`/`close_time`; signal code may only see candles with `close_time <= decision_time`; property test | M1 / M4 |
| A9 | **Paper fill realism vs data availability.** Realistic paper fills need order-book or spread data, but order books are "where provider quality supports" | Over-optimistic paper results could promote a strategy to live | Conservative default fill model (cross the spread plus slippage buffer, no fills at touch for limit orders without trade-through) | M4 / M7 |
| A10 | **Durable job store not chosen.** Redis must not be the only record | Lost jobs mean silent data gaps | Jobs recorded in Postgres (status, attempts, idempotency key); the queue is only a trigger | M1 |
| A11 | **Clock-skew checks** are in CLAUDE.md §9 but on no milestone | Stale-data and timestamp logic depend on a correct clock | Compare against exchange server time at startup and periodically; fail closed past a threshold | M1 |
| A12 | **No alerting channel defined** | Circuit breakers that nobody hears about are half a control | Choose a channel (e.g. email, Telegram, ntfy); alerts are durable records first, notifications second | M7 |
| A13 | **LLM reproducibility and cost** are not specified | Extraction results must be re-derivable and budgeted | Record provider, model ID, prompt version and input hash for every LLM output; per-job token budget | M2 |
| A14 | **Backups before paper trading.** The blueprint requires them only before live | Research history, experiment ledgers and the audit trail are themselves valuable | Nightly `pg_dump` plus a tested restore from M1 onward | M1 |
| A15 | **Retention/licensing of uploaded media** is open (§15.5) | Storing copyrighted transcripts has legal implications | Decide before M2 ships uploads | Before M2 |

## 2. Milestone plan

Each milestone ends with: acceptance tests green in CI, a written report, and owner sign-off
before the next one starts. Items marked **(+)** were added in response to §1.

### M0: Foundation and safety baseline ✅ (this change)
Repository layout, FastAPI skeleton, validated config, structured redacted logging, request
IDs, liveness vs readiness checks, Postgres plus Alembic with an append-only `audit_events`
table, Next.js status page, Docker Compose, CI (lint, types, tests with Postgres, dependency
audit, secret scan). Live trading rejected at startup and at the order gate, proven by tests.

### M1: Market data foundation
- `market_data` package: provider interface; one **public-data** adapter (no keys) for the
  venue chosen in decision D1.
- Tables: `market_instruments` (versioned rules **(+A6)**), `market_candles` (unique on
  instrument, interval, open_time; event and ingestion timestamps), `ingestion_jobs`
  **(+A10)**, `data_quality_reports`.
- Historical BTC/ETH backfill for 5m, 15m, 1h, 4h and 1d; incremental polling updater.
- Validation: gaps, duplicates, OHLC sanity, outliers, staleness; clock-skew check **(+A11)**.
- Dataset snapshot manifests **(+A7)**. Redis and the worker framework introduced here.
- Backups plus a tested restore runbook **(+A14)**. Owner authentication **(+A1)** if any
  endpoint beyond health is added.
- Acceptance: re-ingestion idempotent; symbol/timestamp mapping tested; stale data produces a
  `blocked` status consumable by later signal code; snapshot re-materialises byte-identically.

### M2: Knowledge ingestion
Auth plus principals **(+A1, A2)**, upload pipeline (PDF/text first, audio/video
transcription second), provenance, permission metadata, chunking, pgvector retrieval,
schema-validated extraction with LLM provenance **(+A13)**, review/correction UI.
Retention policy decided first **(+A15)**.

### M3: Strategy registry and specification
`packages/strategy-spec` (DSL plus JSON Schema), immutable versions, lifecycle state machine
with an audited transition table, hypothesis and evidence records, an experiment ledger that
counts every trial. Import-linter contracts for domain boundaries.

### M4: Backtesting and validation
Event-driven engine over dataset snapshots, a conservative cost and fill model **(+A9)**,
chronological splits, walk-forward, baselines (no-trade, buy-and-hold), metric suite,
look-ahead property tests **(+A8)**, regression fixtures.

### M5: Market analysis and trade intents
`packages/contracts` with the versioned `TradeIntent` and `NO_TRADE` schema, snapshot service,
signal evaluation, LLM explanations. Architecture test: the model layer has no import path to
execution.

### M6: Risk gateway
Versioned risk policy (owner-only, re-auth), sizing from trusted state using `Decimal`,
pre-trade checks, circuit breakers, kill switch stored in the DB **(+A4)**, outage
semantics defined and tested **(+A5)**, property tests for rounding and limits.

### M7: Paper execution and reconciliation
Paper adapter behind the same interface as live adapters, order state machine, idempotent
client order IDs, partial fills, reconciliation, PnL attribution, alerting channel
**(+A12)**, execution worker process isolation **(+A3)**. The live adapter is not written.

### M8: Monitoring and research loop
Health and drift monitors, auto-pause on predefined conditions, research tasks that create
new versions only, version comparison.

### M9: Live spot pilot (separate readiness review)
Only after D1, D6 and D9 are decided and M0–M8 are signed off. Flipping
`LIVE_TRADING_SUPPORTED` is part of this milestone's reviewed change, together with the
multi-condition gate described in ADR 0002.

### M10–M11
As in the blueprint. Futures stays research/paper-only until its own review.

## 3. Decisions needed from the owner

None of these block M0. The ones that block M1 are marked.

| # | Decision | Blocks | Notes / recommendation |
|---|---|---|---|
| D1 | Initial exchange and data provider, given **your jurisdiction** | **M1** | M1 needs public market data only, so no account is required yet. Tell me your country of residence and I'll list candidates to verify. I will not assume availability. |
| D2 | Historical depth for BTC/ETH | **M1** | Suggest 2019-01-01 onward for 1h/4h/1d; shorter for 5m/15m, depending on provider limits |
| D3 | Worker framework | M1 | Recommend Arq (asyncio, Redis), with Postgres as the durable job record |
| D4 | Hosting/production region | M7 | Local-only is fine until paper trading runs continuously |
| D5 | LLM and transcription providers | M2 | Provider abstraction either way; affects cost and data-handling terms |
| D6 | Initial risk limits and capital budget | M6 | Must come from you; never inferred |
| D7 | Validation thresholds (sample size, drawdown, paper duration) | M4 | Declared before any final evaluation window |
| D8 | Knowledge file storage and retention | M2 | Local disk/MinIO vs S3-compatible; retention period |
| D9 | Live approval model (per-trade human vs policy-based) | M9 | Blueprint default: human-approved |
| D10 | Auth method for the owner | M1/M2 | Recommend passkey (WebAuthn) or password plus TOTP; session cookies, CSRF protection |
| D11 | Alert channel | M7 | Email, Telegram or ntfy |
