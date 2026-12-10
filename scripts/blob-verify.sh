#!/usr/bin/env bash
# Check that every blob's SHA-256 matches its file name and its <aa>/<bb>/ location.
#
#   scripts/blob-verify.sh <blob-dir>
#
# Exit 0: all blobs intact. Exit 5: at least one mismatch (each is listed on stderr).
set -euo pipefail

dir="${1:?usage: blob-verify.sh <blob-dir>}"
[ -d "$dir" ] || { echo "not a directory: $dir" >&2; exit 2; }

bad=0
count=0
while IFS= read -r -d '' f; do
    rel="${f#"$dir"/}"
    name="$(basename "$f")"
    count=$((count + 1))
    if [[ ! "$rel" =~ ^([0-9a-f]{2})/([0-9a-f]{2})/([0-9a-f]{64})$ ]] \
        || [ "${name:0:2}/${name:2:2}/$name" != "$rel" ] \
        || [ "$(sha256sum "$f" | cut -d' ' -f1)" != "$name" ]; then
        echo "mismatch: $rel" >&2
        bad=1
    fi
done < <(find "$dir" -path "$dir/tmp" -prune -o -type f -print0)

[ "$bad" -eq 0 ] || exit 5
echo "verified: $count blobs"
