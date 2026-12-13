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
USER_CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/vm-provisioner"
SITE_CONF_DIR="$USER_CONFIG_DIR/site-conf"
# Fallback to repository site-conf/ only if user-level site-conf does not exist
if [[ ! -d "$SITE_CONF_DIR" && -d "$REPO_ROOT/site-conf" ]]; then
    SITE_CONF_DIR="$REPO_ROOT/site-conf"
fi
PROFILE_CONF="vm-provisioner.conf"

show_help() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS] [SITE]

Manage vm-provisioner site profiles under site-conf/<site>/.

Arguments:
  SITE                  Site profile name (e.g. truenas-backup-vm). If omitted,
                        an interactive numbered menu of site-conf/ is shown.

Options:
  -l, --list             List existing site profiles and exit.
  -p, --path [SITE]      Show exact filesystem locations for SITE's profile and secrets.
  -e, --edit [SITE]      Open profile configuration in \$EDITOR (or nano/vim).
  -s, --secrets [SITE]   Open or initialize external secrets file in ~/.config/vm-provisioner/secrets/.
  -d, --diff [SITE]      Show the diff between conf/ templates and SITE's profile.
  -v, --validate [SITE]  Validate profile, external secrets, and Cloud-Init user access.
  -m, --migrate [SITE]   Migrate legacy site-conf/<site>/api-token to external secrets.toml.
  -b, --backup [OUT_DIR] Package site profiles and secrets into a secure timestamped tarball.
  -r, --restore <FILE>   Restore site profiles and secrets from a backup archive.
  -h, --help             Show this help.

Examples:
  $(basename "$0") truenas-backup-vm     # create or update that profile
  $(basename "$0") --edit                # interactive menu to pick and edit a profile
  $(basename "$0") -e truenas-backup-vm  # open profile config in editor
  $(basename "$0") -p truenas-backup-vm  # display file paths for config & secrets
  $(basename "$0") -s truenas-backup-vm  # edit external secrets file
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
        # Do not copy secrets template into the repository
        if [[ "$(basename "$tpl")" == "secrets.toml" ]]; then
            continue
        fi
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

    # Initialize external secrets file in ~/.config/vm-provisioner/secrets/ (chmod 0600, outside repo)
    local ext_secrets_dir="${XDG_CONFIG_HOME:-$HOME/.config}/vm-provisioner/secrets"
    mkdir -p "$ext_secrets_dir"
    chmod 700 "$ext_secrets_dir"
    local ext_secrets_file="$ext_secrets_dir/$site.toml"
    if [[ ! -f "$ext_secrets_file" ]]; then
        cp "$TEMPLATE_DIR/secrets.toml" "$ext_secrets_file"
        chmod 600 "$ext_secrets_file"
        echo "[+] Initialized external secrets: $ext_secrets_file (chmod 0600, outside repo)"
    fi
    echo "[+] New site profile '$site' created from conf/ templates."
    echo "    Configure non-secret specs in: $dest/$PROFILE_CONF"
    echo "    Configure secrets in:          $ext_secrets_file (chmod 0600)"
}

# Migrate legacy credentials (site-conf/<site>/api-token) into external ~/.config/ secrets file
migrate_secrets() {
    local site="$1"
    local dest="$SITE_CONF_DIR/$site"
    local ext_secrets_dir="${XDG_CONFIG_HOME:-$HOME/.config}/vm-provisioner/secrets"
    mkdir -p "$ext_secrets_dir"
    chmod 700 "$ext_secrets_dir"
    local ext_file="$ext_secrets_dir/$site.toml"

    local token=""
    local pw=""

    if [[ -f "$dest/api-token" ]]; then
        token="$(cat "$dest/api-token" | tr -d '\r\n')"
    fi
    if [[ -f "$dest/$PROFILE_CONF" ]]; then
        pw="$(awk -F= '/^[[:space:]]*default_password[[:space:]]*=/ {gsub(/^[[:space:]]*["\047]|["\047][[:space:]]*$/, "", $2); print $2}' "$dest/$PROFILE_CONF" | head -n 1)"
    fi

    if [[ ! -f "$ext_file" ]]; then
        cp "$TEMPLATE_DIR/secrets.toml" "$ext_file"
        chmod 600 "$ext_file"
    fi

    if [[ -n "$token" ]]; then
        python3 - "$ext_file" "$token" "$pw" <<'PYEOF'
import sys
from pathlib import Path

path = Path(sys.argv[1])
token = sys.argv[2]
pw = sys.argv[3] if len(sys.argv) > 3 else ""

content = path.read_text(encoding="utf-8")
if token and "REPLACE_WITH_TRUENAS_API_KEY_OR_XCPNG_PASSWORD" in content:
    content = content.replace("REPLACE_WITH_TRUENAS_API_KEY_OR_XCPNG_PASSWORD", token)
if pw:
    import re
    content = re.sub(r'default_password\s*=\s*""', f'default_password = "{pw}"', content)

path.write_text(content, encoding="utf-8")
path.chmod(0o600)
PYEOF
        echo "[+] Successfully migrated credentials for '$site' to:"
        echo "    $ext_file (chmod 0600, outside repo)"
    else
        echo "[i] External secrets file ready at: $ext_file"
    fi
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

    # If external secrets file is missing but legacy api-token exists, offer automatic migration
    local ext_file="${XDG_CONFIG_HOME:-$HOME/.config}/vm-provisioner/secrets/$site.toml"
    if [[ ! -f "$ext_file" && -f "$dest/api-token" ]]; then
        echo "[i] Detected legacy credentials in $dest/api-token."
        migrate_secrets "$site"
    fi
}

open_editor() {
    local target_file="$1"
    local editor_cmd="${EDITOR:-}"
    if [[ -z "$editor_cmd" ]]; then
        for cmd in nano vim vi zed code; do
            if command -v "$cmd" >/dev/null 2>&1; then
                editor_cmd="$cmd"
                break
            fi
        done
    fi
    if [[ -z "$editor_cmd" ]]; then
        echo "[-] Error: No editor found in PATH. Please set \$EDITOR or install nano/vim." >&2
        return 1
    fi
    "$editor_cmd" "$target_file"
}

show_path() {
    local site="$1"
    local dest="$SITE_CONF_DIR/$site"
    local site_conf="$dest/$PROFILE_CONF"
    local ext_secrets_dir="${XDG_CONFIG_HOME:-$HOME/.config}/vm-provisioner/secrets"
    local ext_secrets_file="$ext_secrets_dir/$site.toml"
    local artifacts_dir="$dest/artifacts"

    echo "===================================================================="
    echo " Site Profile Locations: $site"
    echo "===================================================================="
    echo "  Profile Directory : $dest"
    echo "  Configuration     : $site_conf"
    if [[ -f "$site_conf" ]]; then
        echo "                      [exists, $(stat -c%s "$site_conf" 2>/dev/null || echo 0) bytes]"
    else
        echo "                      [not created yet]"
    fi
    echo "  Secrets           : $ext_secrets_file"
    if [[ -f "$ext_secrets_file" ]]; then
        echo "                      [exists, $(stat -c%s "$ext_secrets_file" 2>/dev/null || echo 0) bytes, chmod 0600]"
    else
        echo "                      [not created yet]"
    fi
    echo "  Artifacts (ISOs)  : $artifacts_dir"
    echo "===================================================================="
    echo " Quick actions:"
    echo "  Edit config       : $(basename "$0") --edit $site"
    echo "  Edit secrets      : $(basename "$0") --secrets $site"
    echo "  Validate          : $(basename "$0") --validate $site"
    echo "===================================================================="
}

edit_profile() {
    local site="$1"
    local dest="$SITE_CONF_DIR/$site"
    local site_conf="$dest/$PROFILE_CONF"

    if [[ ! -f "$site_conf" ]]; then
        echo "[i] Profile '$site' does not exist yet. Initializing from template..."
        create_profile "$site"
    fi

    echo "===================================================================="
    echo " Editing Site Configuration: $site"
    echo " File: $site_conf"
    echo "===================================================================="
    open_editor "$site_conf"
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

backup_sites() {
    local out_dir="${1:-${HOME}/.local/share/vm-provisioner/backups}"
    mkdir -p "$out_dir"
    local stamp
    stamp="$(date +%Y%m%d-%H%M%S)"
    local out_file="$out_dir/vm-provisioner-sites-${stamp}.tar.gz"

    echo "[*] Packaging site profiles and secrets from $USER_CONFIG_DIR..."
    tar -czf "$out_file.tmp" \
        -C "$USER_CONFIG_DIR" \
        --exclude='conf' \
        site-conf secrets
    mv "$out_file.tmp" "$out_file"
    chmod 600 "$out_file"

    echo "[+] Backup successfully created:"
    echo "    $out_file ($(stat -c%s "$out_file") bytes, chmod 0600)"
    echo "    To restore on any workstation: $(basename "$0") --restore $out_file"
}

restore_sites() {
    local archive="$1"
    if [[ ! -f "$archive" ]]; then
        echo "[-] Error: Backup archive '$archive' does not exist." >&2
        exit 1
    fi
    echo "[*] Restoring site profiles and secrets from $archive to $USER_CONFIG_DIR..."
    mkdir -p "$USER_CONFIG_DIR"
    tar -xzf "$archive" -C "$USER_CONFIG_DIR"

    chmod 700 "$USER_CONFIG_DIR"
    if [[ -d "$USER_CONFIG_DIR/secrets" ]]; then
        chmod 700 "$USER_CONFIG_DIR/secrets"
        find "$USER_CONFIG_DIR/secrets" -type f -exec chmod 600 {} +
    fi
    if [[ -d "$USER_CONFIG_DIR/site-conf" ]]; then
        find "$USER_CONFIG_DIR/site-conf" -type d -exec chmod 755 {} +
        find "$USER_CONFIG_DIR/site-conf" -type f -exec chmod 644 {} +
    fi

    echo "[+] Successfully restored site profiles and secrets to:"
    echo "    $USER_CONFIG_DIR"
    echo "    Permissions enforced: secrets (0600), profiles (0644)"
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    MODE="update"
    SITE_ARG=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        -h|--help) show_help; exit 0 ;;
        -l|--list) list_sites; exit 0 ;;
        -p|--path|--location) MODE="path"; shift; if [[ $# -gt 0 && "$1" != -* ]]; then SITE_ARG="$1"; shift; fi ;;
        -e|--edit) MODE="edit"; shift; if [[ $# -gt 0 && "$1" != -* ]]; then SITE_ARG="$1"; shift; fi ;;
        -d|--diff) MODE="diff"; shift; if [[ $# -gt 0 && "$1" != -* ]]; then SITE_ARG="$1"; shift; fi ;;
        -v|--validate) MODE="validate"; shift; if [[ $# -gt 0 && "$1" != -* ]]; then SITE_ARG="$1"; shift; fi ;;
        -s|--secrets) MODE="secrets"; shift; if [[ $# -gt 0 && "$1" != -* ]]; then SITE_ARG="$1"; shift; fi ;;
        -m|--migrate) MODE="migrate"; shift; if [[ $# -gt 0 && "$1" != -* ]]; then SITE_ARG="$1"; shift; fi ;;
        -b|--backup) MODE="backup"; shift; if [[ $# -gt 0 && "$1" != -* ]]; then BACKUP_ARG="$1"; shift; fi ;;
        -r|--restore) MODE="restore"; shift; if [[ $# -gt 0 && "$1" != -* ]]; then RESTORE_ARG="$1"; shift; fi ;;
        -*) echo "[-] Error: Unknown option: $1" >&2; show_help; exit 1 ;;
        *)  if [[ -z "$SITE_ARG" ]]; then SITE_ARG="$1"; else echo "[-] Error: Unexpected argument: $1" >&2; exit 1; fi; shift ;;
    esac
done

mkdir -p "$SITE_CONF_DIR"

if [[ "$MODE" == "path" ]]; then
    site="$(resolve_site "$SITE_ARG")"
    show_path "$site"
    exit 0
fi

if [[ "$MODE" == "edit" ]]; then
    site="$(resolve_site "$SITE_ARG")"
    edit_profile "$site"
    exit 0
fi

if [[ "$MODE" == "diff" ]]; then
    site="$(resolve_site "$SITE_ARG")"
    show_diff "$site"
    exit 0
fi

if [[ "$MODE" == "validate" ]]; then
    site="$(resolve_site "$SITE_ARG")"
    PYTHONPATH="$REPO_ROOT/src" python3 -m vm_provisioner validate-site "$site"
    exit 0
fi

if [[ "$MODE" == "migrate" ]]; then
    site="$(resolve_site "$SITE_ARG")"
    migrate_secrets "$site"
    exit 0
fi

if [[ "$MODE" == "backup" ]]; then
    backup_sites "${BACKUP_ARG:-}"
    exit 0
fi

if [[ "$MODE" == "restore" ]]; then
    if [[ -z "${RESTORE_ARG:-}" ]]; then
        echo "[-] Error: Backup archive path required: --restore <archive.tar.gz>" >&2
        exit 1
    fi
    restore_sites "$RESTORE_ARG"
    exit 0
fi

if [[ "$MODE" == "secrets" ]]; then
    site="$(resolve_site "$SITE_ARG")"
    ext_file="${XDG_CONFIG_HOME:-$HOME/.config}/vm-provisioner/secrets/$site.toml"
    if [[ ! -f "$ext_file" ]]; then
        migrate_secrets "$site"
    fi
    echo "===================================================================="
    echo " Editing External Secrets: $site"
    echo " File: $ext_file (chmod 0600)"
    echo "===================================================================="
    open_editor "$ext_file"
    chmod 600 "$ext_file" 2>/dev/null || true
    echo "[+] Secrets saved and secured (chmod 0600)."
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

echo ""
show_path "$site"
if [[ -t 0 ]]; then
    read -rp "Open $PROFILE_CONF in editor now? [y/N]: " open_now
    if [[ "$open_now" =~ ^[Yy]$ ]]; then
        open_editor "$SITE_CONF_DIR/$site/$PROFILE_CONF"
    fi
fi
fi
