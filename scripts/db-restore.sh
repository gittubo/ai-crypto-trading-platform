#!/usr/bin/env bash
# Restore a backup made by db-backup.sh into an EMPTY database.
#
#   TARGET_DATABASE_URL=... scripts/db-restore.sh backups/trading-<stamp>.dump
#
# Safety: refuses a target that already has tables (never overwrite data), verifies the
# checksum first, and restores in one transaction so a failure leaves the target empty.
set -euo pipefail

file="${1:?usage: db-restore.sh <backup.dump>}"
: "${TARGET_DATABASE_URL:?set TARGET_DATABASE_URL (an empty database)}"
url="${TARGET_DATABASE_URL/postgresql+psycopg:\/\//postgresql://}"

[[ -f "$file" && -f "$file.sha256" ]] || { echo "missing $file or $file.sha256" >&2; exit 2; }
(cd "$(dirname "$file")" && sha256sum --check --quiet "$(basename "$file").sha256") \
    || { echo "checksum mismatch: refusing to restore" >&2; exit 3; }

tables="$(psql "$url" -XAtc "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")"
if [[ "$tables" != "0" ]]; then
    echo "target database has $tables tables in public: refusing to overwrite" >&2
    exit 4
fi

pg_restore --no-owner --no-privileges --exit-on-error --single-transaction \
    --dbname="$url" "$file"
echo "restored $file"
