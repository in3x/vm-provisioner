#!/usr/bin/env python3
"""Site profile loading and validation (TOML, stdlib tomllib on 3.11+).

Falls back to a minimal TOML-subset parser on Python 3.9/3.10 so the zipapp
still works there; the subset covers the flat key/value + [table] layout used
by conf/vm-provisioner.conf.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _parse_toml_subset(text: str) -> dict[str, Any]:
    """Minimal TOML subset parser for Python < 3.11 (no tomllib).

    Supports: comments, [table] headers, string/int/float/bool values, and
    inline arrays of scalars. Sufficient for vm-provisioner.conf.
    """

    def parse_value(raw: str) -> Any:
        raw = raw.strip()
        if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
            return raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        if raw.startswith("'") and raw.endswith("'") and len(raw) >= 2:
            return raw[1:-1]
        if raw.startswith("[") and raw.endswith("]"):
            inner = raw[1:-1].strip()
            if not inner:
                return []
            return [parse_value(p) for p in inner.split(",")]
        if raw in ("true", "false"):
            return raw == "true"
        try:
            return int(raw)
        except ValueError:
            pass
        try:
            return float(raw)
        except ValueError:
            pass
        return raw

    data: dict[str, Any] = {}
    current = data
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = data
            for part in line[1:-1].split("."):
                current = current.setdefault(part.strip(), {})
            continue
        if "=" in line:
            key, _, raw = line.partition("=")
            current[key.strip()] = parse_value(
                raw.split("#", 1)[0]
                if not raw.strip().startswith(('"', "'", "["))
                else raw
            )
    return data


def load_toml(path: Path) -> dict[str, Any]:
    if tomllib is not None:
        with open(path, "rb") as f:
            return tomllib.load(f)
    return _parse_toml_subset(path.read_text(encoding="utf-8"))


@dataclass
class SiteConfig:
    """Validated view over site-conf/<site>/vm-provisioner.conf + api-token."""

    site: str
    path: Path
    driver: str
    endpoint: str
    verify_ssl: bool
    timeout_sec: int
    pool: str
    dataset: str
    image_url: str
    image_sha256: str
    vm_name: str
    vcpus: int
    memory_mb: int
    disk_gb: int
    mac_address: str
    net_mode: str
    ip: str
    cidr: str
    gateway: str
    dns: list[str]
    disable_password_auth: bool
    enable_firewall: bool
    sparse: bool = True
    default_password: str = ""
    nic_attach: str = ""
    sr_name: str = ""
    admin_uid: int = 1000
    admin_gid: int = 1000
    packages: list[str] = field(
        default_factory=lambda: ["python3", "openssh-server", "ufw"]
    )
    ssh_keys: list[str] = field(default_factory=list)
    mounts: list[dict[str, str]] = field(default_factory=list)
    api_token: str = field(repr=False, default="")
    raw: dict[str, Any] = field(repr=False, default_factory=dict)

    @property
    def hostname(self) -> str:
        return self.vm_name

    @property
    def instance_id(self) -> str:
        return f"vm-provisioner-{self.site}-{self.vm_name}"


def load_site_config(site_dir: Path, site_name: str) -> SiteConfig:
    conf_path = site_dir / "vm-provisioner.conf"
    if not conf_path.is_file():
        raise FileNotFoundError(
            f"Missing {conf_path}. Run: admin/site-profile.sh {site_name}"
        )
    raw = load_toml(conf_path)

    hv = raw.get("hypervisor", {})
    st = raw.get("storage", {})
    img = raw.get("image", {})
    vm = raw.get("vm", {})
    net = raw.get("network", {})
    ssh = raw.get("ssh", {})
    mounts = raw.get("mounts", {})
    hard = raw.get("hardening", {})

    token_path = site_dir / "api-token"
    api_token = ""
    if token_path.is_file():
        api_token = token_path.read_text(encoding="utf-8").strip()

    cfg = SiteConfig(
        site=site_name,
        path=site_dir,
        driver=str(raw.get("driver", "truenas")),
        endpoint=str(hv.get("endpoint", "")),
        verify_ssl=bool(hv.get("verify_ssl", True)),
        timeout_sec=int(hv.get("timeout_sec", 30)),
        pool=str(st.get("pool", "tank")),
        dataset=str(st.get("dataset", "vms")),
        sparse=bool(st.get("sparse", True)),
        sr_name=str(st.get("sr_name", "")).strip(),
        admin_uid=int(vm.get("admin_uid", 1000)),
        admin_gid=int(vm.get("admin_gid", 1000)),
        image_url=str(img.get("url", "")),
        image_sha256=str(img.get("sha256", "")),
        vm_name=str(vm.get("name", f"{site_name}-vm")),
        vcpus=int(vm.get("vcpus", 2)),
        memory_mb=int(vm.get("memory_mb", 4096)),
        disk_gb=int(vm.get("disk_gb", 64)),
        mac_address=str(vm.get("mac_address", "")).lower(),
        net_mode=str(net.get("mode", "dhcp")),
        ip=str(net.get("ip", "")),
        cidr=str(net.get("cidr", "")).strip().lstrip("/"),
        gateway=str(net.get("gateway", "")),
        dns=[str(d) for d in net.get("dns", [])],
        nic_attach=str(net.get("nic_attach", "")).strip(),
        packages=[
            str(p)
            for p in raw.get("packages", {}).get(
                "include", ["python3", "openssh-server", "ufw"]
            )
        ],
        ssh_keys=[str(k) for k in ssh.get("authorized_keys", [])],
        mounts=[dict(m) for m in mounts.get("entries", [])],
        disable_password_auth=bool(hard.get("disable_password_auth", True)),
        enable_firewall=bool(hard.get("enable_firewall", True)),
        default_password=str(hard.get("default_password", "")).strip(),
        api_token=api_token,
        raw=raw,
    )
    validate_site_config(cfg)
    return cfg


def validate_site_config(cfg: SiteConfig) -> None:
    """Fail fast on unusable profiles; raise ValueError with a clear message."""
    problems: list[str] = []
    if cfg.driver not in ("truenas", "xcpng"):
        problems.append(f"driver must be 'truenas' or 'xcpng', got '{cfg.driver}'")
    if not cfg.endpoint.startswith(("http://", "https://")):
        problems.append(
            f"hypervisor.endpoint must be an http(s) URL, got '{cfg.endpoint}'"
        )
    if cfg.driver == "truenas" and not cfg.api_token:
        problems.append(
            f"site-conf/{cfg.site}/api-token is empty; create a TrueNAS API key "
            + "(System > API Keys) and store it there with chmod 600"
        )
    elif cfg.driver == "xcpng" and not cfg.api_token:
        problems.append(
            f"site-conf/{cfg.site}/api-token is empty; save root:password (or password) "
            + f"in site-conf/{cfg.site}/api-token with chmod 600"
        )
    if not cfg.image_url.startswith(("http://", "https://")):
        problems.append(f"image.url must be an http(s) URL, got '{cfg.image_url}'")
    if not cfg.image_sha256 or len(cfg.image_sha256) not in (64, 128):
        problems.append(
            "image.sha256 must be a 64-char hex SHA256 (Ubuntu/Fedora) or 128-char hex SHA512 (Debian) digest. "
            + f"Run: vm-provisioner get-image-hash {cfg.site}"
        )
    if not cfg.mac_address:
        problems.append("vm.mac_address is required (Netplan matches on MAC)")
    if cfg.net_mode == "static" and not cfg.ip:
        problems.append("network.ip is required when network.mode = 'static'")
    if cfg.admin_uid < 1000:
        problems.append(
            f"vm.admin_uid ({cfg.admin_uid}) must be >= 1000. UIDs 0-999 are reserved for Linux system daemons."
        )
    if cfg.vcpus < 1 or cfg.memory_mb < 256 or cfg.disk_gb < 8:
        problems.append(
            "vm sizing below minimum (vcpus>=1, memory_mb>=256, disk_gb>=8)"
        )
    if problems:
        raise ValueError(
            "Invalid site profile 'site-conf/{}':\n  - {}".format(
                cfg.site, "\n  - ".join(problems)
            )
        )
