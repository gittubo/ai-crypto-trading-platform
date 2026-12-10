# ADR 0004: Market-data ingestion (Milestone 1)

- Status: Accepted
- Date: 2026-12-10
- Context: ADR 0003 chose Coinbase Exchange public candles (D1a), history from 2018 with
  4h derived (D2) and a Postgres job queue (D3). This ADR records what the provider was
  **measured** to do and the design that follows from it.

## 1. Provider contract, as measured on 2026-12-10

Measured from the development sandbox against `https://api.exchange.coinbase.com`, public
endpoints only, no credentials. `python -m app.cli contract-check` re-runs the critical
checks live; run it before enabling ingestion on a new network or host.

| Observation | Consequence |
|---|---|
| `GET /time` returns `{"iso", "epoch"}` | Clock-skew gate uses `epoch` |
| Candle rows are `[time, low, high, open, close, volume]`; `time` is epoch seconds | Adapter maps by position; anything else is a contract error |
| `time` is the bucket **start**. A settled 1h candle equals the aggregate of its twelve 5m candles `[t, t+1h)` | `open_time` = bucket start. The live check asserts this equality |
| Rows are sorted newest first | Adapter sorts ascending and filters to the requested range |
| Native granularities: 60, 300, 900, 3600, 21600, 86400 s. No 4h | 4h is derived from stored 1h |
| Docs say at most 300 buckets per request; one unbounded request returned 350 | Requests never ask for more than 300 |
| The **in-progress** bucket is returned with partial values | Settle rule below |
| A **future placeholder** bucket (start = current + interval, volume 0, O=H=L=C) can be returned | Validation rejects it (`placeholder`, `not_settled`) |
| Responses carry `cache-control: public, max-age=300` and are CDN-cached; a cached response served a stale in-progress value (volume 59.9 vs 3.56 for the same bucket) | Settle delay must exceed the cache age |
| Buckets with no trades are absent, not zero | A gap means "no trades or not delivered"; it is reported, never filled |
| History reaches back before 2018 (2017-12-25 daily exists) | 2018-01-01 start is available |
| Real gap found: BTC-USD 1h missing 2018-02-01 05:00–08:00 | The covering 4h bucket is not derived (no partial aggregates) |
| Rate limit is undocumented for public endpoints | Client spaces requests (3/s), honours `Retry-After`, backs off on 5xx |

**Residual risk:** this was measured from one network. Reachability and behaviour from the
owner's location (Nigeria) are **not verified**. Running `contract-check` there is the first
operational step.

## 2. Decisions

1. **Settle rule.** A candle is stored only if `close_time <= fetch_time - 360 s`, i.e.
   above the 300 s CDN cache age. Partial and placeholder buckets are never stored.
2. **Candles are immutable.** A database trigger rejects `UPDATE`, `DELETE` and `TRUNCATE`
   on `market_candles`. A refetch with different values is written to `candle_revisions`
   with both versions; the stored value is never overwritten. Correcting data is a
   deliberate, reviewed operation, not something ingestion does silently.
3. **Two timestamps.** `open_time` (exchange bucket start) and `ingested_at` (our clock)
   are stored separately, as CLAUDE.md §3 requires.
4. **Reproducible snapshots.** `dataset_snapshots` records name, range, `as_of`, row count
   and a versioned SHA-256 over canonical, scale-independent lines of the candles with
   `ingested_at <= as_of`. Snapshots are immutable (trigger). Loading a snapshot re-hashes
   and raises `SnapshotMismatchError` on any difference. The default `as_of` trails the
   database clock by 10 minutes, so rows whose transaction commits after its
   `ingested_at` cannot later join an existing snapshot. Empty snapshots are refused.
5. **Point-in-time rules.** `instrument_rules` rows have `valid_from`/`valid_to`; a change
   closes the current row and opens a new one. Backtests can ask for the rules in force at
   any instant.
6. **Job queue in Postgres.** `jobs` has unique idempotency keys, lease columns and a check
   that `running` ⇔ locked. Claims use `FOR UPDATE SKIP LOCKED`; expired leases are
   reclaimed; a reclaim past `max_attempts` marks the job `dead`. `complete`/`fail` only
   act while the caller still holds the lease. Handlers are idempotent by construction
   (insert-only candles). There is no `failed` state: a failure is either retried or dead.
7. **Clock-skew gate.** Each ingest compares local time with `/time`; more than 5 s skew
   fails the job with a deferral and stores nothing.
8. **Freshness gate.** `require_fresh_candles` raises `MarketDataBlockedError` when the
   newest stored candle closed more than `interval + 360 s + 3 min` ago, or none exists.
   Signal, paper-trading and risk code (M4+) must call it before acting.
9. **Scheduling.** A scheduler tick (60 s) enqueues one poll per symbol and interval per
   settled bucket (idempotent key) and one rules sync per day. A poll resumes from the
   newest stored bucket in steps of at most 3000 buckets. Backfill is planned in fixed
   3000-bucket chunks keyed by their exact range.
10. **No HTTP endpoints in M1.** Ingestion is operated through `python -m app.cli`. The
    first non-health endpoint must ship with authentication (ADR 0003 D10, finding A1).
11. **Decimal end to end.** JSON is parsed with `parse_float=Decimal`; columns are
    `NUMERIC`; no float touches a stored price.

## 3. Consequences

- The newest storable candle lags real time by one interval plus 6 minutes. That suits
  5m-and-slower research and paper trading. It is not suitable for latency-sensitive
  execution, which will use a different feed in M7.
- Gaps stay gaps. Strategies and backtests must handle missing buckets explicitly;
  `quality-report` measures them.
- Correcting a wrong stored candle requires an operator migration, by design.
