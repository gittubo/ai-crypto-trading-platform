# ADR 0003: Resolution of the open decisions D1–D11

- Status: Accepted, with D1b and D6 deliberately left to the owner (see below)
- Date: 2026-12-10
- Context: The owner asked for these decisions to be made on their behalf. Each one is
  reversible until the milestone that depends on it starts. Two are not decided here, and
  the reasons are given.

## Summary

| # | Decision | Needed by |
|---|---|---|
| D1a | Research market data: **Coinbase Exchange public candles** (BTC-USD, ETH-USD) | M1 |
| D1b | Trading venue: **not decided**. It depends on the owner's jurisdiction | M7 (paper venue rules) / M9 |
| D2 | History: **2018-01-01 to now**, native 5m/15m/1h/1d; **4h derived from 1h** | M1 |
| D3 | Jobs: **Postgres-backed job queue**; no Redis yet | M1 |
| D4 | Hosting: **local until M6**; **one small VPS with Docker Compose** from M7 | M7 |
| D5 | AI: **Anthropic Claude** behind a provider interface; **local transcription** | M2 |
| D6 | Risk limits and capital: **not decided**. Owner-only by rule | M6 |
| D7 | Validation: **minimum-floor policy** below; strategies may only be stricter | M4 |
| D8 | File storage: **local, content-addressed, behind a storage interface**; retained until the owner deletes | M2 |
| D9 | Live pilot: **`live_assisted` only**, every order human-approved | M9 |
| D10 | Auth: **password (argon2id) + TOTP**, server-side sessions; scoped agent tokens | before first non-health endpoint |
| D11 | Alerts: **Telegram bot**, after durable alert records in Postgres | M7 |

## D1a: Research market data source

**Decision:** Coinbase Exchange public REST candles (`GET /products/{id}/candles`) for
BTC-USD and ETH-USD.

**Why:**
- No account or API key is needed. The endpoint is public (`security: []` in the published
  OpenAPI spec), so M1 introduces no credentials.
- It has a long USD history covering several regimes (2018 bear, 2020 crash, 2021 bull,
  2022 bear, and since).
- It is a large, regulated venue, so its data is a reasonable proxy for spot prices
  elsewhere while the trading venue is undecided.

**Verified from the documentation (2026-12-10):**
- Supported granularities are 60, 300, 900, 3600, 21600 and 86400 seconds; anything else
  is rejected. There is **no 4h granularity**.
- A request returns at most 300 candles.
- The `time` field is the bucket start time.
- "No data is published for intervals where there are no ticks." A missing bucket is
  therefore not necessarily a fetch failure.
- The docs say candles "should not be polled frequently"; use trades/WebSocket for
  real-time data.

**Unknown, to be measured by M1's first task (a recorded connectivity and contract test):**
- the public rate limit;
- whether the in-progress bucket is returned. Regardless of the answer, the adapter
  discards any bucket whose `start + granularity > now` (anti look-ahead, finding A8);
- the timestamp unit (epoch seconds is expected but undocumented on that page);
- reachability from the owner's location.

**Consequences:**
- Gap detection must classify a missing bucket as `no_trades_or_missing`, not as an
  error, and must count such buckets. For BTC/ETH at 5m they should be rare; a spike is
  a data-quality alert.
- The provider interface stays venue-neutral. When the trading venue (D1b) is chosen,
  backtests used for promotion must be re-run on that venue's own data. USD and USDT
  quotes and venue fees are not interchangeable.

## D1b: Trading venue (not decided)

Exchange eligibility depends on the owner's country of residence and on that venue's
current terms (blueprint §7, §15.1). Guessing it would be exactly the "silently assumed
answer" the blueprint forbids. It is not needed until M7, when paper trading should use
the target venue's fee schedule, precision and minimum-order rules. **Input needed from
the owner: country of residence.**

**Update 2026-12-10:** the owner stated their jurisdiction is **Nigeria**. The venue is still
not decided: before M7, research which venues lawfully serve Nigerian residents for spot
crypto (current Nigerian SEC rules for digital-asset platforms, each venue's own regional
terms, API availability, NGN funding rails) and record the result in a new ADR. M1 uses
only public, unauthenticated market data, which this does not affect. One open risk: the
Coinbase public API was verified from the development network, not from Nigeria; run
`python -m app.cli contract-check` from the owner's network to confirm it is reachable.

## D2: Historical depth

**Decision:** Backfill 2018-01-01T00:00Z to now for 5m, 15m, 1h and 1d, using native
candles. Build 4h deterministically from 1h, UTC-aligned (00, 04, 08, …), and only from
complete groups of four. Incomplete 4h buckets are marked, never emitted as normal
candles. Do not ingest 1m or 6h yet.

**Why:** It covers multiple distinct regimes for walk-forward testing. The volume is small:
roughly 1M 5m rows per asset, about 2M for BTC and ETH together, which plain PostgreSQL
handles easily, so TimescaleDB is not needed (CLAUDE.md §10).

## D3: Background jobs

**Decision:** A small Postgres-backed queue: a `jobs` table with an idempotency key, status,
attempts and `run_after`. Workers claim jobs with `SELECT … FOR UPDATE SKIP LOCKED`.
Periodic schedules are rows, not in-memory timers. **No Redis in M1.**

**Why:**
- It meets "Redis is never the only durable record" by construction.
- It removes a service from the stack.
- M1's workload (backfill, polling at most once per bar) is tiny.
- This replaces the earlier suggestion of Arq. Arq would still need the Postgres job
  table, so it would add Redis without removing anything.

**Revisit when:** sub-second dispatch is needed, or queue latency is measured to be a
problem.

## D4: Hosting

**Decision:** Local Docker Compose through M6. From M7 (continuous paper trading), run one
small VPS with the same Compose file, firewall-only SSH, and no public database port.

**Why:** Paper trading must run 24/7, which a laptop cannot guarantee. Kubernetes or
managed platforms are unjustified for one operator.

**The region is chosen with D1b:** some venues geo-block by IP, and a VPS region can make
an otherwise eligible account unusable.

## D5: AI and transcription providers

**Decision:**
- LLM: Anthropic Claude via the API, behind a `ModelProvider` interface. The model
  identifier is configuration (an environment variable), never a code constant. Every
  output records provider, model, prompt version and input hash (finding A13).
- Transcription: a local Whisper-family model (for example faster-whisper) running on the
  owner's machine or server.

**Why local transcription:** course videos are often licensed material. Keeping
transcription on owner-controlled hardware avoids sending whole recordings to a third
party (blueprint §4.3, finding A15). Only the extracted, chunked text needed for a given
task goes to the LLM provider. Transcription accuracy is spot-checked against
timestamps during M2 review.

## D6: Risk limits and capital budget (not decided)

Blueprint §15.6 says limits "must be set by the owner, not inferred", and CLAUDE.md §2.4
makes them external to agents. An AI choosing them would violate both, even when asked.
They are not needed until M6. At M6, risk policy loading will **refuse to start the risk
gateway** while any limit is unset, so a missing decision fails closed rather than falling
back to a default. To make this easy, the M6 prep will include a one-page questionnaire:
maximum capital for the pilot, maximum loss per trade, per day and per week, maximum
drawdown before a full stop, maximum concurrent positions, and the policy for open
positions on kill.

## D7: Validation policy, minimum floor

These are floors, not targets. Each strategy must declare its own thresholds, at or above
the floors, **before** its final evaluation window. Thresholds are frozen once evaluation
starts (blueprint §13). No win-rate or raw-Sharpe magnitude thresholds are used (blueprint
§5).

| Area | Floor |
|---|---|
| Sample size | At least 100 out-of-sample trades across walk-forward test windows. Strategies that cannot reach this in the available history stay in research |
| Costs | Positive net expectancy with costs at **2×** the base fee + spread + slippage assumption |
| Multiple testing | Deflated Sharpe Ratio probability ≥ 0.95, using the trial count from the experiment ledger |
| Baselines | Must beat both no-trade and buy-and-hold out-of-sample on return / max-drawdown |
| Stability | Net profitable in ≥ 60% of walk-forward windows; no single window contributes > 50% of total net profit |
| Parameter robustness | Net expectancy stays positive when each tuned parameter moves ±20% |
| Paper forward | At least 8 weeks **and** 30 trades; realised slippage ≤ 1.5× modelled; paper max drawdown within the strategy's declared limit |

*Paper forward row:* implemented by paper evidence policy v2
([ADR 0011 §9a](0011-monitoring-and-research-loop.md)). The declared limit is spec v2's
`risk_limits.max_drawdown_pct`, owner-set and capped by the platform ceiling
([ADR 0006 §2a](0006-strategy-spec-and-registry.md)). Paper drawdown is measured
on the version's allocation NAV, and slippage against reference prices. The rest of D7 is
validation policy v1, unchanged; its 35% research drawdown threshold is a backtest gate and
is never used as a strategy's declared limit.

*Note (paper evidence v3, ADR 0011 §9b):* "realised slippage" cannot be observed in paper,
because paper fills are simulated from candles. v3 therefore marks it **unmeasured**, and an
unmeasured criterion never qualifies, so no version can currently reach review. The former
candle comparison remains a mandatory check, labelled modelled costs. **Owner decision
pending:** keep this (option A: no live approval until observed fills exist), or redefine
the paper-forward row so realised slippage is measured at a testnet or capped live canary
before full live allocation (option B). Option B changes a safety requirement and is not
implemented.

## D8: Knowledge file storage and retention

**Decision:**
- Store uploaded files on a local volume, content-addressed by SHA-256 and accessed only
  through a `BlobStore` interface. An S3-compatible backend can be added without changing
  callers.
- Originals are kept until the owner deletes them. Deletion cascades to transcripts,
  chunks and embeddings. Extracted claims keep only a source reference plus a short quote
  (≤ 300 characters) for citation.
- Nothing is ever redistributed. Blob storage is included in the backup and restore
  procedure (finding A14).

## D9: Live approval model

**Decision:** The M9 pilot runs in `live_assisted` mode only: every order needs explicit
human approval. `live_autonomous` stays rejected at startup (ADR 0002). It may be
considered only through a separate review, after at least 3 months of pilot operation with
reconciliation clean.

**Why:** This is the blueprint's default, and the most reversible choice.

## D10: Authentication

**Decision:**
- Owner login: password hashed with argon2id plus TOTP. Sessions are stored in Postgres.
  The cookie is `HttpOnly`, `Secure`, `SameSite=Strict`, and a CSRF token is required on
  state-changing requests.
- Re-authentication (password + TOTP) is required for risk policy, promotion and
  kill-switch release.
- Agents authenticate with hashed, scoped API tokens under an `agent` principal type that
  can never call owner-only endpoints (finding A2).
- Passkeys (WebAuthn) can be added later. They are deferred because they complicate local
  development (relying-party ID versus localhost) for one user.

## D11: Alert channel

**Decision:** Alerts are written to a Postgres `system_alerts` table first. A notifier then
sends a Telegram bot message.

**Why:** reliable phone push and a simple API.

**Rules:**
- Messages carry no balances, positions, keys or personal data: only the alert type,
  severity, time and an ID to look up in the dashboard.
- The bot token is a secret held in an environment variable.
- A failed send never blocks the safety action that raised the alert.
