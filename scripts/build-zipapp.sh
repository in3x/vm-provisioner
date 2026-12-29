#!/usr/bin/env bash
# ==============================================================================
# build-zipapp.sh — build dist/vm-provisioner.pyz (Python 3.9+ stdlib only)
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

SRC_DIR="$REPO_ROOT/src"
DIST_DIR="$REPO_ROOT/dist"
OUT="$DIST_DIR/vm-provisioner.pyz"

PY_MIN_MAJOR=3
PY_MIN_MINOR=9

if ! command -v python3 >/dev/null 2>&1; then
    echo "[-] Error: python3 not found." >&2
    exit 1
fi

ver="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
major="${ver%%.*}"
minor="${ver##*.}"
if (( major < PY_MIN_MAJOR )) || { (( major == PY_MIN_MAJOR )) && (( minor < PY_MIN_MINOR )); }; then
    echo "[-] Error: python3 $ver is older than required $PY_MIN_MAJOR.$PY_MIN_MINOR." >&2
    exit 1
fi

# Stdlib-only check: fail the build if any third-party import sneaks in.
# Collect top-level imported module names, then verify each resolves inside
# the standard library (origin under sysconfig 'stdlib' path, not
# site-packages/dist-packages).
forbidden=$(grep -rEho '^\s*(import|from)\s+[a-zA-Z_][a-zA-Z_0-9.]*' "$SRC_DIR" --include='*.py' \
    | sed -E 's/^\s*(import|from)\s+//' | cut -d. -f1 | sort -u \
    | while read -r mod; do
        python3 - "$mod" <<'PYEOF' || echo "$mod"
import importlib.util, sys, sysconfig
stdlib = sysconfig.get_path("stdlib")
spec = importlib.util.find_spec(sys.argv[1])
if spec is None or spec.origin is None:
    sys.exit(1)  # unresolvable -> treat as forbidden
origin = spec.origin
if origin in ("frozen", "builtin", "built-in"):
    sys.exit(0)  # frozen/builtin stdlib modules (abc, sys, os, time, ...)
if "site-packages" in origin or "dist-packages" in origin:
    sys.exit(1)
if not origin.startswith(stdlib):
    sys.exit(1)  # not stdlib
sys.exit(0)
PYEOF
    done)
if [[ -n "$forbidden" ]]; then
    echo "[-] Error: non-stdlib imports detected: $forbidden" >&2
    echo "    vm-provisioner must remain Python-stdlib-only (spec section 1)." >&2
    exit 1
fi

# Sync canonical cloud-init templates into package templates
mkdir -p "$SRC_DIR/vm_provisioner/templates"
cp "$REPO_ROOT/cloud-init/"*.tpl "$SRC_DIR/vm_provisioner/templates/"

mkdir -p "$DIST_DIR"
rm -f "$OUT"
python3 -m zipapp "$SRC_DIR" \
    --output "$OUT" \
    --python "/usr/bin/env python3" \
    --main "vm_provisioner.__main__:main"
chmod +x "$OUT"

echo "[+] Built $OUT ($(stat -c%s "$OUT") bytes)"
echo "[+] Smoke test: $OUT --version"
"$OUT" --version
