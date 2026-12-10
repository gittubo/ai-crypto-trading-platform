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

## Knowledge files (blob store)

Uploaded sources are files, not database rows: the database stores only their SHA-256.
Back up both, database first. A blob without a row is harmless; a row without its blob
is not. Uploads may be licensed material, so the same rules apply: no git, encrypt
before copying anywhere shared.

```bash
scripts/blob-backup.sh data/blobs backups
```

The script first checks every blob against its own name (`scripts/blob-verify.sh`), and
writes no archive if one fails (exit 5). It then writes `backups/blobs-<UTC stamp>.tar.gz`
and a `.sha256` file. Under Docker Compose the store is the `blob-data` volume. Copy it out
with a throwaway container, then run the script on the copy:

```bash
docker run --rm -v trading-platform_blob-data:/data:ro -v "$PWD/backups:/out" alpine tar -C /data -czf /out/blob-volume.tar.gz --exclude=./tmp .
```

To restore, extract into an empty directory, verify it, then point `BLOB_STORAGE_DIR` at it:

```bash
mkdir restored-blobs && tar -xzf backups/blobs-<stamp>.tar.gz -C restored-blobs
```

```bash
scripts/blob-verify.sh restored-blobs
```

## Moving an existing database to the pgvector image

Milestone 2 changes the compose database image from `postgres:16-alpine` to
`pgvector/pgvector:pg16` (same PostgreSQL major version). The new image uses glibc, the
old one musl, and the two sort text differently, so text indexes built under the old
image can return wrong results. On an existing `db-data` volume:

1. Take a backup first (see "Back up").
2. `docker compose up -d db` with the new image.
3. Rebuild the indexes and record the new collation version:

```bash
docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "REINDEX DATABASE \"$POSTGRES_DB\"" -c "ALTER DATABASE \"$POSTGRES_DB\" REFRESH COLLATION VERSION"'
```

4. Run the migrations (`docker compose up migrate`). Migration 0008 creates the `vector`
   extension, which needs the superuser that compose already uses.

A fresh volume needs none of this. A restore of a dump that contains embeddings also
needs a superuser target, because the dump recreates the extension.

## Tested restore record

| Date | Source | Result |
|---|---|---|
| 2026-12-10 | Blob store: 3 blobs written by `LocalBlobStore` | Archive checksum OK, extracted copy verified (3 blobs). One appended byte made verify fail (exit 5), and backup of the damaged store wrote no archive. |
| 2026-12-10 | Dev database: ETH-USD 1d 2018, rules, jobs, one snapshot | Restored into an empty DB. Head `0004`, identical row counts and content hash (including `ingested_at`), snapshot verified, immutability trigger active after restore. Restore refused a non-empty target (exit 4) and a tampered archive (exit 3). |

Repeat the drill after any migration that changes table structure, and at least monthly
once real data matters.
