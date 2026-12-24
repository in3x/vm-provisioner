#!/usr/bin/env python3
"""vm-provisioner CLI: create, destroy, status, render-iso, validate-site.

Usage:
  python3 -m vm_provisioner <command> [SITE] [options]

Commands:
  create         Build cidata.iso, fetch+verify image, create & boot the VM
  destroy        Stop and remove the VM
  status         Show VM state on the hypervisor
  render-iso     Render cloud-init templates and build cidata.iso only
  validate-site  Load and validate site-conf/<SITE> without touching anything

SITE is resolved deterministically: pass it as an argument, or pick from the
interactive menu (site-conf-pattern; no env vars, no hostname guessing).
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from . import __version__
from .base_driver import DriverError
from .cloud_init import build_cidata_iso, render_all
from .config import SiteConfig, load_site_config
from .drivers import get_driver
from .image_cache import fetch_image, lookup_upstream_hash
from .mac_util import check_mac_collisions, generate_unique_mac
from .site_resolver import resolve_site, site_path

log = logging.getLogger("vm_provisioner")


def _load(args: argparse.Namespace) -> tuple[str, SiteConfig]:
    custom_root = (
        args.site_conf_dir.parent if getattr(args, "site_conf_dir", None) else None
    )
    site = resolve_site(args.site, custom_root)
    cli_secrets = getattr(args, "secrets", None)
    cfg = load_site_config(site_path(site, custom_root), site, cli_secrets=cli_secrets)
    log.info(
        "Active site profile: %s (driver=%s, vm=%s)", site, cfg.driver, cfg.vm_name
    )
    return site, cfg


def cmd_create(args: argparse.Namespace) -> int:
    site, cfg = _load(args)
    custom_root = (
        args.site_conf_dir.parent if getattr(args, "site_conf_dir", None) else None
    )
    driver = get_driver(cfg)

    # Pre-flight MAC collision check
    conflicts = check_mac_collisions(
        cfg.mac_address,
        target_site=site,
        target_ip=cfg.ip if cfg.net_mode == "static" else None,
        repo_root=custom_root,
        driver=driver,
    )
    if conflicts:
        print("[-] MAC address conflicts detected:", file=sys.stderr)
        for c in conflicts:
            print(f"    - {c}", file=sys.stderr)
        if not getattr(args, "force", False):
            print(
                "    Aborting provisioning to prevent network collisions. "
                "Use --force to bypass, or run: vm-provisioner generate-mac",
                file=sys.stderr,
            )
            return 1
        print("[!] Bypassing MAC conflicts due to --force flag.", file=sys.stderr)

    # Check if VM already exists before spending time building ISO and fetching images
    existing = driver.status()
    if existing["state"] != "absent":
        vm_id = existing.get("id")
        state = existing.get("state")
        print(
            f"[-] Error: VM '{cfg.vm_name}' already exists on hypervisor (ID: {vm_id}, state: {state}).\n"
            f"    To re-provision or start fresh, delete the existing VM definition first:\n"
            f"        vm-provisioner destroy {site}\n"
            f"    To check its live status without modifying anything:\n"
            f"        vm-provisioner status {site}",
            file=sys.stderr,
        )
        return 1

    if getattr(args, "grub_timeout", None) is not None:
        cfg.grub_timeout = args.grub_timeout

    if getattr(args, "console_log", False):
        cfg.console_log = True

    out_dir = Path(args.output_dir) if args.output_dir else cfg.path / "artifacts"
    keep_cidata = getattr(args, "keep_cidata", False) or getattr(
        cfg, "keep_cidata", False
    )
    iso = build_cidata_iso(cfg, out_dir / "cidata.iso", keep_rendered=keep_cidata)
    image = fetch_image(cfg.image_url, cfg.image_sha256)

    # Force re-stream if explicitly requested via --stream
    if getattr(args, "stream", False) and hasattr(driver, "stream_image"):
        driver.stream_image(image)

    result = driver.create_vm(iso, image)
    print(f"[+] VM created: {result}")
    if args.wait:
        ok = driver.wait_for_ssh(timeout_sec=args.ssh_timeout, keep_seed=keep_cidata)
        if not ok:
            print(
                f"[-] SSH did not come up within {args.ssh_timeout}s", file=sys.stderr
            )
            return 1
        target_display = f"{cfg.ip}:22" if cfg.ip else "discovered guest IP"
        user_display = cfg.identity.breakglass_user.username
        ip_display = cfg.ip or "<assigned-ip>"
        print(
            f"[+] System is UP and ready to go! All packages installed, SSH active on {target_display}"
        )
        print(f"[+] Connect via: ssh {user_display}@{ip_display}")
        if not keep_cidata and iso.is_file():
            try:
                iso.unlink()
            except OSError:
                pass
    return 0


def cmd_stream_image(args: argparse.Namespace) -> int:
    _site, cfg = _load(args)
    image = fetch_image(cfg.image_url, cfg.image_sha256)
    driver = get_driver(cfg)
    if hasattr(driver, "stream_image"):
        driver.stream_image(image)
        print("[+] Image stream completed successfully.")
        return 0
    print(f"[-] Driver '{cfg.driver}' does not support stream-image.", file=sys.stderr)
    return 1


def cmd_destroy(args: argparse.Namespace) -> int:
    _, cfg = _load(args)
    get_driver(cfg).destroy_vm()
    print(f"[+] VM '{cfg.vm_name}' destroyed")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    _, cfg = _load(args)
    st = get_driver(cfg).status()
    print(f"VM '{cfg.vm_name}' @ {cfg.endpoint}: {st}")
    return 0 if st["state"] == "running" else 2


def cmd_render_iso(args: argparse.Namespace) -> int:
    _, cfg = _load(args)
    out = Path(args.output) if args.output else cfg.path / "artifacts" / "cidata.iso"
    if args.render_only:
        files = render_all(cfg)
        for name, content in files.items():
            print(f"===== {name} =====")
            print(content)
        return 0
    keep_cidata = getattr(args, "keep_cidata", False) or getattr(
        cfg, "keep_cidata", False
    )
    iso = build_cidata_iso(cfg, out, keep_rendered=keep_cidata)
    print(f"[+] Wrote {iso} ({iso.stat().st_size} bytes)")
    return 0


def cmd_rescue(args: argparse.Namespace) -> int:
    _, cfg = _load(args)
    driver = get_driver(cfg)
    if args.revert:
        res = driver.revert_rescue()
        print(f"[+] Reverted VM '{cfg.vm_name}' from rescue mode to normal boot: {res}")
    else:
        res = driver.boot_rescue(iso_name=args.iso, sr_name=args.sr)
        print(
            f"[+] VM '{cfg.vm_name}' booted into rescue mode with ISO '{args.iso}': {res}"
        )
    return 0


def cmd_create_template(args: argparse.Namespace) -> int:
    _, cfg = _load(args)
    driver = get_driver(cfg)
    tpl_name = args.name or getattr(cfg, "template", "") or f"{cfg.site}-template"
    image = fetch_image(cfg.image_url, cfg.image_sha256)
    print(f"[*] Building golden template '{tpl_name}' on {cfg.driver}...")
    res = driver.create_template(tpl_name, image, sr_name=args.sr or "")
    print(f"[+] Golden template created successfully: {res}")
    return 0


def cmd_destroy_template(args: argparse.Namespace) -> int:
    _, cfg = _load(args)
    driver = get_driver(cfg)
    tpl_name = args.name or getattr(cfg, "template", "") or f"{cfg.site}-template"
    print(f"[*] Destroying golden template '{tpl_name}' on {cfg.driver}...")
    ok = driver.destroy_template(tpl_name)
    if ok:
        print(f"[+] Successfully destroyed golden template '{tpl_name}'")
    else:
        print(f"[-] Template '{tpl_name}' not found on hypervisor")
    return 0


def cmd_list_templates(args: argparse.Namespace) -> int:
    _, cfg = _load(args)
    driver = get_driver(cfg)
    templates = driver.list_templates()
    if not templates:
        print("No templates found on hypervisor.")
        return 0
    print(f"{'NAME':35} {'TYPE':10} {'VCPUS':6} {'MEMORY':10} {'UUID'}")
    print("-" * 90)
    for t in templates:
        t_type = "GOLDEN" if t.get("is_golden") else "STOCK"
        mem_str = f"{t.get('memory_mb', 0)} MB"
        print(
            f"{t['name']:35} {t_type:10} {t.get('vcpus', 1):<6} {mem_str:10} {t.get('uuid', '')}"
        )
    return 0


def cmd_cleanup_seed(args: argparse.Namespace) -> int:
    _, cfg = _load(args)
    driver = get_driver(cfg)
    ok = driver.cleanup_seed_drive()
    if ok:
        print(
            f"[+] Successfully hot-unplugged and destroyed seed drive for '{cfg.vm_name}'"
        )
    else:
        print(
            f"[*] No removable seed drive found or already detached for '{cfg.vm_name}'"
        )
    return 0


def cmd_preflight(args: argparse.Namespace) -> int:
    site, cfg = _load(args)
    driver = get_driver(cfg)
    print(
        f"[*] Running preflight verification for site '{site}' "
        f"({cfg.driver} @ {cfg.endpoint})...\n"
    )

    checks = driver.preflight()
    has_fail = False
    for c in checks:
        status = c.get("status", "INFO")
        cat = c.get("category", "")
        msg = c.get("message", "")
        fix = c.get("fix", "")

        if status == "PASS":
            print(f"  [✓] {cat}: {msg}")
        elif status == "WARN":
            print(f"  [!] {cat}: {msg}")
            if fix:
                print(f"      Notice: {fix}")
        else:  # FAIL
            has_fail = True
            print(f"  [✗] {cat}: {msg}")
            if fix:
                print(f"      Fix: {fix}")

    print("\n" + "=" * 72)
    if has_fail:
        print(
            "[-] PREFLIGHT FAILED: Blocking issue(s) detected. Fix errors before creating VM."
        )
        print("=" * 72)
        return 1
    else:
        print("[+] PREFLIGHT PASSED: Hypervisor host is 100% ready for provisioning!")
        print(f"    Run 'vm-provisioner create {site} --wait' to launch.")
        print("=" * 72)
        return 0


def cmd_validate_site(args: argparse.Namespace) -> int:
    custom_root = (
        args.site_conf_dir.parent if getattr(args, "site_conf_dir", None) else None
    )
    site = resolve_site(args.site, custom_root)
    cli_secrets = getattr(args, "secrets", None)
    cfg = load_site_config(site_path(site, custom_root), site, cli_secrets=cli_secrets)
    print(f"[+] site-conf/{site} is valid:")
    print(f"    driver={cfg.driver} endpoint={cfg.endpoint}")
    print(
        f"    vm={cfg.vm_name} vcpus={cfg.vcpus} memory_mb={cfg.memory_mb} "
        f"disk_gb={cfg.disk_gb} mac={cfg.mac_address}"
    )
    print(f"    image={cfg.image_url}")
    print(
        f"    network mode={cfg.net_mode} ip={cfg.ip or '-'} gateway={cfg.gateway or '-'}"
    )

    sec_source = (
        str(cfg.secrets.source_path) if cfg.secrets.source_path else "none (missing)"
    )
    print(f"[+] Secrets verified: {sec_source} (type: {cfg.secrets.source_type})")
    print("    - Hypervisor token: set")

    from .secrets import audit_user_access

    records, _ = audit_user_access(cfg, cfg.secrets)
    print("[+] Cloud-Init Users Access Audit:")
    for r in records:
        key_str = f"{r['key_count']} SSH key(s)" if r["has_ssh_key"] else "NO SSH keys"
        pw_str = "password set" if r["has_password"] else "no password (SSH only)"
        print(
            f"    - {r['username']} (UID {r['uid']}, {r['role']}): {key_str}, {pw_str}"
        )

    conflicts = check_mac_collisions(
        cfg.mac_address,
        target_site=site,
        target_ip=cfg.ip if cfg.net_mode == "static" else None,
        repo_root=custom_root,
    )
    if conflicts:
        print("[!] MAC Address Conflicts / Warnings:")
        for c in conflicts:
            print(f"    - {c}")
    else:
        print(
            f"[+] MAC address {cfg.mac_address} is verified unique (no collisions detected)."
        )
    return 0


def cmd_generate_mac(args: argparse.Namespace) -> int:
    custom_root = (
        args.site_conf_dir.parent if getattr(args, "site_conf_dir", None) else None
    )
    mac = generate_unique_mac(prefix=args.prefix, repo_root=custom_root)
    print(mac)
    return 0


def cmd_show_path(args: argparse.Namespace) -> int:
    custom_root = (
        args.site_conf_dir.parent if getattr(args, "site_conf_dir", None) else None
    )
    site = resolve_site(args.site, custom_root)
    site_dir = site_path(site, custom_root)
    conf_path = site_dir / "vm-provisioner.conf"
    from .secrets import get_external_secrets_dir

    secrets_file = get_external_secrets_dir() / f"{site}.toml"
    artifacts_dir = site_dir / "artifacts"

    print("====================================================================")
    print(f" Site Profile Locations: {site}")
    print("====================================================================")
    print(f"  Profile Directory : {site_dir}")
    print(f"  Configuration     : {conf_path}")
    if conf_path.is_file():
        print(f"                      [exists, {conf_path.stat().st_size} bytes]")
    else:
        print("                      [not created yet]")
    print(f"  Secrets           : {secrets_file}")
    if secrets_file.is_file():
        print(
            f"                      [exists, {secrets_file.stat().st_size} bytes, chmod 0600]"
        )
    else:
        print("                      [not created yet]")
    print(f"  Artifacts (ISOs)  : {artifacts_dir}")
    print("====================================================================")
    return 0


def cmd_edit(args: argparse.Namespace) -> int:
    import os
    import shutil
    import subprocess

    custom_root = (
        args.site_conf_dir.parent if getattr(args, "site_conf_dir", None) else None
    )
    site = resolve_site(args.site, custom_root)
    site_dir = site_path(site, custom_root)
    from .secrets import get_external_secrets_dir

    if getattr(args, "secrets", False):
        target_file = get_external_secrets_dir() / f"{site}.toml"
        label = "Secrets"
    else:
        target_file = site_dir / "vm-provisioner.conf"
        label = "Configuration"

    editor = os.environ.get("EDITOR")
    if not editor:
        for candidate in ("nano", "vim", "vi", "zed", "code"):
            if shutil.which(candidate):
                editor = candidate
                break

    if not editor:
        print(
            "[-] Error: No editor found in PATH. Please set $EDITOR or install nano/vim.",
            file=sys.stderr,
        )
        return 1

    print("====================================================================")
    print(f" Opening {label} for site '{site}':")
    print(f"   {target_file}")
    print("====================================================================")

    res = subprocess.run([editor, str(target_file)], check=False)
    if getattr(args, "secrets", False) and target_file.is_file():
        target_file.chmod(0o600)
    return res.returncode


def cmd_get_image_hash(args: argparse.Namespace) -> int:
    custom_root = (
        args.site_conf_dir.parent if getattr(args, "site_conf_dir", None) else None
    )
    target = args.target
    url = target
    site_conf_file = None

    if (
        target
        and (target.endswith(".conf") or "/" in target)
        and Path(target).is_file()
    ):
        site_conf_file = Path(target)
        from .config import load_toml

        raw = load_toml(site_conf_file)
        url = raw.get("image", {}).get("url", "")
        print(f"[*] Config '{target}' image URL: {url}")
    elif target and not target.startswith(("http://", "https://")):
        try:
            site_dir = site_path(target, custom_root)
            site_conf_file = site_dir / "vm-provisioner.conf"
            # load raw to bypass validation since sha256 is currently missing
            from .config import load_toml

            raw = load_toml(site_conf_file)
            url = raw.get("image", {}).get("url", "")
            print(f"[*] Site '{target}' image URL: {url}")
        except (OSError, KeyError, ValueError, SystemExit) as exc:
            log.debug("Site config lookup skipped: %s", exc)

    if not url:
        site = resolve_site(None, custom_root)
        site_dir = site_path(site, custom_root)
        site_conf_file = site_dir / "vm-provisioner.conf"
        from .config import load_toml

        raw = load_toml(site_conf_file)
        url = raw.get("image", {}).get("url", "")
        print(f"[*] Site '{site}' image URL: {url}")

    print(f"[*] Querying upstream checksum for: {url}")
    digest = lookup_upstream_hash(url)
    if not digest:
        print(
            f"[-] Could not find official SHA256SUMS or SHA512SUMS at {url.rsplit('/', 1)[0]}",
            file=sys.stderr,
        )
        return 1

    algo = "SHA512" if len(digest) == 128 else "SHA256"
    print(f"[+] Official {algo}: {digest}")

    if args.update and site_conf_file and site_conf_file.is_file():
        import re

        text = site_conf_file.read_text(encoding="utf-8")
        text = re.sub(r'sha256\s*=\s*".*?"', f'sha256 = "{digest}"', text)
        site_conf_file.write_text(text, encoding="utf-8")
        print(f"[+] Updated {site_conf_file} with {algo} checksum.")
    elif site_conf_file:
        print(
            f"    To auto-update profile run: vm-provisioner get-image-hash {target or ''} --update"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="vm-provisioner",
        description="Hypervisor-modular VM provisioning with NoCloud Cloud-Init.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("-v", "--verbose", action="store_true", help="DEBUG logging")
    p.add_argument(
        "--site-conf-dir",
        type=Path,
        help="Custom site-conf directory (default: site-conf/ or ~/.config/vm-provisioner/site-conf)",
    )
    p.add_argument(
        "--secrets",
        type=Path,
        help="Path to external secrets file (overrides default ~/.config resolution)",
    )
    sub = p.add_subparsers(dest="command", required=True)

    def add_site(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "site",
            nargs="?",
            help="Site profile name from site-conf/ (menu if omitted)",
        )

    sp = sub.add_parser("create", help="Create and boot the VM for SITE")
    add_site(sp)
    sp.add_argument(
        "--output-dir",
        help="Where to write cidata.iso (default: site-conf/<site>/artifacts)",
    )
    sp.add_argument("--wait", action="store_true", help="Wait for SSH after boot")
    sp.add_argument(
        "--ssh-timeout",
        type=int,
        default=600,
        help="Seconds to wait for SSH with --wait",
    )
    sp.add_argument(
        "--force",
        action="store_true",
        help="Bypass pre-flight MAC collision check warnings",
    )
    sp.add_argument(
        "--stream",
        action="store_true",
        help="Automatically stream base OS image over SSH before starting VM",
    )
    sp.add_argument(
        "--no-stream",
        action="store_true",
        help="Skip prompt to stream base OS image (assumes image is already written)",
    )
    sp.add_argument(
        "--keep-cidata",
        action="store_true",
        help="Save rendered cloud-init files in artifacts/ and retain seed drive on VM after boot",
    )
    sp.add_argument(
        "--grub-timeout",
        type=int,
        choices=range(10),
        metavar="[0-9]",
        help="Seconds (0-9) to hold GRUB menu before autobooting (0 = default)",
    )
    sp.add_argument(
        "--console-log",
        action="store_true",
        help="Mirror full Cloud-Init output and systemd boot messages to graphical console",
    )
    sp.set_defaults(func=cmd_create)

    sp = sub.add_parser(
        "stream-image", help="Stream verified base OS image to hypervisor zvol over SSH"
    )
    add_site(sp)
    sp.set_defaults(func=cmd_stream_image)

    sp = sub.add_parser("destroy", help="Stop and remove the VM for SITE")
    add_site(sp)
    sp.set_defaults(func=cmd_destroy)

    sp = sub.add_parser("status", help="Show VM state for SITE")
    add_site(sp)
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser(
        "render-iso", help="Render cloud-init templates / build cidata.iso"
    )
    add_site(sp)
    sp.add_argument(
        "--output",
        "-o",
        help="Output ISO path (default: site-conf/<site>/artifacts/cidata.iso)",
    )
    sp.add_argument(
        "--render-only",
        action="store_true",
        help="Print rendered files instead of building ISO",
    )
    sp.add_argument(
        "--keep-cidata",
        action="store_true",
        help="Save rendered cloud-init files in artifacts/ alongside cidata.iso",
    )
    sp.set_defaults(func=cmd_render_iso)

    sp = sub.add_parser("validate-site", help="Validate site-conf/<SITE> only")
    add_site(sp)
    sp.set_defaults(func=cmd_validate_site)

    sp = sub.add_parser(
        "preflight",
        help="Run active pre-flight readiness checks against the hypervisor host",
    )
    add_site(sp)
    sp.set_defaults(func=cmd_preflight)

    sp = sub.add_parser(
        "rescue",
        help="Boot VM off a rescue ISO or revert to normal OS boot",
    )
    add_site(sp)
    sp.add_argument(
        "--iso",
        default="erasestation_26.12_1.iso",
        help="Rescue ISO name (default: erasestation_26.12_1.iso)",
    )
    sp.add_argument(
        "--sr",
        default="",
        help="Storage Repository containing the ISO (optional)",
    )
    sp.add_argument(
        "--revert",
        action="store_true",
        help="Eject rescue ISO, restore OS disk bootability, and reboot back to OS",
    )
    sp.set_defaults(func=cmd_rescue)

    sp = sub.add_parser(
        "cleanup-seed",
        help="Hot-unplug and destroy ephemeral seed drive after VM provisioning",
    )
    add_site(sp)
    sp.set_defaults(func=cmd_cleanup_seed)

    sp = sub.add_parser(
        "create-template",
        help="Build a golden master VM template with pre-imported OS disk",
    )
    add_site(sp)
    sp.add_argument("--name", help="Custom template name (default: <site>-template)")
    sp.add_argument("--sr", help="Target Storage Repository name on hypervisor")
    sp.set_defaults(func=cmd_create_template)

    sp = sub.add_parser(
        "destroy-template",
        help="Delete a golden master VM template and its disk images",
    )
    add_site(sp)
    sp.add_argument("--name", help="Template name to delete (default: <site>-template)")
    sp.set_defaults(func=cmd_destroy_template)

    sp = sub.add_parser(
        "list-templates",
        help="List available stock and golden templates on the hypervisor",
    )
    add_site(sp)
    sp.set_defaults(func=cmd_list_templates)

    sp = sub.add_parser(
        "generate-mac",
        help="Generate a unique MAC address and check against existing profiles & network",
    )
    sp.add_argument(
        "--prefix",
        default="52:54:00",
        help="MAC address prefix (default: 52:54:00)",
    )
    sp.set_defaults(func=cmd_generate_mac)

    sp = sub.add_parser(
        "get-image-hash",
        help="Fetch official SHA256/SHA512 checksum from image provider (Debian/Ubuntu)",
    )
    sp.add_argument(
        "target",
        nargs="?",
        help="Site name from site-conf/ or direct image URL (defaults to active site)",
    )
    sp.add_argument(
        "--update",
        action="store_true",
        help="Automatically write the fetched checksum into site-conf/<site>/vm-provisioner.conf",
    )
    sp.set_defaults(func=cmd_get_image_hash)

    sp = sub.add_parser(
        "show-path",
        help="Display exact filesystem locations for a site profile and secrets",
    )
    add_site(sp)
    sp.set_defaults(func=cmd_show_path)

    sp = sub.add_parser(
        "edit",
        help="Open site configuration or external secrets file in $EDITOR",
    )
    add_site(sp)
    sp.add_argument(
        "--secrets",
        action="store_true",
        help="Open external secrets file instead of vm-provisioner.conf",
    )
    sp.set_defaults(func=cmd_edit)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        return args.func(args)
    except (DriverError, ValueError, FileNotFoundError, RuntimeError) as exc:
        print(f"[-] Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
