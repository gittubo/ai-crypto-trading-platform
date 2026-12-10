# AI Crypto Trading Platform
## Master Product Requirements & Technical Architecture Blueprint

**Document status:** Initial product and engineering baseline  
**Product stage:** Personal-first / research and paper-trading foundation  
**Initial asset class:** Cryptocurrency  
**Initial trading styles:** Swing and intraday  
**Market types:** Spot first; futures designed for later controlled activation  
**Long-term ambition:** Autonomous strategy research and risk-bounded trading  
**Commercial direction:** Potential SaaS product after personal validation

---

# 1. Executive summary

Build a personal-first AI cryptocurrency research and trading platform. It should ingest authorised trading education and research, extract structured knowledge, generate candidate trading hypotheses, test strategies quantitatively, analyse live crypto markets, and eventually execute eligible strategies through exchange integrations.

The platform is not an LLM that guesses buy/sell decisions. It is a research and execution system with deterministic quantitative, risk, and operational controls. AI models support research and interpretation; deterministic services govern strategy validation, position sizing, order permissions, and execution.

The product must be judged by reproducible, out-of-sample and forward-tested results net of realistic costs—not by persuasive explanations, backtest screenshots, win rate, or the quantity of educational content ingested.

**No profitability is guaranteed.** The system must be allowed to choose no trade.

# 2. Product vision and objectives

## 2.1 Vision

Create an AI-assisted quantitative trading research platform that can learn from multiple sources, formulate and test hypotheses, identify market opportunities, manage strategy lifecycles, and operate within explicit capital and risk boundaries.

## 2.2 Initial objectives

1. Build reliable, timestamped cryptocurrency market-data infrastructure.
2. Ingest user-provided and lawfully accessible educational material with provenance.
3. Convert unstructured material into structured, reviewable trading concepts.
4. Develop a strategy research environment with versioned hypotheses and experiments.
5. Implement reproducible backtesting and robust validation.
6. Produce explainable market analyses and structured trade proposals.
7. Build independent risk controls and exchange-neutral execution interfaces.
8. Demonstrate performance in paper trading before any live capital is enabled.

## 2.3 Non-goals for the first release

- High-frequency trading or latency-arbitrage.
- Guaranteed returns or automatic profit claims.
- Unrestricted autonomous live strategy deployment.
- Social/copy trading or mirroring other traders' accounts.
- Custody of customer funds.
- A public multi-tenant SaaS product.
- Broad multi-chain on-chain execution.
- Futures live trading before a separate risk and operational review.
- Training a foundation model from scratch.

# 3. Users and operating model

## 3.1 Initial user

One owner/operator using the platform privately. Design clean interfaces and service boundaries so commercialisation remains possible, but do not prematurely build complex SaaS billing, tenant isolation, or enterprise administration.

## 3.2 Operating modes

1. **Research:** ingest material, analyse markets, generate hypotheses.
2. **Backtest:** run historical simulations and validation.
3. **Paper:** produce simulated orders using live market data and realistic execution assumptions.
4. **Live assisted:** a human approves eligible trade proposals.
5. **Live autonomous:** eligible strategies may execute within a preconfigured risk budget, after explicit activation and safety review.

Modes must be environment- and account-scoped. A UI toggle alone is not sufficient to enable live trading.

## 3.3 Autonomy boundary

The AI strategy researcher may autonomously:
- Propose and revise candidate strategies.
- Create experiments and parameter-search jobs within compute limits.
- Compare methodologies and identify conflicts.
- Request additional data.
- Rank candidates based on predeclared evaluation criteria.
- Recommend pausing or retiring strategies.

It may not:
- Change global risk limits.
- access or reveal exchange secrets.
- bypass validation or deployment policy.
- mark its own strategy as live-approved.
- disable the kill switch.
- increase its capital allocation.
- place orders directly without the execution service's independent checks.

Initial live activation requires human approval. Automated promotion can be considered later only after a dedicated governance review, canary deployment, strict allocation caps, monitoring, and rollback policy.

# 4. Product modules

## 4.1 Dashboard

Display:
- Operating mode and live-trading status.
- Portfolio value and balances by exchange/account.
- Open positions and pending orders.
- Realised/unrealised PnL, fees and funding separately.
- Daily/weekly/monthly performance with period and data-source labels.
- Current risk usage and remaining risk budget.
- Market-data and exchange connectivity health.
- Active, paused, paper, and research strategies.
- Recent signals, decisions, approvals, orders, and alerts.

Every metric must indicate whether it is backtested, paper, or live. Do not blend performance categories.

## 4.2 Market intelligence

Initial scope:
- BTC and ETH first; additional liquid assets added by explicit allowlist.
- Spot candles and trades; order book data where provider quality supports it.
- Futures data (funding, open interest, basis, liquidation feeds) for research only in the later futures milestone.
- Timeframes appropriate for intraday and swing trading, for example 5m, 15m, 1h, 4h, and 1d. Exact supported intervals depend on provider data.
- Volatility, volume, trend, market structure, and relevant event/news context.

Requirements:
- Store exchange event time and ingestion time.
- Validate gaps, duplicates, outliers, and stale feeds.
- Normalise symbols, precision, and timestamps.
- Track source, licensing, and data quality.
- Never infer missing data as zero or silently fill gaps in a way that creates false signals.

## 4.3 Knowledge intelligence

Accept:
- User-provided video/audio files.
- Links to material where access and terms permit.
- PDFs, text, notes, and structured documents.
- User-created trading journals and trade reviews.

Pipeline:
1. Validate file type, size, malware risk, and ownership/usage permissions.
2. Extract text or transcribe audio/video.
3. Preserve timestamps, page references, speaker/source and metadata.
4. Chunk content with provenance.
5. Extract concepts, rules, assumptions, examples, and claims into structured records.
6. Link each extracted claim to source passages or video timestamps.
7. Detect conflicting or ambiguous rules.
8. Allow user review/correction.
9. Index for retrieval.

A knowledge record should distinguish:
- Source claim.
- Extracted interpretation.
- Formalised rule.
- Testable hypothesis.
- Empirical result.

Do not treat an educator's claim as verified fact. Do not reproduce or redistribute copyrighted content without rights. Respect source terms and applicable law.

## 4.4 Strategy intelligence and research laboratory

Core functions:
- Strategy registry and immutable version history.
- Hypothesis creation and rationale.
- Rule specification in a machine-readable format.
- Candidate generation from structured knowledge and research.
- Strategy composition/ablation experiments.
- Parameter search with recorded search budget.
- Experiment queue and compute limits.
- Research reports, citations, and failure analysis.
- Strategy comparison and ranking.

Every candidate must state:
- Market/instrument and market type.
- Timeframe and trading session if relevant.
- Entry and exit rules.
- Stop/invalidation logic.
- Position-sizing assumptions.
- Required data inputs.
- Market-regime assumptions.
- Expected trade frequency.
- Known failure modes.
- Source material and evidence references.
- Hypothesis and predeclared evaluation metrics.

A natural-language strategy is not executable until it is formalised into deterministic, testable rules. Ambiguous concepts must be flagged rather than guessed.

## 4.5 Quantitative engine

Capabilities:
- Event-driven or otherwise execution-aware backtesting.
- Portfolio-level simulation.
- Walk-forward testing.
- Chronological in-sample/out-of-sample splits.
- Parameter sensitivity analysis.
- Monte Carlo or bootstrap robustness analysis where appropriate.
- Baseline comparison.
- Fees, spread, slippage, latency assumptions, funding and borrow costs where relevant.
- Trade and equity-curve attribution.
- Reproducible experiment snapshots.

Metrics:
- Net return and annualised return where meaningful.
- Maximum drawdown and drawdown duration.
- Profit factor.
- Expectancy per trade.
- Average win/loss.
- Win rate, clearly labelled as insufficient on its own.
- Sharpe/Sortino with sample-size and distribution caveats.
- Tail loss and worst-period performance.
- Exposure, turnover, trade count, and time in market.
- Performance by asset, timeframe, and market regime.
- Fees, spread, slippage, and funding contribution.

Avoid overfitting:
- Prevent look-ahead and survivorship bias.
- Avoid random shuffling of time-series data.
- Record every experiment and parameter search.
- Account for multiple comparisons and selection bias.
- Include simple baselines and no-trade comparisons.
- Test across distinct periods and market regimes.
- Reject strategies whose performance depends on a narrow parameter peak or a small number of trades.

## 4.6 Decision engine

Input:
- Validated market snapshot and data-quality status.
- Eligible strategy versions.
- Current portfolio, positions, pending orders, and risk budget.
- Exchange rules and estimated execution costs.
- Relevant event/news context with source and timestamp.

Output a typed **trade intent**, not an exchange order. Include:
- Strategy and version identifiers.
- Instrument and spot/futures market type.
- Side and entry type.
- Entry constraints, stop/invalidation and exit policy.
- Signal time and source-data time.
- Rationale and evidence references.
- Conditions that invalidate the thesis.
- Estimated costs and expected holding period.
- Model/provider/version if AI contributed.

The decision engine must be able to return `NO_TRADE`, with a reason such as insufficient edge, poor data quality, excessive costs, conflicting signals, risk budget exhausted, or market conditions outside strategy scope.

Do not rely on a model's self-reported confidence as a probability of profit. Confidence must be calibrated against historical outcomes if used.

## 4.7 Risk engine

Independent deterministic service. It must validate:
- Per-trade risk budget.
- Daily and rolling loss limits.
- Portfolio drawdown limit.
- Aggregate open risk.
- Asset and correlated exposure.
- Maximum position size and notional.
- Maximum number of concurrent positions.
- Concentration and liquidity constraints.
- Stale data and exchange state.
- Minimum order size, tick size, quantity precision, and available balance.
- Duplicate or conflicting orders.
- Futures leverage, margin, liquidation distance, funding and isolated/cross margin policy if futures are later enabled.

Risk configuration must be versioned and auditable. Changes require explicit owner action and re-authentication. AI agents cannot modify it.

Circuit breakers should block new orders on:
- Risk-service outage.
- Market-data staleness or inconsistency.
- Exchange disconnect or uncertain account state.
- Abnormal slippage or repeated rejects.
- Daily loss/drawdown breach.
- Reconciliation mismatch.
- Unexpected position or order.

Define separate policies for blocking new exposure, cancelling open orders, and managing existing positions. A kill switch must not automatically liquidate all positions unless that action is explicitly configured and tested.

## 4.8 Execution engine

Exchange-neutral adapter interface for:
- Market metadata and trading rules.
- Balances and positions.
- Order creation, cancellation, and lookup.
- Open orders and fills.
- Fees and funding where available.
- Health and rate-limit status.

Requirements:
- Idempotent client order IDs.
- Durable order state machine.
- Partial-fill handling.
- Timeout reconciliation before retry.
- Rate-limit and reconnect handling.
- Precision and minimum-size validation.
- Periodic balance/position/order reconciliation.
- Append-only order and fill audit records.

Exchange state is authoritative for actual balances and fills. Local state is a reconciled projection.

CCXT may be used where it fits, but provider-specific differences must be isolated. Do not assume all exchanges support identical order types or futures semantics.

## 4.9 Performance and learning loop

After each trade and on scheduled intervals:
- Compare expected and actual execution.
- Attribute PnL to price movement, fees, spread, slippage and funding.
- Compare trade outcome with the strategy thesis and invalidation rules.
- Detect performance drift and regime changes.
- Produce research hypotheses, not automatic untested changes.
- Preserve strategy versions and historical reports.

Avoid naive reinforcement loops that reward a single winning trade or optimise directly on noisy live PnL. Learning updates must be evaluated on held-out data and paper-forward results.

# 5. Strategy lifecycle and governance

Recommended state machine:

`DRAFT → RESEARCH → BACKTESTING → OUT_OF_SAMPLE → WALK_FORWARD → PAPER_TRADING → ELIGIBLE_FOR_REVIEW → APPROVED_FOR_LIVE → LIVE → PAUSED / RETIRED`

Rules:
- Each transition has explicit criteria and audit record.
- Research agents can create candidates and submit experiments.
- Test services attach results.
- A promotion policy evaluates evidence.
- Initial live approval is human-controlled.
- New edits create a new immutable version.
- A live strategy can be paused automatically on defined health/risk breaches.
- Strategy replacement must be staged; never silently replace a live version.

Thresholds for eligibility must be configured and justified before testing. Avoid inventing universal win-rate or Sharpe thresholds. Minimum sample size, drawdown, cost sensitivity, stability, and forward-test duration depend on the strategy and should be established in a validation policy.

# 6. Initial trading scope

## 6.1 Instruments

Start with BTC and ETH on one selected exchange. Add assets only after liquidity, spread, data quality, market access, and minimum order constraints are assessed.

## 6.2 Trading styles

- Swing trading: multi-hour to multi-day holding periods.
- Intraday trading: entries and exits within a day.
- No high-frequency trading initially.
- No latency-arbitrage or strategies requiring privileged colocation.

## 6.3 Spot and futures

**Spot:** first market type for paper trading and eventual limited live pilot.

**Futures:** design interfaces and data models to support it, but keep live futures disabled until a separate review covers leverage, margin modes, liquidation, funding, position mode, reduce-only orders, exchange-specific risk rules, and account eligibility.

Do not assume futures and spot are interchangeable.

# 7. Exchange strategy

Use an exchange-agnostic adapter architecture. Select one initial exchange only after confirming:
- The user can lawfully open and maintain the required account from their jurisdiction.
- Spot and/or derivatives product eligibility.
- API access and terms.
- Testnet/demo availability.
- Deposit/withdrawal and fiat limitations relevant to the user's use case.
- Rate limits, market-data quality, order types, precision, and fees.

Bybit may be evaluated as an initial technical candidate, but it is not preselected as permanently available or suitable. Binance, OKX, Kraken, and other providers must be evaluated against current regional rules and product availability. Do not infer that an exchange is available just because its API documentation is public.

No withdrawal permission should be enabled on trading API keys. Use IP allowlisting where supported. Never put keys in the browser.

# 8. Technical architecture

## 8.1 Recommended initial architecture

Start with a **modular monolith**, not a fleet of microservices. Keep domain boundaries clean and isolate risk/execution interfaces. Split into separate deployable services only when operational isolation, scaling, or security requires it.

### Frontend
- Next.js and TypeScript.
- Dashboard, market views, strategy lab, knowledge library, portfolio, activity/audit, and settings.
- Backend API only; browser never talks directly to exchange with secret keys.

### Backend
- Python and FastAPI.
- Domain modules for market data, knowledge, research, quant, strategy, risk, portfolio, execution, performance, and API.
- Background workers for ingestion, market data, backtests, and scheduled monitoring.

### Data
- PostgreSQL for transactional records and metadata.
- Consider TimescaleDB for high-volume time-series queries when justified.
- PostgreSQL + pgvector initially for semantic retrieval; use a separate vector service only if measured scale requires it.
- Redis for caching, locks, and job coordination—not as the only durable record of orders or jobs.
- Object storage for uploaded source files, transcripts, and experiment artifacts, with access control and retention rules.

### AI/model layer
- Provider abstraction so Claude, OpenAI, or other models can be changed.
- Models used for extraction, classification, research assistance, explanation, and candidate generation.
- Structured outputs validated against schemas.
- Retrieval must preserve source references.
- No model access to exchange secrets or direct order-placement tools.

### Infrastructure
- Docker for local development.
- CI for tests, linting, type checks, dependency/security checks.
- Structured logs, metrics, alerting, and health endpoints.
- Production deployment and secrets manager selected after initial local/paper prototype.

## 8.2 Logical architecture

```text
                  WEB APPLICATION
                        |
                    API LAYER
                        |
       +----------------+----------------+
       |                |                |
  KNOWLEDGE          MARKET           PORTFOLIO
  INGESTION           DATA             & AUDIT
       |                |                |
       +----------------+----------------+
                        |
                 RESEARCH ENGINE
                        |
                 STRATEGY REGISTRY
                        |
                 QUANT / VALIDATION
                        |
                 DECISION ENGINE
                        |
                  RISK GATEWAY
                        |
                 EXECUTION SERVICE
                        |
                EXCHANGE ADAPTERS
                        |
                 EXCHANGE VENUES
                        |
              RECONCILIATION / P&L
                        |
              PERFORMANCE MONITOR
                        |
               RESEARCH FEEDBACK
```

## 8.3 Suggested repository layout

```text
ai-crypto-trading-platform/
├── apps/
│   └── web/                     # Next.js application
├── services/
│   └── api/                     # FastAPI application and domain modules
├── packages/
│   ├── contracts/               # Shared API/event schemas
│   └── strategy-spec/           # Strategy DSL/schema and validators
├── docs/
│   ├── PRODUCT_BLUEPRINT.md
│   ├── ADR/
│   └── runbooks/
├── infra/
│   ├── docker/
│   └── local/
├── tests/
│   ├── integration/
│   ├── replay/
│   └── fixtures/
├── scripts/
├── .env.example
├── CLAUDE.md
└── README.md
```

The exact layout may be adjusted after repository inspection. Do not create empty folders for every future idea before they are needed.

# 9. Core data model

Initial entities/tables (names are illustrative):

- `users`, `accounts`, `exchange_connections` (secret references only)
- `market_instruments`, `market_candles`, `market_trades`, `orderbook_snapshots`
- `knowledge_sources`, `source_permissions`, `source_assets`, `transcripts`, `knowledge_chunks`
- `extracted_claims`, `trading_concepts`, `strategy_hypotheses`
- `strategies`, `strategy_versions`, `strategy_rules`
- `experiments`, `experiment_runs`, `backtest_results`, `validation_reports`
- `market_snapshots`, `signals`, `trade_intents`
- `risk_policies`, `risk_checks`, `risk_events`
- `orders`, `fills`, `positions`, `balance_snapshots`
- `performance_snapshots`, `strategy_health_events`
- `approvals`, `audit_events`, `system_alerts`

Use stable IDs, foreign keys, constraints, and migrations. Store monetary/quantity values with appropriate decimal precision; avoid binary floating point for exchange order quantities and accounting. Store raw source data and derived data separately. Record schema versions.

# 10. Security, compliance, and operational requirements

- Verify current exchange terms, jurisdictional eligibility, and applicable local requirements before real-money use.
- Do not provide custody or handle withdrawals in the initial product.
- Keep API keys server-side in a secrets manager or encrypted secret store.
- Use trading-only keys with withdrawals disabled.
- Restrict keys by IP where supported.
- Encrypt sensitive data in transit and at rest.
- Use MFA for operator accounts and re-authentication for sensitive settings.
- Implement role-based access even for a single-user system, so future expansion is safer.
- Log consequential actions without logging secrets.
- Maintain backups and test restores.
- Add dependency scanning and security review.
- Define incident response and exchange outage procedures.
- Clearly label backtest, paper, and live results.
- If commercialised, perform a separate legal, privacy, security, consumer-protection, and financial-regulatory review before offering access to others.

# 11. Non-functional requirements

- **Reliability:** safe failure behaviour is more important than continuous trading.
- **Auditability:** every trade proposal, risk decision, order, fill, strategy change, and promotion is traceable.
- **Reproducibility:** experiments can be rerun with recorded data, code, parameters, and environment.
- **Observability:** system health, data freshness, queue depth, exchange connectivity, and risk events are measurable.
- **Maintainability:** domain boundaries, typed contracts, migrations, and tests.
- **Extensibility:** new exchanges, models, assets, and strategies can be added without rewriting core logic.
- **Performance:** meet intraday/swing requirements; do not optimise for microsecond latency.
- **Privacy:** retain only necessary user and account data with documented retention rules.

# 12. Milestone roadmap and acceptance criteria

## Milestone 0 — Repository foundation and safety baseline
Deliver:
- Repository inspection and architecture decision record.
- Backend/frontend skeleton.
- Configuration validation and `.env.example`.
- Database connection and migrations.
- Health/readiness endpoints.
- Structured logging.
- Docker local development.
- Safe mode configuration.

Acceptance:
- Application starts locally using documented steps.
- No secrets committed.
- Live trading is impossible by default and tests prove it.
- Health checks distinguish app health from dependency readiness.

## Milestone 1 — Market data foundation
Deliver:
- Exchange/provider interface.
- One provider adapter selected after eligibility review.
- Historical OHLCV ingestion for BTC/ETH.
- Streaming or polling market updates.
- Candle normalisation, deduplication, gap/staleness detection.
- Data provenance and quality reports.

Acceptance:
- Repeated ingestion is idempotent.
- Timestamps and symbol mapping are tested.
- Stale or invalid data blocks signal generation.
- Historical datasets can be reproduced.

## Milestone 2 — Knowledge ingestion
Deliver:
- Upload flow for PDFs, text, audio/video.
- Transcription/extraction pipeline.
- Source provenance and permission metadata.
- Chunking and retrieval.
- Structured extraction of concepts, claims, rules, and evidence references.

Acceptance:
- Every extracted claim links back to source page, passage, or timestamp.
- Uncertain/conflicting rules are flagged.
- Unsupported source types fail safely.
- User can inspect and correct extracted knowledge.

## Milestone 3 — Strategy registry and specification
Deliver:
- Versioned strategy schema/DSL.
- Strategy registry and lifecycle.
- Hypothesis and evidence records.
- Candidate generation workflow.
- Research reports.

Acceptance:
- Candidate rules are deterministic and machine-testable.
- Ambiguous natural language cannot be deployed.
- Strategy versions are immutable.
- Full provenance is retained.

## Milestone 4 — Backtesting and validation
Deliver:
- Reproducible backtest engine.
- Cost and slippage model.
- Chronological validation, walk-forward testing, baselines.
- Metrics and robustness reports.

Acceptance:
- Regression fixtures produce repeatable results.
- Tests demonstrate no look-ahead leakage in key paths.
- Cost assumptions are visible and configurable.
- Report clearly separates in-sample and out-of-sample performance.

## Milestone 5 — Market analysis and trade intents
Deliver:
- Market snapshot service.
- Strategy signal evaluation.
- LLM-assisted explanations/research.
- Typed trade-intent contract and `NO_TRADE` output.

Acceptance:
- Every intent references data and strategy versions.
- Invalid/stale inputs produce no trade.
- LLM output is schema-validated.
- No order-placement path exists from the model layer.

## Milestone 6 — Independent risk gateway
Deliver:
- Risk policy configuration.
- Position sizing and exposure calculation.
- Pre-trade checks.
- Circuit breakers and kill switch.
- Audit records.

Acceptance:
- Boundary/property tests cover limits and rounding.
- Risk service outage blocks new orders.
- Agents cannot edit policies.
- Duplicate/conflicting intents are rejected.

## Milestone 7 — Paper execution and reconciliation
Deliver:
- Paper broker/exchange adapter.
- Order lifecycle and partial fills.
- Portfolio/PnL accounting.
- Live-data paper trading.
- Reconciliation and alerts.

Acceptance:
- No real orders can be sent.
- Timeouts and duplicate events are handled safely.
- Fees/slippage are represented.
- Paper results are visibly labelled as simulated.

## Milestone 8 — Strategy monitoring and research loop
Deliver:
- Strategy health monitoring.
- Drift and drawdown alerts.
- Automated research tasks.
- Candidate retirement/pause recommendations.
- Version comparison.

Acceptance:
- A strategy cannot self-promote.
- Research changes do not alter running versions.
- Monitoring can pause a strategy on predefined conditions.
- Research reports distinguish correlation from causation.

## Milestone 9 — Live spot pilot
Only after a separate readiness review:
- Confirm exchange and jurisdictional eligibility.
- Configure trading-only API key, withdrawal disabled, IP restrictions where possible.
- Human approval for each initial live strategy.
- Very small, explicitly capped capital allocation.
- Independent monitoring and tested kill switch.
- Documented incident and reconciliation runbooks.

Acceptance:
- All previous milestone gates pass.
- Live flag is protected by server-side policy and explicit operator activation.
- No withdrawal permissions.
- Order, fill, balance and position reconciliation works.
- Emergency stop and recovery have been tested.

## Milestone 10 — Futures research and controlled activation
First add futures market data and paper simulation. Live futures requires a separate review of leverage, margin, liquidation, funding, reduce-only orders, position mode, and exchange-specific constraints. Keep it disabled until all controls are tested.

## Milestone 11 — Commercial readiness
Only after sustained personal use and validation:
- Multi-tenant architecture and isolation.
- Billing and subscriptions.
- User onboarding and permissions.
- Privacy, retention, support and incident processes.
- Legal/regulatory review for target markets.
- Independent security assessment.
- Clear performance disclosures and no misleading profit claims.

# 13. Validation and live-readiness policy

Do not define success by a single backtest metric. Before live activation, require a documented policy that considers:
- Sufficient number of independent trades for the strategy's frequency.
- Positive net expectancy under conservative cost assumptions.
- Drawdown and tail-loss behaviour within declared limits.
- Stable performance across multiple chronological periods/regimes.
- Walk-forward and out-of-sample evidence.
- Sensitivity to parameter changes.
- Paper-forward results over a meaningful period.
- Correct execution/reconciliation and no unresolved critical defects.
- No dependency on unavailable or unrealistic fills.
- Strategy capacity and liquidity constraints.

Thresholds must be declared before the final evaluation window. Avoid tuning thresholds after seeing the test results.

A positive result is not a guarantee of future performance. Live pilot results must be monitored and may trigger immediate suspension.

# 14. Key risks and mitigations

| Risk | Mitigation |
|---|---|
| Overfitting / data snooping | Chronological holdouts, walk-forward, experiment tracking, multiple-testing awareness |
| Bad or stale market data | Data validation, source timestamps, freshness gates, fail-closed behaviour |
| LLM hallucination | Structured schemas, provenance, deterministic rules, no direct execution authority |
| Strategy drift | Versioning, health monitoring, pause thresholds, periodic revalidation |
| Fees and slippage erase edge | Conservative cost models and execution-aware backtests |
| Exchange outage or API change | Adapter isolation, reconciliation, circuit breakers, runbooks |
| Duplicate or uncertain orders | Idempotency, client order IDs, reconcile before retry |
| Credential compromise | Least privilege, withdrawal disabled, IP restrictions, secrets manager |
| Futures liquidation | Futures disabled until dedicated margin/liquidation controls are validated |
| Copyright / licensing | Permission metadata, lawful ingestion, no unauthorised redistribution |
| Regulatory exposure | Jurisdiction and product eligibility review before live use or commercialisation |

# 15. Open decisions to resolve during implementation

Do not silently assume answers:
1. Initial exchange and account/product eligibility from the user's jurisdiction.
2. Hosting provider and production region.
3. Market-data source and historical depth.
4. Preferred transcription and AI model providers.
5. Knowledge-file storage and retention policy.
6. Initial risk limits and capital budget (must be set by the owner, not inferred).
7. Exact strategy validation thresholds.
8. Whether and when futures may be enabled.
9. Whether the first live pilot remains human-approved or later allows policy-based automatic promotion.

# 16. First implementation instruction

Claude Code should first inspect the repository and report its findings. Then propose an implementation plan mapped to the milestones above.

Implement **Milestone 0 only** unless the owner explicitly requests the next milestone. Do not generate a large speculative codebase, do not connect real exchange credentials, and do not enable live trading.

The first working version should prove that the project has a sound foundation, clear domain boundaries, safe configuration, reproducible local setup, and tests demonstrating that live execution is disabled by default.
