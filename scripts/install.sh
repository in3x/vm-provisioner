#!/usr/bin/env bash
# ==============================================================================
# install.sh — install vm-provisioner locally in WSL (user mode)
# ------------------------------------------------------------------------------
# Builds dist/vm-provisioner.pyz (if missing) and installs it to:
#   ~/.local/bin/vm-provisioner          (executable zipapp)
#   ~/.local/lib/vm-provisioner/         (source tree copy for reference)
#   ~/.config/vm-provisioner/            (symlink to repo conf/ templates)
#   ~/.local/share/vm-provisioner/       (runtime data: artifacts, image cache)
# User mode only: this tool runs on the operator's WSL workstation, never as a
# root system service. If the bin dir is not in PATH, offers the standard
# ~/.bashrc.d drop-in (never touches ~/.bashrc without explicit consent).
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

PROJECT="vm-provisioner"
BIN_DIR="${HOME}/.local/bin"
LIB_DIR="${HOME}/.local/lib/${PROJECT}"
CONFIG_DIR="${HOME}/.config/${PROJECT}"
DATA_DIR="${HOME}/.local/share/${PROJECT}"
TARGET="${BIN_DIR}/${PROJECT}"

echo "===================================================================="
echo " vm-provisioner install (user mode, WSL)"
echo "===================================================================="
echo " Target paths:"
echo "   executable : $TARGET"
echo "   library    : $LIB_DIR"
echo "   config     : $CONFIG_DIR -> $REPO_ROOT/conf"
echo "   data       : $DATA_DIR"
echo "===================================================================="

# 1. Build the zipapp
if [[ ! -f "$REPO_ROOT/dist/${PROJECT}.pyz" ]]; then
    echo "[*] Building zipapp..."
    "$SCRIPT_DIR/build-zipapp.sh"
fi

# 2. Install artifacts
mkdir -p "$BIN_DIR" "$DATA_DIR"
rm -rf "$LIB_DIR"
mkdir -p "$LIB_DIR"
cp -r "$REPO_ROOT/src" "$LIB_DIR/"
cp "$REPO_ROOT/dist/${PROJECT}.pyz" "$TARGET"
chmod +x "$TARGET"

# Config: link the canonical templates for global execution; site-conf & secrets live in ~/.config/
mkdir -p "$CONFIG_DIR"
rm -rf "$CONFIG_DIR/conf" "$CONFIG_DIR/cloud-init"
ln -s "$REPO_ROOT/conf" "$CONFIG_DIR/conf"
ln -s "$REPO_ROOT/cloud-init" "$CONFIG_DIR/cloud-init"
mkdir -p "$CONFIG_DIR/site-conf"
mkdir -p "$CONFIG_DIR/secrets"
chmod 700 "$CONFIG_DIR/secrets"
echo "[+] Config directory ready at $CONFIG_DIR"

echo "[+] Installed $TARGET"
echo "[+] Library copy at $LIB_DIR/src"
echo "[+] Config symlinks in $CONFIG_DIR -> $REPO_ROOT (conf, cloud-init)"
echo "[+] Data dir $DATA_DIR"

# 3. PATH handling: ~/.local/bin is normally already in PATH; if not, offer the
#    ~/.bashrc.d drop-in and never edit ~/.bashrc silently.
if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
    bashrc_d="${HOME}/.bashrc.d"
    dropin="${bashrc_d}/${PROJECT}.bash"
    mkdir -p "$bashrc_d"
    cat > "$dropin" <<EOF
# PATH configuration for ${PROJECT}
if [[ ":\$PATH:" != *":${BIN_DIR}:"* ]]; then
    export PATH="${BIN_DIR}:\$PATH"
fi
EOF
    echo "[+] Created drop-in: $dropin"
    if [[ -f "${HOME}/.bashrc" ]] && ! grep -q '\.bashrc\.d' "${HOME}/.bashrc"; then
        echo ""
        echo "===================================================================="
        echo " [NOTICE] Enable modular ~/.bashrc.d configuration directory?"
        echo "===================================================================="
        echo " Why:     $BIN_DIR is not in your current PATH."
        echo " Benefit: tools add PATH/env settings via clean drop-in files in"
        echo "          ~/.bashrc.d/ without ever editing your main ~/.bashrc."
        echo " Proposed addition to ~/.bashrc:"
        echo ""
        echo "   # Source ~/.bashrc.d drop-ins"
        echo "   if [ -d ~/.bashrc.d ]; then"
        echo "       for rc in ~/.bashrc.d/*; do"
        echo "           [ -f \"\$rc\" ] && . \"\$rc\""
        echo "       done"
        echo "       unset rc"
        echo "   fi"
        echo "===================================================================="
        read -rp "Append this loader block to ~/.bashrc now? [y/N]: " confirm
        if [[ "$confirm" =~ ^[Yy]$ ]]; then
            cat <<'EOF' >> "${HOME}/.bashrc"

# Source ~/.bashrc.d drop-ins
if [ -d ~/.bashrc.d ]; then
    for rc in ~/.bashrc.d/*; do
        [ -f "$rc" ] && . "$rc"
    done
    unset rc
fi
EOF
            echo "[+] Updated ~/.bashrc. Run 'source ~/.bashrc' or open a new terminal."
        else
            echo "[-] Skipped. Dotfiles unchanged. Manual enable:"
            echo "      export PATH=\"${BIN_DIR}:\$PATH\""
        fi
    else
        echo "[!] Drop-in active. Run 'source ~/.bashrc' to refresh PATH."
    fi
else
    echo "[+] $BIN_DIR already in PATH."
fi

# 4. Verify
if command -v "$PROJECT" >/dev/null 2>&1 || [[ -x "$TARGET" ]]; then
    echo "[+] Smoke test: $PROJECT --version"
    "$TARGET" --version
fi
echo "[+] Install complete. Next: admin/site-profile.sh <site> to create a profile."
