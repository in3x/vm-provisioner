#!/usr/bin/env python3
"""External and local secrets management for vm-provisioner.

Enforces zero-secret repository hygiene by resolving credentials deterministically:
1. Explicit CLI argument (--secrets <path>)
2. External user config: ~/.config/vm-provisioner/secrets/<site>.toml (chmod 0600)
3. Local site profile fallback: site-conf/<site>/secrets.toml (chmod 0600)
4. Legacy fallback: site-conf/<site>/api-token (chmod 0600)

Never requires symlinks inside the repository, ensuring git archives, tarballs,
and directory transfers never package or leak secret material.
"""

from __future__ import annotations

import logging
import os
import stat

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:
    tomllib = None
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


@dataclass
class SecretsConfig:
    """Consolidated secrets view for a site profile."""

    site: str
    hypervisor_token: str = field(repr=False, default="")
    default_password: str = field(repr=False, default="")
    passwords: dict[str, str] = field(repr=False, default_factory=dict)
    jumpcloud_connect_key: str = field(repr=False, default="")
    source_path: Path | None = None
    source_type: str = (
        "none"  # "cli", "external_toml", "local_toml", "legacy_token", "none"
    )


def get_external_secrets_dir() -> Path:
    """Return ~/.config/vm-provisioner/secrets."""
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "vm-provisioner" / "secrets"


def resolve_secrets_path(
    site: str,
    cli_path: Path | None = None,
    site_dir: Path | None = None,
) -> tuple[Path | None, str]:
    """Deterministically locate secrets file without symlinks inside the repo."""
    if cli_path:
        p = Path(cli_path).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Specified secrets file '{p}' does not exist.")
        return p, "cli"

    # 1. External configuration directory (~/.config/vm-provisioner/secrets/)
    ext_dir = get_external_secrets_dir()
    for ext in (".toml", ".conf"):
        candidate = ext_dir / f"{site}{ext}"
        if candidate.is_file():
            return candidate, "external_toml"

    # 2. Local site profile fallbacks
    if site_dir and site_dir.is_dir():
        for ext in ("secrets.toml", "secrets.conf"):
            candidate = site_dir / ext
            if candidate.is_file():
                return candidate, "local_toml"

        legacy_token = site_dir / "api-token"
        if legacy_token.is_file():
            return legacy_token, "legacy_token"

    return None, "none"


def verify_file_permissions(path: Path) -> list[str]:
    """Ensure secrets file is not group- or world-readable (strictly 0600 or 0400)."""
    problems: list[str] = []
    try:
        st = path.stat()
        mode = stat.S_IMODE(st.st_mode)
        # Check if group or other have any read/write/execute permissions (0o077)
        if mode & 0o077:
            problems.append(
                f"Insecure permissions {oct(mode)} on '{path}'. "
                f"Permissions MUST be restricted to 0600: chmod 600 {path}"
            )
    except OSError as exc:
        problems.append(f"Failed to inspect permissions on '{path}': {exc}")
    return problems


def load_secrets(
    site: str,
    cli_path: Path | None = None,
    site_dir: Path | None = None,
    enforce_permissions: bool = True,
) -> SecretsConfig:
    """Load and validate secrets for site; supports structured TOML and legacy api-token."""
    path, source_type = resolve_secrets_path(site, cli_path, site_dir)
    if not path or source_type == "none":
        return SecretsConfig(site=site, source_type="none")

    if enforce_permissions:
        problems = verify_file_permissions(path)
        if problems:
            raise PermissionError("\n".join(problems))

    if source_type == "legacy_token":
        raw = path.read_text(encoding="utf-8").strip()
        return SecretsConfig(
            site=site,
            hypervisor_token=raw,
            source_path=path,
            source_type=source_type,
        )

    # Structured TOML parser
    if tomllib is not None:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    else:
        from .config import _parse_toml_subset

        data = _parse_toml_subset(path.read_text(encoding="utf-8"))

    # Extract hypervisor credentials
    hv = data.get("hypervisor", {})
    hv_token = str(
        hv.get("token")
        or hv.get("api_token")
        or data.get("hypervisor_token")
        or data.get("api_token")
        or ""
    ).strip()

    # Extract identity / passwords
    ident = data.get("identity", {})
    hard = data.get("hardening", {})
    default_pw = str(
        ident.get("default_password")
        or hard.get("default_password")
        or data.get("default_password")
        or ""
    ).strip()

    # Per-user passwords
    passwords: dict[str, str] = {}
    raw_pws = ident.get("passwords", data.get("passwords", {}))
    if isinstance(raw_pws, dict):
        for u, pw in raw_pws.items():
            passwords[str(u).strip()] = str(pw).strip()

    # JumpCloud connect key
    jc = ident.get("jumpcloud", data.get("jumpcloud", {}))
    jc_key = str(
        jc.get("connect_key") or data.get("jumpcloud_connect_key") or ""
    ).strip()

    return SecretsConfig(
        site=site,
        hypervisor_token=hv_token,
        default_password=default_pw,
        passwords=passwords,
        jumpcloud_connect_key=jc_key,
        source_path=path,
        source_type=source_type,
    )


def audit_user_access(
    cfg: Any,
    secrets: SecretsConfig,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Audit every Cloud-Init user to verify they have viable SSH keys or passwords.

    Returns (audit_records, fatal_lockout_errors).
    """
    records: list[dict[str, Any]] = []
    errors: list[str] = []

    # 1. Hypervisor assertion
    if not secrets.hypervisor_token:
        errors.append(
            f"Hypervisor token is empty or missing in secrets for site '{cfg.site}'. "
            f"Set token in {secrets.source_path or get_external_secrets_dir() / f'{cfg.site}.toml'} (chmod 600)."
        )

    # 2. Break-glass admin user audit
    bg = cfg.identity.breakglass_user
    bg_has_key = bool(bg.ssh_authorized_keys)
    is_diceware = (
        str(cfg.default_password).strip().lower() == "diceware"
        or str(secrets.default_password).strip().lower() == "diceware"
        or bool(
            getattr(cfg, "raw", {}).get("hardening", {}).get("diceware_console", False)
        )
    )
    bg_has_pw = bool(
        secrets.passwords.get(bg.username)
        or secrets.default_password
        or cfg.default_password
        or is_diceware
    )

    records.append(
        {
            "username": bg.username,
            "role": "break-glass",
            "uid": bg.uid,
            "homedir": bg.homedir,
            "has_ssh_key": bg_has_key,
            "key_count": len(bg.ssh_authorized_keys),
            "has_password": bg_has_pw,
        }
    )

    if cfg.disable_password_auth and not bg_has_key:
        errors.append(
            f"Break-glass user '{bg.username}' (UID {bg.uid}) has NO SSH authorized keys, "
            "but disable_password_auth = true. SSH access will be completely rejected on boot!"
        )
    elif not bg_has_key and not bg_has_pw:
        errors.append(
            f"Break-glass user '{bg.username}' (UID {bg.uid}) has neither an SSH key nor a password. "
            "Account will be permanently inaccessible on boot!"
        )

    # 3. Local users audit (in 'none' mode)
    if cfg.identity.provider == "none":
        for u in cfg.identity.local_users:
            u_has_key = bool(u.ssh_authorized_keys)
            u_has_pw = bool(
                secrets.passwords.get(u.username)
                or secrets.default_password
                or cfg.default_password
            )
            records.append(
                {
                    "username": u.username,
                    "role": "local_user",
                    "uid": u.uid,
                    "homedir": u.homedir,
                    "has_ssh_key": u_has_key,
                    "key_count": len(u.ssh_authorized_keys),
                    "has_password": u_has_pw,
                }
            )
            if not u_has_key and not u_has_pw:
                errors.append(
                    f"Local user '{u.username}' (UID {u.uid}) has neither an SSH key nor a password. "
                    "User will be locked out upon VM creation!"
                )

    # 4. JumpCloud assertion
    if cfg.identity.provider == "jumpcloud" and not secrets.jumpcloud_connect_key:
        errors.append(
            "identity.provider = 'jumpcloud' requires 'jumpcloud.connect_key' in the secrets file."
        )

    return records, errors
