#!/usr/bin/env bash
# Logical backup of the platform database (custom format) plus a SHA-256 checksum.
#
#   DATABASE_URL=... scripts/db-backup.sh [output-dir]
#
# The URL is read from the environment and never printed. Backups contain account-related
# data in later milestones: keep them out of git (backups/ is gitignored) and off shared
# storage without encryption.
set -euo pipefail
umask 077

: "${DATABASE_URL:?set DATABASE_URL}"
out_dir="${1:-backups}"
# SQLAlchemy driver suffix (postgresql+psycopg://) is not understood by libpq.
url="${DATABASE_URL/postgresql+psycopg:\/\//postgresql://}"

mkdir -p "$out_dir"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
file="$out_dir/trading-$stamp.dump"

pg_dump --format=custom --no-owner --no-privileges --dbname="$url" --file="$file"
(cd "$out_dir" && sha256sum "$(basename "$file")" > "$(basename "$file").sha256")
# Fail if the archive is unreadable, before anyone relies on it.
pg_restore --list "$file" > /dev/null

echo "backup: $file"
echo "sha256: $(cut -d' ' -f1 "$file.sha256")"
