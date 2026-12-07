#!/usr/bin/env bash
# ==============================================================================
# uninstall.sh — clean removal of locally installed vm-provisioner artifacts
# ------------------------------------------------------------------------------
# Removes (user mode only):
#   ~/.local/bin/vm-provisioner
#   ~/.local/lib/vm-provisioner/
#   ~/.config/vm-provisioner          (symlink only; repo conf/ is untouched)
#   ~/.bashrc.d/vm-provisioner.bash   (PATH drop-in)
# Keeps by default: ~/.local/share/vm-provisioner (image cache, artifacts) and
# the repository itself. Use --purge-data to also remove the data directory.
# site-conf/<site>/ secrets inside the repo are never touched.
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

PROJECT="vm-provisioner"
PURGE_DATA=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --purge-data) PURGE_DATA=true; shift ;;
        -h|--help)
            echo "Usage: $(basename "$0") [--purge-data]"
            echo "  --purge-data   also remove ~/.local/share/$PROJECT (image cache, artifacts)"
            exit 0
            ;;
        *) echo "[-] Error: Unknown argument: $1" >&2; exit 1 ;;
    esac
done

echo "===================================================================="
echo " vm-provisioner uninstall (user mode)"
echo "===================================================================="

BIN="${HOME}/.local/bin/${PROJECT}"
LIB="${HOME}/.local/lib/${PROJECT}"
CONF_LINK="${HOME}/.config/${PROJECT}"
DROPIN="${HOME}/.bashrc.d/${PROJECT}.bash"
DATA="${HOME}/.local/share/${PROJECT}"

removed=0
for path in "$BIN" "$LIB" "$CONF_LINK" "$DROPIN"; do
    if [[ -L "$path" || -e "$path" ]]; then
        rm -rf "$path"
        echo "[+] Removed $path"
        removed=1
    else
        echo "[i] Not present: $path"
    fi
done

if [[ "$PURGE_DATA" == true ]]; then
    if [[ -e "$DATA" ]]; then
        rm -rf "$DATA"
        echo "[+] Removed $DATA (--purge-data)"
    fi
else
    echo "[i] Kept data dir $DATA (use --purge-data to remove)"
fi

echo "[i] Repository at $REPO_ROOT (including site-conf/ secrets) is untouched."
(( removed == 1 )) && echo "[+] Uninstall complete." || echo "[i] Nothing to remove."
