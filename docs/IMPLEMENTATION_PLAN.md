# Implementation plan

Status as of 2026-12-12: **Milestones 0 to 8 implemented** (M8 slices A to G). Open decisions resolved in ADR 0003, except D1b and D6. M9 has not started; its
readiness review is [M9_READINESS.md](M9_READINESS.md).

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

### M0: Foundation and safety baseline ✅
Repository layout, FastAPI skeleton, validated config, structured redacted logging, request
IDs, liveness vs readiness checks, Postgres plus Alembic with an append-only `audit_events`
table, Next.js status page, Docker Compose, CI (lint, types, tests with Postgres, dependency
audit, secret scan). Live trading rejected at startup and at the order gate, proven by tests.

### M1: Market data foundation ✅
Delivered as planned, details in [ADR 0004](ADR/0004-market-data-ingestion.md):
- `market_data` package: provider protocol and a read-only, unauthenticated Coinbase
  Exchange adapter (no order or credential surface, pinned by a test); live
  `contract-check` command.
- Tables: `market_instruments`, versioned `instrument_rules` **(+A6)**, immutable
  `market_candles` with `candle_revisions`, `jobs` **(+A10)**, `data_quality_reports`,
  immutable `dataset_snapshots` **(+A7)**.
- BTC-USD/ETH-USD backfill from 2018-01-01 for 5m, 15m, 1h and 1d; 4h derived from 1h
  without filling gaps; settled-bucket polling; clock-skew gate **(+A11)**; freshness gate
  raising `MarketDataBlockedError` for later signal code **(+A8 groundwork)**.
- Postgres job queue and worker (compose `worker` service); operator CLI instead of HTTP
  endpoints, so no authentication was needed yet **(A1 still due at the first endpoint)**.
- Backup and restore scripts with a tested restore drill **(+A14)**.
- Acceptance evidence: re-ingestion idempotent (tests); bucket-start labelling verified live
  (1h == aggregate of 12×5m); stale data raises a blocking error (tests); snapshot
  re-materialises byte-identically, including after a backup/restore (test plus drill).
- Not done: scheduled nightly backups are an operator cron entry, not automated here;
  the provider contract was measured from the development network only.

### M2: Knowledge ingestion ✅
Signed off by the owner on 2026-12-10. Delivered as planned, details in [ADR 0005](ADR/0005-knowledge-ingestion-and-auth.md):
- Owner login with argon2id password plus TOTP (each code accepted once), server-side
  sessions, CSRF tokens, lockout; separate `agent` principals with scoped, expiring
  tokens that can read but never review or change anything owner-only **(+A1, A2)**.
- Uploads with mandatory rights basis and explicit AI consent, type sniffed from content,
  stored content-addressed; deletion cascades to everything derived **(+A15, D8)**.
- Extraction of PDF, text and markdown into immutable chunks with page, line and
  character anchors; local transcription of audio and video into chunks with time spans.
- Hybrid retrieval: Postgres full-text plus local pgvector embeddings.
- AI claim extraction (consented sources only) with schema-validated output, quotes
  verified verbatim against the chunk, a per-run input budget, and provider, model,
  prompt version and input hash on every run **(+A13)**.
- Append-only owner review (accept, reject, correct; the AI original is kept) and a web
  UI behind a same-origin proxy that exposes only auth and knowledge endpoints.
- Acceptance evidence: 256 API tests (with Postgres) and web unit tests green in CI;
  negative gates showed each key safeguard's test fails without it; a browser run
  covered login → upload → claims → review; the Docker images were built and the
  Compose stack was run end to end (login through the web proxy, extraction, embedding
  and transcription in the worker container).
- Not done: real LLM calls are untested (no API key in development), and so is
  transcription accuracy on real speech; client IPs in audit records are the web
  proxy's. (The missing Content-Security-Policy was added in M3's first slice.)

### M3: Strategy registry and specification ✅
Signed off by the owner on 2026-12-11. Details in [ADR 0006](ADR/0006-strategy-spec-and-registry.md).
`packages/strategy-spec` (DSL plus JSON Schema), immutable versions, lifecycle state machine
with an audited transition table, hypothesis and evidence records, an experiment ledger that
counts every trial. Import-linter contracts for domain boundaries.

In progress, details in [ADR 0006](ADR/0006-strategy-spec-and-registry.md):
- **A ✅** Content-Security-Policy with per-request nonces; import-linter in CI.
- **B ✅** StrategySpec v1 (closed rule language, canonical hash), its published JSON Schema
  with a drift test, and a pure reference evaluator. Property tests cover no look-ahead
  and exact warm-up. A contract keeps `app.strategies` free of DB, network and model
  clients.
- **C ✅** Registry with immutable versions (enforced by the database), diffs, and an
  audited lifecycle state machine. Agents stay in DRAFT and RESEARCH, promotions without
  evidence fail closed, and LIVE is unreachable.
- **D ✅** Hypotheses that cite owner-reviewed claims with a provenance snapshot, and an
  append-only experiment ledger. Trial budgets are fixed up front, every trial counts
  (abandoned and failed ones too), and only the M4 pipeline can record a result. The
  database enforces all of it.
- **E ✅** AI drafts of specs from owner-reviewed claims, on the job queue. Validated
  against the rule language with one repair attempt; a success is a new DRAFT version
  with full model provenance, and unstated fields become open questions. Consent and
  review status are re-checked before the call and before storing.
- **F ✅** A research report per strategy (JSON and a Markdown download). It opens by
  saying no backtest, paper or live result exists, and lists each version's next
  lifecycle steps with what each still needs. Web pages list strategies, request AI
  drafts, show the report, and take lifecycle moves, hypotheses and citations; the API
  decides every one. Knowledge-base text is withheld from readers without
  `knowledge:read`.

### M4: Backtesting and validation ✅
Event-driven engine over dataset snapshots, a conservative cost and fill model **(+A9)**,
chronological splits, walk-forward, baselines (no-trade, buy-and-hold), metric suite,
look-ahead property tests **(+A8)**, regression fixtures.

Slices ([ADR 0007](ADR/0007-backtesting-and-validation.md)):
- **A ✅** Pure event-driven engine in `app.quant`. Next-open fills, a conservative cost
  and fill model, refusal of gaps and impossible candles, look-ahead property tests,
  and a pinned regression fixture.
- **B ✅** Metrics with their caveats (no annualising under a year, no Sharpe on few
  returns, a warning under 30 trades), and no-trade and buy-and-hold baselines under the
  same costs.
- **C ✅** Chronological splits, walk-forward and parameter sensitivity as counted trials,
  with evidence thresholds declared in a versioned policy.
- **D ✅** Backtest jobs from hash-checked snapshots, with results stored in the ledger and
  shown in the research report.
- **E ✅** Web views: run a backtest, declare an experiment, and read each run with its
  in-sample and holdout results kept apart, the baselines, the walk-forward windows, the
  caveats and the evidence verdicts.

### M5: Market analysis and trade intents
`packages/contracts` with the versioned `TradeIntent` and `NO_TRADE` schema, snapshot service,
signal evaluation, LLM explanations. Architecture test: the model layer has no import path to
execution.

Slices ([ADR 0008](ADR/0008-market-analysis-and-trade-intents.md)):
- **A ✅** Trade decision contract v1 in `app.contracts`: `TradeIntent` or `NoTrade`, no
  size or leverage fields, research and paper modes only, one deterministic key per bar,
  and an intent that expires at the next bar's close. Published JSON Schema in
  `packages/contracts`. `app.execution` is reserved, and import contracts plus an
  import-graph test keep the model layer and execution apart.
- **B ✅** Market snapshots: closed candles only, freshness and gap checks, hashed and
  immutable. 5m bars cannot be decided from Coinbase candles (stored after their window).
- **C ✅** Deterministic, position-stateless decision engine with a versioned cost and
  edge policy; append-only, hash-checked decisions; a scheduled paper job for versions in
  `PAPER_TRADING` or later, due once the bar can have been stored; on-demand research
  decisions and a listing through the API.
- **D ✅** LLM explanations, stored separately and schema-validated, unable to change a
  decision: tied to it by id and hash, every citation and number checked against the
  decision and spec, final once finished.
- **E ✅** Web views of decisions and their reasons:
  - research and paper decisions each carry a label;
  - a no-trade shows its reason in plain words;
  - a trade intent shows its prices, exits, costs, expiry and provenance;
  - on-demand research decisions can be requested;
  - AI explanations are shown under their label, with each cited path and the model provenance.

### M6: Risk gateway
Versioned risk policy (owner-only, re-auth), sizing from trusted state using `Decimal`,
pre-trade checks, circuit breakers, kill switch stored in the DB **(+A4)**, outage
semantics defined and tested **(+A5)**, property tests for rounding and limits.

Slices ([ADR 0009](ADR/0009-risk-gateway.md)):
- **A ✅** Risk policy v1 with these properties:
  - typed, `Decimal`, paper only, leverage fixed at 1;
  - validation bounds rather than defaults;
  - owner-only and re-authenticated with password and a fresh TOTP;
  - append-only, versioned, and hash-checked when loaded;
  - fails closed (`RiskUnavailableError`) on no policy, an invalid policy or an unreachable database.

  Import contracts give the model layer no path to `app.risk`. No policy ships: the limits are the owner's.
- **B ✅** Kill switch stored in the database **(A4)**:
  - an append-only event table whose trigger allows only the owner to release;
  - the owner or the operator CLI may engage it, and engaging never closes positions;
  - release needs re-authentication;
  - it fails closed when its state is unknown.

  Engage routes: API, CLI or SQL, with an exchange-side backstop ([runbook](runbooks/kill-switch.md)).
- **C ✅** Trusted paper account state:
  - append-only snapshots funded by re-authenticated owner deposits;
  - a trigger checks the owner, the currency and each deposit's sums;
  - loading fails closed: no, invalid or stale account.

  Venue instrument rules apply point in time. Sizing is pure `Decimal`: the smallest of six caps, rounded down to the size increment, using adverse prices and costs. Property tests check every limit exactly.
- **D ✅** Pre-trade checks and circuit breakers:
  - one append-only verdict per paper intent, approving with a computed quantity or rejecting with every failed check;
  - duplicate and conflicting intents are rejected, and pending approvals reserve capacity;
  - daily-loss and drawdown breakers, which never block an exit;
  - every outage case **(A5)** blocks.
- **E ✅** Web views on `/risk`:
  - the kill switch: engage, and release with re-authentication;
  - the active policy and its history, and publishing with re-authentication and no default limits;
  - the paper account and deposits;
  - pre-trade checks with every failed check shown.
- **Corrective (after the M5–M8 acceptance review) ✅** The reservation lifecycle and
  concurrency ([ADR 0009 §8](ADR/0009-risk-gateway.md)):
  - an approval with an order keeps its capital reserved until the order is terminal and
    every fill is booked, whatever the approval's expiry;
  - the executor records an order only under the reservation lock, after rechecking
    expiry;
  - permanent concurrency tests run checks and allocation changes at once, on separate
    transactions under the real lock.

### M7: Paper execution and reconciliation
Paper adapter behind the same interface as live adapters, order state machine, idempotent
client order IDs, partial fills, reconciliation, PnL attribution, alerting channel
**(+A12)**, execution worker process isolation **(+A3)**. The live adapter is not written.

Slices ([ADR 0010](ADR/0010-paper-execution.md)):
- **A ✅** Pure execution core:
  - venue-neutral order and fill types, and the adapter protocol;
  - `require_paper`, which refuses a live adapter or a non-paper mode before every order;
  - client order ids derived from the decision key (UUIDv5), so one decision is one order;
  - the order state machine. It writes ahead, makes a timeout `unknown`, and resends only
    after a lookup finds nothing. Stale and duplicate snapshots are ignored, and
    contradictions are mismatches;
  - the conservative paper fill model **(A9)**: it crosses the spread plus slippage,
    never fills a limit at the touch, fills a gapped stop at the open, caps each bar at
    10% of its volume (hence partial fills), and applies cost floors.
- **B ✅** Order tables (append-only, guarded in the database), the paper venue's book, and the
  paper adapter. It matches on closed M5 bars from the first boundary after an order arrives.
  The executor acts only on unexpired, hash-verified approvals. It checks the kill switch
  before recording and again before sending (an order caught in between is withdrawn), writes
  ahead, and after a timeout looks the order up before sending it again.
- **C ✅** Portfolio accounting from fills, marks, stops and take profits; fees and PnL per strategy version.
  - **C1 ✅** Accounting. Each fill becomes one account snapshot and marks revalue positions
    at the newest closed M5 bar. The database re-checks every snapshot's arithmetic, and
    only the system principal may write fills and marks. Stops are re-measured from the
    actual entry, and PnL is attributed per strategy version, labelled simulated (paper).
  - **C2 ✅** Protective orders. A filled entry gets a good-till-cancelled stop and, when
    its intent has a target, a take profit. The first to fill cancels the other, and the
    stop wins a bar that reaches both. A database trigger keeps every sale within what is
    held, so an exit cancels the protection first and fails closed if it cannot. An
    approval stops reserving once its order is done and in the account.
- **D ✅** Reconciliation and alerts **(A12, D11)**: mismatches record an alert and stop new orders.
  - **D1 ✅** Alerts. Durable alert records, raised only by a system service. A halting
    kind stops every new order through the kill switch's gate until the owner, after
    re-authenticating, acknowledges it with a note. Repeats of an open problem count
    occurrences. Acknowledged alerts never change, and none are deleted.
  - **D2 ✅** Reconciliation. Working orders are synced by client order id. Venue orders we
    never placed, holdings that still differ after a re-sync, and positions without a
    working stop each become an alert, as does a pass that fails. Nothing is traded on a
    finding.
  - **D3 ✅** Telegram delivery. Each open alert is sent once, and recorded only after
    Telegram confirms it. A failure is retried on the next run. It is off until the owner
    sets `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`, and the token never appears in an
    error or a log.
- **E ✅** Execution worker process **(A3)** and PnL attribution. `python -m
  app.execution.worker` is its own process and compose service. It claims only the
  `execution.cycle` job, runs once a minute, and loads no model code (checked in a fresh
  interpreter, and the CLI may not import execution). Each cycle matches, reconciles,
  applies fills, protects filled entries, executes approved risk checks, marks, and
  delivers alerts. A halt skips new orders. A failure stops the cycle but still alerts. The
  `pnl` command reports per strategy version, labelled simulated (paper).
- **F ✅** Web views labelled "Simulated (paper)". Owner-only, read-only report endpoints
  (`/execution/orders`, `/fills`, `/pnl`) each carry their basis. The `/paper` page shows
  alerts (with acknowledgement), positions, PnL per strategy version, orders and fills. Each
  section is labelled, and a report not marked paper is not shown at all.

The VPS deployment (D4) waits for D1b, which is the owner's decision.

### M8: Monitoring and research loop
Health and drift monitors, auto-pause on predefined conditions, research tasks that create
new versions only, version comparison.

Slices ([ADR 0011](ADR/0011-monitoring-and-research-loop.md)):
- **A ✅** Strategy holds: a per-version stop on new exposure, stored like the kill switch
  (append-only events, database-enforced). The owner or the monitor may hold; only the
  owner releases, re-authenticated; agents may do neither. A hold fails `open_long` risk
  checks and stops the executor placing an entry approved before the hold. Exits, stops
  and the lifecycle state are untouched, so a hold is never a route to live.
- **B ✅** Monitoring policy v1: owner-only, re-authenticated, append-only and hash-checked,
  with bounds and no defaults. Per-version paper health (PnL, drawdown from the version's
  own peak, consecutive losses, decision gap, data no-trades), labelled simulated, and the
  breaches of the active policy, read-only at `/monitoring/health`. Nothing holds yet.
- **C ✅** The monitor: a step of the execution cycle, before approvals are executed, that
  holds a version on a policy breach and raises a non-halting `strategy_held` alert, which
  is delivered like any alert. With no usable policy it holds nothing and warns once per
  cause. An owner's release restarts the measurement. The `/monitoring` web page shows
  holds (with release), health and the policy (with a publish form, no defaults).
- **D ✅** Drift: paper trade frequency, expectancy per trade and cost per trade against the
  walk-forward test windows of the backtest the version was promoted on, each with its
  sample stated and no verdict below the policy's minimum trade count. Monitoring policy
  contract 2 adds optional drift thresholds that the monitor holds on; contract 1 still
  loads. Shown on `/monitoring` with the owner's drift form (no defaults).
- **E ✅** Research tasks: each monitor hold records an append-only finding and opens a
  hypothesis and a research task (as the `research-desk` system principal, no model
  call), stated as an observed association, not a cause. From an open task an AI draft of
  a child of the version under research may be requested; the running version is never
  changed. The owner closes tasks with an outcome; advisory pause, keep-held, release and
  retire recommendations follow, and change nothing themselves.
- **F ✅** Version comparison: two versions of a strategy side by side (spec diff, newest
  backtest's in-sample, out-of-sample and walk-forward figures, paper results), each block
  labelled by basis and kept apart, with the statement that none is a live result.
- **G ✅** Paper evidence and approval: paper evidence policy v1 (30 days, 15 closed trades,
  positive net after fees, no hold, no halting alert) judged from paper health, and owner
  re-authentication on approval for live. Both are granted for one move and audited; live
  stays shut. Found missing by the [M9 readiness review](M9_READINESS.md).
- **G2 ✅** Paper evidence policy v2, in three parts:
  - virtual capital allocations per version (ADR 0009 §5a);
  - declared drawdown limits in spec v2, owner-only, under the platform ceiling in
    monitoring policy contract 3 (ADR 0006 §2a);
  - paper NAV drawdown, execution shortfall against reference prices, and promotion
    pinning (migration 0034).

  The policy asks for 56 days, 30 closed trades, positive net, drawdown within the
  declared limit, shortfall at most 1.5× modelled, and no hold or halting alert. It is
  re-judged at approval as well as on entry into review (ADR 0011 §9a). Spot, long only.
- **Corrective (after the M5–M8 acceptance review) ✅** Paper evidence policy v3 (ADR 0011
  §9b): each criterion met, not met or unmeasured, and only met counts; candle-based
  costs labelled modelled; execution shortfall unmeasured in paper (so no version passes
  until observed fills exist or the owner redefines D7); a maximum valuation age with
  stale and missing marks failing closed; the drawdown method named and exposure reported
  apart; evidence re-judged on every move into LIVE, with the policy version audited.
  Sizing also caps risk and notional on the version's own capital (ADR 0009 §5b). The
  web pages state simulated, Coinbase 5m candles, and not live ready.
- **Pre-M9 fix 1 ✅** Per-version open risk and asset exposure (ADR 0009 §5c): each version
  is held to the policy's open-risk and per-asset exposure percentages on its own base,
  counting its holdings at marks, its pending approvals and its outstanding orders, on top
  of the same caps for the whole account. Migration 0035 refuses at the database an
  approved entry beyond what the version's allocation allows, or for a version with none.
- **Pre-M9 fix 2 ✅** Stale prices fail closed (ADR 0011 §5a): price-dependent monitoring
  conditions are unmeasured on a stale valuation, never "no breach"; open positions left
  without a current price for over 60 minutes hold their version and raise a halting
  `stale_valuation` alert (migration 0036), with or without a monitoring policy; resumed
  prices release nothing, and the owner's release is refused until prices are current.
- **Protective actions during a stale-price halt ✅** (ADR 0010 §10a): while the only open
  halting alerts are `stale_valuation` or `protection_failed`, entries stay blocked but
  deterministic protective actions go through: a stop for confirmed holdings at the approved
  stop price, never above the uncovered quantity, checked against the venue first and
  confirmed by lookup; and an exit for what no working order offers, never cancelling a
  stop. Failures raise `protection_failed`; gapped stops `stop_gapped` (migration 0037).
  `GET /execution/protection` reports protected / pending / unprotected / unverified.
- **Protective-halt redesign, PH-1 ✅** ([plan](PROTECTIVE_HALT_IMPLEMENTATION_MILESTONE_PLAN.md),
  [design](PROTECTIVE_HALT_DESIGN_REVIEW.md)): account-scoped reads of the paper venue
  (`app/execution/venue_reads.py`), a versioned capability declaration (`venue_capabilities`,
  migration 0038) and a failure-injection hook that only tests fill. Trading behaviour is
  unchanged: the executor and reconciler do not use the new reads yet.

### M9: Live spot pilot (separate readiness review)
Only after D1, D6 and D9 are decided and M0–M8 are signed off. Flipping
`LIVE_TRADING_SUPPORTED` is part of this milestone's reviewed change, together with the
multi-condition gate described in ADR 0002.
The readiness review, with each requirement's status, is [M9_READINESS.md](M9_READINESS.md).

### M10–M11
As in the blueprint. Futures stays research/paper-only until its own review.

## 3. Decisions

Resolved on the owner's request in [ADR 0003](ADR/0003-open-decisions-resolved.md), except
the two that only the owner can make:

| # | Status | Needed by |
|---|---|---|
| D1a market-data source | Decided: Coinbase Exchange public candles | M1 |
| **D1b trading venue** | **Open. Owner's jurisdiction: Nigeria (stated 2026-12-10). Venue eligibility research due before M7; nothing assumed** | M7 |
| D2 history | Decided: 2018-01-01 onward; 4h derived from 1h | M1 |
| D3 jobs | Decided: Postgres-backed queue, no Redis yet | M1 |
| D4 hosting | Decided: local until M6, one VPS from M7 (region chosen with D1b) | M7 |
| D5 AI/transcription | Decided: Claude via provider interface; local transcription | M2 |
| **D6 risk limits and capital** | **Open: owner-only by rule; risk gateway refuses to start until set** | M6 |
| D7 validation | Decided: minimum-floor policy | M4 |
| D8 storage/retention | Decided: local content-addressed blobs; kept until owner deletes | M2 |
| D9 live approval | Decided: `live_assisted` only, every order human-approved | M9 |
| D10 auth | Decided: argon2id password + TOTP; scoped agent tokens | first non-health endpoint |
| D11 alerts | Decided: Postgres alert records, then Telegram | M7 |
