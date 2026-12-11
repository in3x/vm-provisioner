#!/usr/bin/env python3
"""Deterministic site profile resolution for site-conf/<site>.

Zero-magic rule (site-conf-pattern): never deduce a site from hostnames,
environment variables, or hidden state files. A CLI argument is validated
and used directly; when omitted in an interactive session, a numbered menu
of site-conf/ directories is shown.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


def _default_repo_root() -> Path:
    """Repo root: two levels up from this file, unless running as a zipapp.

    Inside dist/vm-provisioner.pyz the package sits at the archive root, so
    the project layout (site-conf/, cloud-init/) is resolved from the current
    working directory instead.
    """
    script_dir = Path(__file__).resolve().parent
    if (
        script_dir.name == "vm_provisioner"
        and (script_dir.parent / "site-conf").is_dir()
    ):
        return script_dir.parent.parent
    return Path.cwd()


SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = _default_repo_root()

SITE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


def site_conf_dir(repo_root: Path | None = None) -> Path:
    if repo_root is not None:
        return repo_root / "site-conf"

    # 1. Look in user XDG config directory (~/.config/vm-provisioner/site-conf)
    user_conf = Path.home() / ".config" / "vm-provisioner" / "site-conf"
    if user_conf.is_dir():
        return user_conf

    # 2. Look in current working directory (e.g. running from ~/Projects/vm-provisioner)
    cwd_conf = Path.cwd() / "site-conf"
    if cwd_conf.is_dir():
        return cwd_conf

    # 3. Look in detected repo root
    repo_conf = REPO_ROOT / "site-conf"
    if repo_conf.is_dir():
        return repo_conf

    return user_conf


def list_sites(repo_root: Path | None = None) -> list[str]:
    """Return sorted site profile directory names under site-conf/."""
    conf = site_conf_dir(repo_root)
    if not conf.is_dir():
        return []
    return sorted(d.name for d in conf.iterdir() if d.is_dir())


def resolve_site(cli_site: str | None = None, repo_root: Path | None = None) -> str:
    """Resolve a site profile name: CLI arg first, interactive menu otherwise."""
    conf = site_conf_dir(repo_root)

    # 1. Direct CLI argument provided
    if cli_site:
        if not SITE_ID_RE.match(cli_site):
            print(
                f"[-] Error: Invalid site ID '{cli_site}'. "
                "Use alphanumeric, hyphen, or underscore.",
                file=sys.stderr,
            )
            sys.exit(1)
        if not (conf / cli_site).is_dir():
            print(
                f"[-] Error: Site profile 'site-conf/{cli_site}' does not exist.",
                file=sys.stderr,
            )
            sys.exit(1)
        return cli_site

    # 2. Collect available site profiles
    if not conf.is_dir():
        print(
            f"[-] Error: Directory 'site-conf/' not found at {conf}.",
            file=sys.stderr,
        )
        sys.exit(1)

    sites = list_sites(repo_root)
    if not sites:
        print("[-] Error: No site profiles found in site-conf/.", file=sys.stderr)
        print(
            "    Create one with: admin/site-profile.sh <site>",
            file=sys.stderr,
        )
        sys.exit(1)

    # 3. Interactive menu fallback
    if not sys.stdin.isatty():
        print(
            "[-] Error: Site argument required in non-interactive environment.",
            file=sys.stderr,
        )
        sys.exit(1)

    print("Select a site profile:", file=sys.stderr)
    for idx, site in enumerate(sites, start=1):
        print(f"  {idx}) {site}", file=sys.stderr)

    while True:
        try:
            choice = input(f"Selection [1-{len(sites)}]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n[-] Aborted.", file=sys.stderr)
            sys.exit(1)
        if choice.isdigit() and 1 <= int(choice) <= len(sites):
            return sites[int(choice) - 1]
        print("[-] Invalid selection. Please choose a valid number.", file=sys.stderr)


def site_path(site: str, repo_root: Path | None = None) -> Path:
    """Return the validated directory path for a site profile."""
    if not SITE_ID_RE.match(site):
        print(f"[-] Error: Invalid site ID '{site}'.", file=sys.stderr)
        sys.exit(1)
    path = site_conf_dir(repo_root) / site
    if not path.is_dir():
        print(
            f"[-] Error: Site profile 'site-conf/{site}' does not exist.",
            file=sys.stderr,
        )
        sys.exit(1)
    return path
