#!/usr/bin/env bash
# Archive the knowledge blob store (uploaded source files) plus a SHA-256 checksum.
#
#   scripts/blob-backup.sh <blob-dir> [output-dir]
#
# Blobs are content-addressed, so every file is checked against its own name before the
# archive is written: a corrupt store fails the backup instead of being copied silently.
# Uploads may be licensed material: keep archives out of git and off shared storage.
set -euo pipefail
umask 077

src="${1:?usage: blob-backup.sh <blob-dir> [output-dir]}"
out_dir="${2:-backups}"
here="$(cd "$(dirname "$0")" && pwd)"

"$here/blob-verify.sh" "$src"
mkdir -p "$out_dir"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
file="$out_dir/blobs-$stamp.tar.gz"
# tmp/ holds only in-flight uploads; it is never part of the store.
tar --create --gzip --file="$file" --directory="$src" --exclude=./tmp .
(cd "$out_dir" && sha256sum "$(basename "$file")" > "$(basename "$file").sha256")
tar --list --gzip --file="$file" > /dev/null

echo "backup: $file"
echo "sha256: $(cut -d' ' -f1 "$file.sha256")"
