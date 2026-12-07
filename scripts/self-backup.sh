#!/usr/bin/env bash
# ==============================================================================
# self-backup.sh — back up the vm-provisioner project and its site profiles
# ------------------------------------------------------------------------------
# Creates a timestamped tarball of the whole repository EXCLUDING jj/git
# internals and build artifacts, but INCLUDING site-conf/ (which is jj-ignored
# and therefore not captured by version control). Secrets such as
# site-conf/<site>/api-token are included — protect the backup accordingly
# (the output is chmod 600).
#
# Usage: self-backup.sh [OUTPUT_DIR]   (default: ~/.local/share/vm-provisioner/backups)
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

PROJECT="vm-provisioner"
OUT_DIR="${1:-${HOME}/.local/share/${PROJECT}/backups}"
STAMP="$(date +%Y%m%d-%H%M%S)"
OUT_FILE="$OUT_DIR/${PROJECT}-backup-${STAMP}.tar.gz"

mkdir -p "$OUT_DIR"

echo "[*] Backing up $REPO_ROOT -> $OUT_FILE"
tar -czf "$OUT_FILE.tmp" \
    --exclude='.jj' \
    --exclude='.git' \
    --exclude='dist' \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    -C "$REPO_ROOT/.." "$PROJECT"
mv "$OUT_FILE.tmp" "$OUT_FILE"
chmod 600 "$OUT_FILE"

echo "[+] Wrote $OUT_FILE ($(stat -c%s "$OUT_FILE") bytes, chmod 600 — contains site-conf secrets)"

# Prune: keep the newest 10 backups
ls -1t "$OUT_DIR"/${PROJECT}-backup-*.tar.gz 2>/dev/null | tail -n +11 | while read -r old; do
    echo "[*] Pruning old backup: $old"
    rm -f "$old"
done
