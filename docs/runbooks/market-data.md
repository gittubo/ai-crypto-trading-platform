# Runbook: market-data ingestion

All commands run in `services/api` with `DATABASE_URL` set (via `.env` or the
environment). In Docker Compose the `worker` service runs the worker continuously.

```bash
uv run --env-file ../../.env python -m app.cli contract-check
```

Run this first on any new host or network. Every line must say `"ok": true`; otherwise do
not ingest, and record what changed (see ADR 0004 §1).

## First-time setup

```bash
uv run --env-file ../../.env alembic upgrade head
uv run --env-file ../../.env python -m app.cli sync-instruments
uv run --env-file ../../.env python -m app.cli backfill
uv run --env-file ../../.env python -m app.cli worker
```

`backfill` with no options enqueues BTC-USD and ETH-USD for 5m, 15m, 1h and 1d from
2018-01-01. The worker also schedules polling, so new candles keep arriving. 4h candles
are derived automatically from 1h. Full 5m history is about 940k candles per symbol
(about 3,100 requests); all symbols and intervals take roughly 9,000 requests, close to
an hour at 3 requests/second before any retries.

## Watching it

```bash
uv run --env-file ../../.env python -m app.cli jobs
```

- `dead` jobs need a person. Look at `last_error`:
  `SELECT kind, idempotency_key, attempts, last_error FROM jobs WHERE status = 'dead';`
- `retry later: clock skew …` means the host clock is wrong. Fix NTP; ingestion resumes
  by itself. Never raise the skew threshold to make it pass.
- `ProviderContractError` means the provider changed behaviour. Run `contract-check`,
  stop the worker, and update the adapter and ADR 0004 before resuming.

To re-run a dead job after fixing its cause, requeue it explicitly:

```sql
UPDATE jobs SET status = 'queued', attempts = 0, run_after = now(), updated_at = now()
WHERE idempotency_key = '<key>' AND status = 'dead';
```

## Data quality and snapshots

```bash
uv run --env-file ../../.env python -m app.cli quality-report --symbol BTC-USD --interval 1h
```

This records a gap report. Gaps are classified `no_trades_or_missing`; they are never
filled or interpolated.

```bash
uv run --env-file ../../.env python -m app.cli snapshot create --name btc-1h-2018-2024 --symbol BTC-USD --interval 1h --start 2018-01-01T00:00:00Z --end 2025-01-01T00:00:00Z
```

```bash
uv run --env-file ../../.env python -m app.cli snapshot verify --name btc-1h-2018-2024
```

Snapshots are immutable. A failed verify means the stored data no longer matches what
the snapshot recorded: treat every result built on it as suspect and investigate.

## Revisions

A provider correction to an already stored candle is recorded, not applied:

```sql
SELECT * FROM candle_revisions ORDER BY observed_at DESC LIMIT 20;
```

Deciding whether to adopt a revision is an operator decision, made through a migration
with a written rationale, never by ingestion.
