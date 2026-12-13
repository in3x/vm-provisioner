#!/usr/bin/env python3
"""MAC address generation and network collision detection utilities.

Provides:
- Valid locally-administered / QEMU-standard MAC generation.
- Duplicate detection across existing site-conf/ profiles.
- Network ARP cache inspection (/proc/net/arp, ip neigh).
- Optional active ping probing to detect IP/MAC conflicts.
"""

from __future__ import annotations

import logging
import re
import secrets
import subprocess
from pathlib import Path

from .config import load_toml
from .site_resolver import list_sites, site_conf_dir

log = logging.getLogger(__name__)

MAC_RE = re.compile(r"^([0-9a-fA-F]{2}[:-]){5}([0-9a-fA-F]{2})$")
DEFAULT_PREFIX = "52:54:00"  # QEMU / KVM standard prefix


def is_valid_mac(mac: str) -> bool:
    """Return True if mac is a valid 6-octet hexadecimal MAC address."""
    return bool(MAC_RE.match(mac.strip()))


def normalize_mac(mac: str) -> str:
    """Format MAC to lower-case with colon separators."""
    cleaned = mac.strip().lower().replace("-", ":")
    return cleaned


def generate_mac(prefix: str = DEFAULT_PREFIX) -> str:
    """Generate a random unicast MAC address with the given prefix."""
    prefix_clean = normalize_mac(prefix).rstrip(":")
    octets = prefix_clean.split(":")
    needed = 6 - len(octets)
    if needed <= 0 or needed > 5:
        raise ValueError(
            f"Invalid prefix '{prefix}'. Must be 1 to 5 octets (e.g. '52:54:00')."
        )

    # If generating full 6 octets without prefix, ensure Unicast & Locally Administered bits:
    if len(octets) == 1:
        first_byte = (int(octets[0], 16) | 0x02) & 0xFE
        octets[0] = f"{first_byte:02x}"

    rand_bytes = secrets.token_bytes(needed)
    suffix = ":".join(f"{b:02x}" for b in rand_bytes)
    return f"{':'.join(octets)}:{suffix}"


def get_active_network_macs() -> dict[str, str]:
    """Parse local ARP table and ip neigh cache.

    Returns:
        dict mapping lower-case MAC -> IP address.
    """
    macs: dict[str, str] = {}

    # 1. Parse /proc/net/arp (fast, zero subprocess)
    arp_file = Path("/proc/net/arp")
    if arp_file.is_file():
        try:
            for line in arp_file.read_text(encoding="utf-8").splitlines()[1:]:
                parts = line.split()
                if len(parts) >= 4:
                    ip, _, _, mac = parts[:4]
                    mac_clean = normalize_mac(mac)
                    if is_valid_mac(mac_clean) and mac_clean != "00:00:00:00:00:00":
                        macs[mac_clean] = ip
        except OSError:
            pass

    # 2. Parse `ip neigh show` as fallback/supplement
    try:
        res = subprocess.run(
            ["ip", "neigh", "show"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                parts = line.split()
                if "lladdr" in parts:
                    idx = parts.index("lladdr")
                    if idx + 1 < len(parts):
                        ip = parts[0]
                        mac = normalize_mac(parts[idx + 1])
                        if is_valid_mac(mac) and mac != "00:00:00:00:00:00":
                            macs[mac] = ip
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        pass

    return macs


def sweep_subnet_ips(subnet_prefix: str, max_workers: int = 64) -> None:
    """Send rapid parallel ICMP echo requests across a /24 subnet to refresh ARP tables."""
    from concurrent.futures import ThreadPoolExecutor

    def ping_one(i: int) -> None:
        try:
            subprocess.run(
                ["ping", "-c", "1", "-W", "1", f"{subnet_prefix}.{i}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except (subprocess.SubprocessError, OSError):
            pass

    try:
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            list(ex.map(ping_one, range(1, 255)))
    except (OSError, RuntimeError) as exc:
        log.debug("Subnet sweep error: %s", exc)


def probe_ip_mac(ip: str) -> str | None:
    """Send a single ICMP ping to refresh ARP cache, then check who answers.

    Returns the responding MAC address, or None if no response / no ARP entry.
    """
    if not ip:
        return None
    try:
        subprocess.run(
            ["ping", "-c", "1", "-W", "1", ip],
            capture_output=True,
            check=False,
            timeout=3,
        )
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        pass

    active = get_active_network_macs()
    for mac, active_ip in active.items():
        if active_ip == ip:
            return mac
    return None


def collect_profile_macs(repo_root: Path | None = None) -> dict[str, str]:
    """Scan all site-conf/*/vm-provisioner.conf and return {site: mac_address}."""
    conf_dir = site_conf_dir(repo_root)
    mac_map: dict[str, str] = {}
    for site in list_sites(repo_root):
        conf_file = conf_dir / site / "vm-provisioner.conf"
        if conf_file.is_file():
            try:
                data = load_toml(conf_file)
                mac = data.get("vm", {}).get("mac_address")
                if mac and isinstance(mac, str) and is_valid_mac(mac):
                    mac_map[site] = normalize_mac(mac)
            except (OSError, KeyError, ValueError) as exc:
                log.debug("Skipping invalid profile %s: %s", conf_file, exc)
    return mac_map


def generate_unique_mac(
    existing_macs: set[str] | None = None,
    prefix: str = DEFAULT_PREFIX,
    repo_root: Path | None = None,
    max_attempts: int = 100,
) -> str:
    """Generate a MAC address that does not collide with profiles or active network hosts."""
    known = set(existing_macs or set())

    # Add all existing profile MACs
    for mac in collect_profile_macs(repo_root).values():
        known.add(mac)

    # Add all currently active network MACs from ARP cache
    for mac in get_active_network_macs():
        known.add(mac)

    for _ in range(max_attempts):
        cand = generate_mac(prefix)
        if cand not in known:
            return cand
    raise RuntimeError(f"Failed to generate unique MAC after {max_attempts} attempts.")


def check_mac_collisions(
    target_mac: str,
    target_site: str | None = None,
    target_ip: str | None = None,
    repo_root: Path | None = None,
    driver: object | None = None,
) -> list[str]:
    """Verify target_mac is available: across profiles, ARP cache, and hypervisor.

    Returns a list of conflict warning messages. An empty list indicates no
    conflicts were detected.
    """
    conflicts: list[str] = []
    norm = normalize_mac(target_mac)

    if not is_valid_mac(norm):
        return [f"'{target_mac}' is not a valid 6-octet hexadecimal MAC address."]

    # 1. Collision check across site profiles
    profile_macs = collect_profile_macs(repo_root)
    for site, mac in profile_macs.items():
        if site != target_site and mac == norm:
            conflicts.append(f"Collision with site-conf/{site}: already uses MAC {mac}")

    # 2. Check local network ARP cache
    active_macs = get_active_network_macs()
    if norm in active_macs:
        ip = active_macs[norm]
        conflicts.append(
            f"MAC {norm} is currently ACTIVE on the local network (bound to IP {ip})"
        )

    # 3. If a static IP is configured, probe it to see if another device is using it
    if target_ip:
        owner_mac = probe_ip_mac(target_ip)
        if owner_mac and owner_mac != norm:
            conflicts.append(
                f"Static IP {target_ip} is currently responding on the network with a different MAC ({owner_mac})"
            )

    # 4. Hypervisor collision check (if driver provides check_mac_in_use)
    if driver is not None and hasattr(driver, "check_mac_in_use"):
        try:
            hv_owner = driver.check_mac_in_use(norm)
            if hv_owner:
                conflicts.append(
                    f"MAC {norm} is already registered on hypervisor by {hv_owner}"
                )
        except (RuntimeError, OSError) as exc:
            log.debug("Hypervisor MAC check skipped: %s", exc)

    return conflicts
