# CLAUDE.md — AI Crypto Trading Platform

> Repository-level instructions for Claude Code. This file defines engineering rules and safety boundaries. The product blueprint in `docs/PRODUCT_BLUEPRINT.md` is the source of truth for product scope and architecture.

## 1. Project mission

Build a personal-first AI cryptocurrency research and trading platform that may later become a commercial product.

The platform will:
- Ingest user-provided trading education and lawfully accessible research.
- Extract, structure, compare, and cite trading ideas.
- Research and develop candidate strategies autonomously.
- Backtest and validate strategies using reproducible quantitative methods.
- Analyse crypto markets for spot and, in a later controlled phase, futures.
- Paper-trade strategies against live market data.
- Eventually execute approved/eligible strategies through exchange adapters under hard, independently enforced risk controls.
- Maintain an auditable record of data, research, strategy versions, decisions, orders, fills, and performance.

**The goal is not to promise profits.** The system must measure whether a strategy has evidence of a durable, risk-adjusted edge after fees, spread, slippage, funding (where applicable), and operational failures.

## 2. Non-negotiable safety rules

1. **Default to research and paper trading.** Live trading must be disabled by default in every environment.
2. **Never place a live order unless the explicit live-trading feature flag, account configuration, strategy eligibility, and risk checks all pass.**
3. **The LLM is not the risk engine and is not the execution authority.** Models may propose structured trade intents. Deterministic services validate, size, approve, and execute them.
4. **Risk limits are external to agents and immutable to agents.** Agents cannot change limits, disable kill switches, grant themselves permissions, or promote a strategy directly to live.
5. **Fail closed.** If market data is stale, incomplete, inconsistent, exchange state is unknown, risk service is unavailable, or an order cannot be reconciled, do not open new exposure.
6. **No secrets in source code, prompts, logs, tests, fixtures, documentation, screenshots, or commits.** Use environment variables or a secrets manager. Redact credentials and sensitive account data.
7. **Use least-privilege exchange keys.** Never request withdrawal permission. Prefer separate keys/accounts for paper and live environments. Restrict keys by IP where supported.
8. **No leverage by default.** Spot is the first live-capable product. Futures support is research/paper-only until a separate futures safety review is completed.
9. **No strategy is considered validated by an in-sample backtest alone.** Require out-of-sample, walk-forward, realistic cost modelling, and forward paper-trading evidence.
10. **No fabricated performance.** Clearly label simulated, backtested, paper, and live results. Never combine them without explicit labels.
11. **Do not scrape, redistribute, or embed copyrighted paid course content without appropriate rights.** Store provenance and permissions. Prefer user-provided material the user is authorised to use.
12. **Do not silently change a deployed strategy.** Every strategy change creates an immutable version with a diff, rationale, tests, and deployment record.

## 3. Working method

- Read `docs/PRODUCT_BLUEPRINT.md` before making architectural decisions.
- Before coding, inspect the existing repository, package manifests, current architecture, and tests. Do not overwrite working code blindly.
- Work in small, reviewable milestones. Do not attempt to implement the whole platform in one pass.
- For each task: state the plan, implement the smallest coherent change, run relevant tests and static checks, report results, and list unresolved risks.
- Do not claim a command or test passed unless it was actually run and its result observed.
- If requirements conflict or are ambiguous, stop and explain the conflict rather than inventing a risky interpretation.
- Prefer simple, explicit, typed interfaces over speculative abstractions.
- Avoid premature microservices. Start with a modular monolith and separately deploy only components that need independent runtime or safety boundaries.
- Keep business logic out of UI components and exchange-specific code out of strategy logic.
- Add migrations for database schema changes. Never mutate production data destructively.
- Use UTC internally and store exchange timestamps and ingestion timestamps separately.
- Make background jobs idempotent and retry-safe. Use unique keys for market candles, orders, fills, and ingestion jobs.
- Add structured logs, metrics, tracing where appropriate, and audit events for consequential actions.

## 4. Architecture boundaries

Maintain clear interfaces between these domains:

- `market_data`: exchange/provider adapters, normalisation, validation, historical and streaming data.
- `knowledge`: upload handling, transcription/extraction orchestration, chunking, embeddings, provenance, retrieval, and citations.
- `research`: hypotheses, candidate strategy generation, experiment tracking, and strategy versioning.
- `quant`: backtesting, portfolio simulation, metrics, validation, and statistical checks.
- `strategies`: deterministic strategy definitions and signal generation.
- `risk`: independent deterministic limits, exposure calculations, pre-trade checks, circuit breakers, and kill switch.
- `execution`: exchange adapters, order lifecycle, reconciliation, retries, and idempotency.
- `portfolio`: balances, positions, PnL, fees, funding, and exposure snapshots.
- `performance`: live/paper/backtest attribution, monitoring, drift detection, and strategy health.
- `api`: authentication, authorisation, request validation, and API orchestration.
- `web`: dashboard and user workflows.

An LLM may assist knowledge extraction, research, explanations, and candidate generation. It must return schema-validated outputs and must not have direct access to exchange credentials or raw order-placement functions.

## 5. Strategy lifecycle and promotion

Implement an explicit state machine. Suggested states:

`DRAFT → RESEARCH → BACKTESTING → OUT_OF_SAMPLE → WALK_FORWARD → PAPER_TRADING → ELIGIBLE_FOR_REVIEW → APPROVED_FOR_LIVE → LIVE → PAUSED / RETIRED`

- Transitions must be explicit, audited, and validated by deterministic policy.
- A strategy agent may create and update DRAFT/RESEARCH candidates.
- The quant pipeline may attach test results but cannot mark a strategy live.
- The promotion service evaluates objective criteria and required evidence.
- Initially, a human must approve live activation.
- Later automated promotion may be enabled only through a separate configuration and policy, with strict capital allocation caps, canary deployment, monitoring, and automatic rollback/kill conditions.
- Strategy versions are immutable after publication. New changes create a new version.

## 6. Trade intent contract

Use a typed, versioned schema for trade proposals. At minimum include:
- `strategy_id`, `strategy_version`, `instrument`, `market_type` (spot/futures), `side`
- `entry_type`, `entry_price` or execution constraints
- `stop_loss`, `take_profit` or explicit exit policy
- `timeframe`, `signal_timestamp`, `data_timestamp`
- `thesis`, `invalidation_conditions`, `evidence_refs`
- `proposed_risk_budget`, `expected_costs`
- `model/provider/version` when an AI contributed

The risk service must independently calculate quantity and exposure from trusted account state and configured limits. Never trust an LLM-supplied quantity, leverage, risk percentage, or assertion that a trade is safe.

## 7. Quantitative integrity requirements

- Prevent look-ahead bias, data leakage, survivorship bias, and accidental use of future candles.
- Model maker/taker fees, spread, slippage, latency assumptions, and futures funding/borrow costs where relevant.
- Use chronological splits, out-of-sample tests, and walk-forward evaluation.
- Track the number of trials and parameter searches; account for multiple testing and selection bias.
- Compare with simple baselines (buy-and-hold, no-trade, and suitable benchmark strategies).
- Include drawdown, exposure, turnover, trade count, expectancy, profit factor, Sharpe/Sortino with caveats, tail losses, and return distribution. Do not rely on win rate alone.
- Test across regimes and instruments, and report where the strategy fails.
- Use deterministic seeds and record data snapshots, code version, parameters, and environment for reproducibility.
- Do not optimise solely for one metric or one historical period.

## 8. Exchange and market-data rules

- Build exchange-neutral interfaces; keep provider-specific behaviour inside adapters.
- Treat CCXT as an integration aid, not a guarantee that every exchange feature behaves identically.
- Confirm regional account and product eligibility, API terms, rate limits, symbol formats, precision, minimum order sizes, and testnet availability before enabling an exchange.
- Start with public market data and paper trading. Use exchange test environments where available.
- Reconcile local order/position state with exchange state. Exchange state is authoritative for actual fills and balances.
- Handle partial fills, duplicate events, out-of-order events, disconnects, rate limits, and uncertain order outcomes.
- Never blindly retry an order-placement request after a timeout. Reconcile by client order ID / exchange order ID first.
- Do not assume spot and futures share the same position, margin, liquidation, or order semantics.

## 9. Security and operational controls

- Authentication and role-based authorisation are required before exposing account or trading controls.
- Use CSRF protections where relevant, secure cookies, input validation, rate limiting, and dependency scanning.
- Keep audit logs append-only for strategy promotion, risk changes, trade intents, approvals, orders, fills, and kill-switch events.
- Add an operator kill switch that blocks new orders and defines safe handling of open positions. A kill switch must not blindly liquidate positions without an explicit configured policy.
- Define stale-data thresholds, clock-skew checks, exchange connectivity health, and reconciliation alerts.
- Never log API secrets, full auth tokens, or unnecessary personal/account data.
- Document backup, restore, and disaster-recovery procedures before live trading.

## 10. Initial technical direction

Use a modular monolith first:
- Frontend: Next.js + TypeScript.
- Backend/API: Python + FastAPI.
- Database: PostgreSQL; add TimescaleDB only when justified by data volume/query needs.
- Cache/job coordination: Redis with a durable job strategy.
- Quant research: Python libraries and reproducible experiment pipelines.
- Exchange connectivity: adapter interface, with CCXT where suitable and native APIs where required.
- Knowledge retrieval: PostgreSQL plus pgvector initially unless measured needs justify a separate vector database.
- Deployment: Docker Compose for local development; production deployment decisions later.

Do not add every technology on day one. Choose the smallest reliable set that supports the current milestone.

## 11. Testing expectations

Every consequential component needs tests:
- Unit tests for strategy rules, risk calculations, order state transitions, and data validation.
- Property/boundary tests for position sizing, precision, limits, and rounding.
- Integration tests using mocks or exchange test environments.
- Replay tests for streaming events and order reconciliation.
- Backtest regression tests with fixed datasets.
- Security tests for authentication, authorisation, secret handling, and unsafe endpoints.
- Failure-mode tests: stale data, missing candles, duplicate events, timeouts, partial fills, unavailable risk service, and exchange disconnects.

Never test live order placement with real funds during ordinary development.

## 12. Definition of done

A task is not done merely because the UI renders or code compiles. Done means:
- Acceptance criteria are met.
- Relevant tests pass.
- Failure paths are considered.
- Security and risk implications are documented.
- Data and strategy provenance are retained where applicable.
- No unsafe live-trading path has been introduced.
- Documentation is updated.
- The final report states what changed, tests run, results, and known limitations.

## 13. First instruction to Claude Code

Do not start implementing the full platform.

First:
1. Inspect the repository and report what exists.
2. Read the product blueprint.
3. Propose a milestone-by-milestone implementation plan.
4. Identify unresolved decisions and risks.
5. Implement only Milestone 0: repository foundation, configuration validation, health checks, database connectivity/migrations, basic observability, and a safe paper-only configuration.
6. Ensure live trading is impossible by default and covered by tests.
