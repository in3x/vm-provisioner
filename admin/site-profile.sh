#!/usr/bin/env bash
# ==============================================================================
# vm-provisioner site profile manager (two-stage lifecycle, Stage 1)
# ------------------------------------------------------------------------------
# Run 1 (new profile):  copies canonical templates from conf/ into
#                       site-conf/<site>/.
# Run N (existing):     structured diff/merge of new upstream keys from conf/
#                       into the customized site-conf/<site>/ profile, without
#                       clobbering site-specific values.
#
# Site resolution is deterministic: CLI argument <site>, otherwise an
# interactive numbered menu of site-conf/ directories. No hostname guessing,
# no environment variables, no hidden state files.
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

TEMPLATE_DIR="$REPO_ROOT/conf"
SITE_CONF_DIR="$REPO_ROOT/site-conf"
PROFILE_CONF="vm-provisioner.conf"

show_help() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS] [SITE]

Manage vm-provisioner site profiles under site-conf/<site>/.

Arguments:
  SITE                  Site profile name (e.g. truenas-backup-vm). If omitted,
                        an interactive numbered menu of site-conf/ is shown.

Options:
  -l, --list            List existing site profiles and exit.
  -d, --diff [SITE]     Show the diff between conf/ templates and SITE's profile.
  -h, --help            Show this help.

Examples:
  $(basename "$0") truenas-backup-vm     # create or update that profile
  $(basename "$0")                        # interactive menu
  $(basename "$0") --list
EOF
}

list_sites() {
    if [[ ! -d "$SITE_CONF_DIR" ]]; then
        echo "[-] Error: '$SITE_CONF_DIR' does not exist." >&2
        exit 1
    fi
    local -a sites=()
    mapfile -t sites < <(find "$SITE_CONF_DIR" -mindepth 1 -maxdepth 1 -type d -exec basename {} \; 2>/dev/null | sort)
    if [[ ${#sites[@]} -eq 0 ]]; then
        echo "[i] No site profiles found in site-conf/."
        return
    fi
    echo "Site profiles in site-conf/:"
    for s in "${sites[@]}"; do
        echo "  - $s"
    done
}

# Deterministic site resolution: CLI argument or interactive menu.
resolve_site() {
    local target_site="${1:-}"
    if [[ -n "$target_site" ]]; then
        if [[ ! "$target_site" =~ ^[a-zA-Z0-9_-]+$ ]]; then
            echo "[-] Error: Invalid site ID '$target_site'. Use alphanumeric, hyphen, or underscore." >&2
            exit 1
        fi
        echo "$target_site"
        return
    fi

    local -a sites=()
    mapfile -t sites < <(find "$SITE_CONF_DIR" -mindepth 1 -maxdepth 1 -type d -exec basename {} \; 2>/dev/null | sort)
    if [[ ${#sites[@]} -eq 0 ]]; then
        echo "[-] Error: No site profiles found in site-conf/. Create one by passing a site name." >&2
        exit 1
    fi

    echo "Select a site profile:" >&2
    for i in "${!sites[@]}"; do
        echo "  $((i+1))) ${sites[$i]}" >&2
    done
    read -rp "Selection [1-${#sites[@]}]: " choice
    if [[ ! "$choice" =~ ^[0-9]+$ ]] || (( choice < 1 || choice > ${#sites[@]} )); then
        echo "[-] Invalid selection." >&2
        exit 1
    fi
    echo "${sites[$((choice-1))]}"
}

# Stage 1, Run 1: copy canonical template into a new site profile.
create_profile() {
    local site="$1"
    local dest="$SITE_CONF_DIR/$site"
    mkdir -p "$dest"
    for tpl in "$TEMPLATE_DIR"/*; do
        [[ -f "$tpl" ]] || continue
        cp "$tpl" "$dest/"
        echo "[+] Initialized: $dest/$(basename "$tpl")"
    done
    # Generate a fresh, unique MAC address and personalize the VM name
    local new_mac
    new_mac=$(PYTHONPATH="$REPO_ROOT/src" python3 -m vm_provisioner generate-mac 2>/dev/null || python3 -c 'import secrets; print("52:54:00:" + ":".join(f"{b:02x}" for b in secrets.token_bytes(3)))')
    if [[ -n "$new_mac" && -f "$dest/$PROFILE_CONF" ]]; then
        sed -i "s/^mac_address = .*/mac_address = \"$new_mac\"/" "$dest/$PROFILE_CONF"
        echo "[+] Assigned unique MAC: $new_mac"
    fi
    if [[ -f "$dest/$PROFILE_CONF" ]]; then
        sed -i -E "s/^name = \"(backup-vm|generic-vm)\"/name = \"$site\"/" "$dest/$PROFILE_CONF"
    fi

    # Auto-fetch upstream checksum for the configured cloud image
    local upstream_hash
    upstream_hash=$(PYTHONPATH="$REPO_ROOT/src" python3 -m vm_provisioner get-image-hash "$dest/$PROFILE_CONF" 2>/dev/null | awk '/Official (SHA256|SHA512):/ {print $4}' || true)
    if [[ -n "$upstream_hash" && -f "$dest/$PROFILE_CONF" ]]; then
        sed -i "s/^sha256 = .*/sha256 = \"$upstream_hash\"/" "$dest/$PROFILE_CONF"
        echo "[+] Injected upstream checksum: ${upstream_hash:0:16}..."
    fi

    # Placeholder for the secret API credentials; operator fills it in, chmod 600.
    if [[ ! -f "$dest/api-token" ]]; then
        printf 'REPLACE_WITH_TRUENAS_API_KEY_OR_XCPNG_PASSWORD\n' > "$dest/api-token"
        chmod 600 "$dest/api-token"
        echo "[+] Created secret placeholder: $dest/api-token (chmod 600)"
    fi
    echo "[+] New site profile '$site' created from conf/ templates."
    echo "    Edit $dest/$PROFILE_CONF and $dest/api-token before provisioning."
}

# Stage 1, Run N: merge new upstream keys into the existing site profile.
# Uses admin/merge-toml.py to perform an aggregate merge:
# - Preserves all customized site data (values for driver, endpoint, MAC, IP, keys, etc.)
# - Moves in new upstream comments, explanations, and new fields in the right section order
merge_profile() {
    local site="$1"
    local dest="$SITE_CONF_DIR/$site"
    local tpl="$TEMPLATE_DIR/$PROFILE_CONF"
    local site_conf="$dest/$PROFILE_CONF"

    python3 "$SCRIPT_DIR/merge-toml.py" "$tpl" "$site_conf"
}

show_diff() {
    local site="$1"
    local site_conf="$SITE_CONF_DIR/$site/$PROFILE_CONF"
    if [[ ! -f "$site_conf" ]]; then
        echo "[-] Error: '$site_conf' does not exist." >&2
        exit 1
    fi
    diff -u "$TEMPLATE_DIR/$PROFILE_CONF" "$site_conf" || true
}

MODE="update"
SITE_ARG=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help) show_help; exit 0 ;;
        -l|--list) list_sites; exit 0 ;;
        -d|--diff) MODE="diff"; shift; if [[ $# -gt 0 && "$1" != -* ]]; then SITE_ARG="$1"; shift; fi ;;
        -*) echo "[-] Error: Unknown option: $1" >&2; show_help; exit 1 ;;
        *)  if [[ -z "$SITE_ARG" ]]; then SITE_ARG="$1"; else echo "[-] Error: Unexpected argument: $1" >&2; exit 1; fi; shift ;;
    esac
done

mkdir -p "$SITE_CONF_DIR"

if [[ "$MODE" == "diff" ]]; then
    site="$(resolve_site "$SITE_ARG")"
    show_diff "$site"
    exit 0
fi

if [[ -n "$SITE_ARG" ]]; then
    site="$SITE_ARG"
    if [[ ! "$site" =~ ^[a-zA-Z0-9_-]+$ ]]; then
        echo "[-] Error: Invalid site ID '$site'. Use alphanumeric, hyphen, or underscore." >&2
        exit 1
    fi
else
    # No CLI site: if profiles already exist, offer the menu; otherwise ask
    # for a new profile name directly.
    local_sites=()
    mapfile -t local_sites < <(find "$SITE_CONF_DIR" -mindepth 1 -maxdepth 1 -type d -exec basename {} \; 2>/dev/null | sort)
    if [[ ${#local_sites[@]} -gt 0 ]]; then
        site="$(resolve_site "")"
    else
        read -rp "New site profile name: " site
        if [[ ! "$site" =~ ^[a-zA-Z0-9_-]+$ ]]; then
            echo "[-] Error: Invalid site ID '$site'. Use alphanumeric, hyphen, or underscore." >&2
            exit 1
        fi
    fi
fi

if [[ -d "$SITE_CONF_DIR/$site" && -f "$SITE_CONF_DIR/$site/$PROFILE_CONF" ]]; then
    merge_profile "$site"
else
    create_profile "$site"
fi
