# Runbook: backup and restore

Backups are logical `pg_dump` archives (custom format) with a SHA-256 checksum. They hold
market data, jobs and the audit trail now, and account data in later milestones: keep them
out of git (`backups/` is ignored) and encrypt them before copying them anywhere shared.

## Back up

From the repository root:

```bash
DATABASE_URL='postgresql+psycopg://USER:PASSWORD@127.0.0.1:5432/trading' scripts/db-backup.sh backups
```

The script never prints the URL. It writes `backups/trading-<UTC stamp>.dump` plus a
`.sha256` file, then confirms that the archive is readable with `pg_restore --list`.

Schedule it nightly, for example with cron on the host (A14). Keep at least 7 daily and
4 weekly copies, and one copy off the machine.

## Restore

Restore only into an **empty** database. The script refuses a target that already has
tables (exit 4) and an archive whose checksum does not match (exit 3). It restores in a
single transaction, so a failure leaves the target empty.

```bash
createdb trading_restored
```

```bash
TARGET_DATABASE_URL='postgresql+psycopg://USER:PASSWORD@127.0.0.1:5432/trading_restored' scripts/db-restore.sh backups/trading-<stamp>.dump
```

Then verify, in `services/api`:

```bash
DATABASE_URL='postgresql+psycopg://USER:PASSWORD@127.0.0.1:5432/trading_restored' uv run alembic current
```

```bash
DATABASE_URL='postgresql+psycopg://USER:PASSWORD@127.0.0.1:5432/trading_restored' uv run python -m app.cli snapshot verify --name <a known snapshot>
```

`alembic current` must show the expected head, and every snapshot must verify. Only then
point the application at the restored database.

## Tested restore record

| Date | Source | Result |
|---|---|---|
| 2026-12-10 | Dev database: ETH-USD 1d 2018, rules, jobs, one snapshot | Restored into an empty DB. Head `0004`, identical row counts and content hash (including `ingested_at`), snapshot verified, immutability trigger active after restore. Restore refused a non-empty target (exit 4) and a tampered archive (exit 3). |

Repeat the drill after any migration that changes table structure, and at least monthly
once real data matters.
