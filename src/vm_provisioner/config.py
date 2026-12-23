#!/usr/bin/env python3
"""Site profile loading and validation (TOML, stdlib tomllib on 3.11+).

Falls back to a minimal TOML-subset parser on Python 3.9/3.10 so the zipapp
still works there; the subset covers the flat key/value + [table] layout used
by conf/vm-provisioner.conf.
"""

from __future__ import annotations

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:
    tomllib = None
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .secrets import (
    SecretsConfig,
    audit_user_access,
    load_secrets,
    verify_file_permissions,
)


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


def normalize_mount(entry: Any) -> dict[str, str]:
    """Normalize a mount definition supporting traditional fstab aliases and formats.

    Supported aliases:
    - Source: source, filesystem, file_system, fs, device, spec
    - Target: target, mounted, mounted_on, mount_point, mountpoint, dir, path, destination
    - FS Type: fstype, fs_type, type, vfstype (default: "nfs")
    - Options: options, opts (default: "defaults,_netdev")
    """
    if isinstance(entry, str):
        parts = entry.strip().split()
        if len(parts) >= 2:
            src = parts[0]
            tgt = parts[1]
            fstype = parts[2] if len(parts) > 2 else "nfs"
            opts = parts[3] if len(parts) > 3 else "defaults,_netdev"
        else:
            src = entry.strip()
            tgt = ""
            fstype = "nfs"
            opts = "defaults,_netdev"
    elif isinstance(entry, (list, tuple)):
        src = str(entry[0]) if len(entry) > 0 else ""
        tgt = str(entry[1]) if len(entry) > 1 else ""
        fstype = str(entry[2]) if len(entry) > 2 else "nfs"
        opts = str(entry[3]) if len(entry) > 3 else "defaults,_netdev"
    elif isinstance(entry, dict):
        src = str(
            entry.get("source")
            or entry.get("filesystem")
            or entry.get("file_system")
            or entry.get("fs")
            or entry.get("device")
            or entry.get("spec")
            or ""
        ).strip()
        tgt = str(
            entry.get("target")
            or entry.get("mounted")
            or entry.get("mounted_on")
            or entry.get("mount_point")
            or entry.get("mountpoint")
            or entry.get("dir")
            or entry.get("path")
            or entry.get("destination")
            or ""
        ).strip()
        fstype = str(
            entry.get("fstype")
            or entry.get("fs_type")
            or entry.get("type")
            or entry.get("vfstype")
            or "nfs"
        ).strip()
        opts = str(
            entry.get("options") or entry.get("opts") or "defaults,_netdev"
        ).strip()
    else:
        src, tgt, fstype, opts = "", "", "nfs", "defaults,_netdev"

    return {
        "source": src,
        "filesystem": src,
        "target": tgt,
        "mounted": tgt,
        "mounted_on": tgt,
        "mount_point": tgt,
        "fstype": fstype,
        "fs_type": fstype,
        "options": opts,
        "opts": opts,
    }


@dataclass
class BreakGlassUser:
    username: str = "admin"
    uid: int = 1000
    gid: int = 1000
    homedir: str = "/usr/local/home/admin"
    ssh_authorized_keys: list[str] = field(default_factory=list)
    groups: list[str] = field(
        default_factory=lambda: ["sudo", "systemd-journal", "adm"]
    )


@dataclass
class LocalUser:
    username: str
    uid: int
    gid: int
    sudo: bool = False
    shell: str = "/bin/bash"
    homedir: str = ""
    ssh_authorized_keys: list[str] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.homedir:
            self.homedir = f"/home/{self.username}"


@dataclass
class JumpCloudConfig:
    connect_key: str = ""


@dataclass
class IdentityConfig:
    provider: str = "none"  # "none" | "jumpcloud" | "sssd"
    breakglass_user: BreakGlassUser = field(default_factory=BreakGlassUser)
    local_users: list[LocalUser] = field(default_factory=list)
    jumpcloud: JumpCloudConfig = field(default_factory=JumpCloudConfig)


@dataclass
class HomeStorageConfig:
    use_autofs: bool = False
    nfs_home_export: str = ""
    autofs_timeout: int = 300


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
    template: str = ""
    storage_encrypt: bool = False
    keep_cidata: bool = False
    grub_timeout: int = 0
    console_log: bool = False
    identity: IdentityConfig = field(default_factory=IdentityConfig)
    home_storage: HomeStorageConfig = field(default_factory=HomeStorageConfig)
    packages: list[str] = field(
        default_factory=lambda: ["python3", "openssh-server", "ufw"]
    )
    ssh_keys: list[str] = field(default_factory=list)
    mounts: list[dict[str, str]] = field(default_factory=list)
    api_token: str = field(repr=False, default="")
    secrets: SecretsConfig = field(default_factory=lambda: SecretsConfig(site=""))
    raw: dict[str, Any] = field(repr=False, default_factory=dict)

    @property
    def hostname(self) -> str:
        return self.vm_name

    @property
    def instance_id(self) -> str:
        return f"vm-provisioner-{self.site}-{self.vm_name}"


def load_site_config(
    site_dir: Path,
    site_name: str,
    cli_secrets: Path | None = None,
) -> SiteConfig:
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

    sec_config = load_secrets(
        site_name,
        cli_path=cli_secrets,
        site_dir=site_dir,
        enforce_permissions=False,
    )
    api_token = sec_config.hypervisor_token or api_token
    default_password = (
        sec_config.default_password or str(hard.get("default_password", "")).strip()
    )

    # Parse identity (Stage 1 / Stage 2 schema)
    ident_raw = raw.get("identity", {})
    provider = str(ident_raw.get("provider", "none"))

    bg_raw = ident_raw.get("breakglass_user", {})
    bg_user = str(bg_raw.get("username", vm.get("admin_user", "admin")))
    bg_uid = int(bg_raw.get("uid", 1000))
    bg_gid = int(bg_raw.get("gid", 1000))
    bg_homedir = str(bg_raw.get("homedir", f"/usr/local/home/{bg_user}"))
    bg_keys = [
        str(k)
        for k in (bg_raw.get("ssh_authorized_keys") or ssh.get("authorized_keys", []))
    ]
    bg_groups = [
        str(g)
        for g in bg_raw.get(
            "groups", vm.get("admin_groups", ["sudo", "systemd-journal", "adm"])
        )
    ]
    breakglass = BreakGlassUser(
        username=bg_user,
        uid=bg_uid,
        gid=bg_gid,
        homedir=bg_homedir,
        ssh_authorized_keys=bg_keys,
        groups=bg_groups,
    )

    admin_uid = int(vm.get("admin_uid", bg_uid))
    admin_gid = int(vm.get("admin_gid", bg_gid))

    local_users: list[LocalUser] = []
    for lu_raw in ident_raw.get("local_users", []):
        local_users.append(
            LocalUser(
                username=str(lu_raw.get("username", "")),
                uid=int(lu_raw.get("uid", 0)),
                gid=int(lu_raw.get("gid", 0)),
                sudo=bool(lu_raw.get("sudo", False)),
                shell=str(lu_raw.get("shell", "/bin/bash")),
                homedir=str(
                    lu_raw.get(
                        "homedir",
                        f"/home/{lu_raw.get('username', '')}",
                    )
                ),
                ssh_authorized_keys=[
                    str(k) for k in lu_raw.get("ssh_authorized_keys", [])
                ],
                groups=[str(g) for g in lu_raw.get("groups", [])],
            )
        )

    jc_raw = ident_raw.get("jumpcloud", {})
    jumpcloud = JumpCloudConfig(connect_key=str(jc_raw.get("connect_key", "")))

    identity = IdentityConfig(
        provider=provider,
        breakglass_user=breakglass,
        local_users=local_users,
        jumpcloud=jumpcloud,
    )

    hs_raw = raw.get("home_storage", {})
    home_storage = HomeStorageConfig(
        use_autofs=bool(hs_raw.get("use_autofs", False)),
        nfs_home_export=str(hs_raw.get("nfs_home_export", "")),
        autofs_timeout=int(hs_raw.get("autofs_timeout", 300)),
    )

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
        admin_uid=admin_uid,
        admin_gid=admin_gid,
        template=str(vm.get("template", "")),
        storage_encrypt=bool(st.get("encrypt", st.get("encryption", False))),
        identity=identity,
        home_storage=home_storage,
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
        ssh_keys=bg_keys,
        mounts=[
            normalize_mount(m)
            for m in (mounts if isinstance(mounts, list) else mounts.get("entries", []))
            if m
        ],
        disable_password_auth=bool(hard.get("disable_password_auth", True)),
        enable_firewall=bool(hard.get("enable_firewall", True)),
        default_password=default_password,
        keep_cidata=bool(vm.get("keep_cidata", raw.get("keep_cidata", False))),
        grub_timeout=int(vm.get("grub_timeout", raw.get("grub_timeout", 0))),
        console_log=bool(vm.get("console_log", raw.get("console_log", False))),
        api_token=api_token,
        secrets=sec_config,
        raw=raw,
    )
    validate_site_config(cfg)
    return cfg


def validate_site_config(cfg: SiteConfig) -> None:
    """Fail fast on unusable profiles; raise ValueError with a clear message."""
    problems: list[str] = []
    if not (0 <= cfg.grub_timeout <= 9):
        problems.append(
            f"grub_timeout must be a single digit between 0 and 9 (got {cfg.grub_timeout})"
        )

    if cfg.driver not in ("truenas", "xcpng"):
        problems.append(f"driver must be 'truenas' or 'xcpng', got '{cfg.driver}'")
    if not cfg.endpoint.startswith(("http://", "https://")):
        problems.append(
            f"hypervisor.endpoint must be an http(s) URL, got '{cfg.endpoint}'"
        )
    if not cfg.api_token:
        problems.append(
            f"Hypervisor token is empty or missing for '{cfg.site}'. "
            f"Create ~/.config/vm-provisioner/secrets/{cfg.site}.toml (chmod 600) "
            f"or save credentials in site-conf/{cfg.site}/api-token."
        )
    if cfg.image_url:
        if not cfg.image_url.startswith(("http://", "https://")):
            problems.append(f"image.url must be an http(s) URL, got '{cfg.image_url}'")
        if not cfg.image_sha256 or len(cfg.image_sha256) not in (64, 128):
            problems.append(
                "image.sha256 must be a 64-char hex SHA256 (Ubuntu/Fedora) or 128-char hex SHA512 (Debian) digest. "
                + f"Run: vm-provisioner get-image-hash {cfg.site}"
            )
    elif not cfg.template:
        problems.append("Either image.url or vm.template must be specified.")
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

    # Validate identity schema & canonical UID/GID model
    bg = cfg.identity.breakglass_user
    if bg.uid != 1000:
        problems.append(f"breakglass_user uid must be 1000, got {bg.uid}")
    if not bg.homedir.startswith("/usr/local/home/"):
        problems.append(
            f"breakglass_user homedir MUST be under /usr/local/home/ (never /home/), got '{bg.homedir}'"
        )
    if cfg.identity.provider not in ("none", "jumpcloud", "sssd"):
        problems.append(
            f"identity.provider must be 'none', 'jumpcloud', or 'sssd', got '{cfg.identity.provider}'"
        )
    if cfg.identity.provider == "none":
        for u in cfg.identity.local_users:
            if u.uid < 2000:
                problems.append(
                    f"Local user '{u.username}' UID ({u.uid}) must be >= 2000. UIDs 1001-1999 are reserved for utility accounts and 1000 is break-glass."
                )
            if u.gid < 2000:
                problems.append(
                    f"Local user '{u.username}' GID ({u.gid}) must be >= 2000."
                )

    # Audit secrets permissions and verify no locked-out users
    if cfg.secrets and cfg.secrets.source_path:
        perm_problems = verify_file_permissions(cfg.secrets.source_path)
        problems.extend(perm_problems)

    if not cfg.secrets.hypervisor_token and cfg.api_token:
        cfg.secrets.hypervisor_token = cfg.api_token
    if not cfg.secrets.default_password and cfg.default_password:
        cfg.secrets.default_password = cfg.default_password
    _, audit_errors = audit_user_access(cfg, cfg.secrets)
    problems.extend(audit_errors)

    if problems:
        raise ValueError(
            "Invalid site profile 'site-conf/{}':\n  - {}".format(
                cfg.site, "\n  - ".join(problems)
            )
        )
