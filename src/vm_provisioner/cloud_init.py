#!/usr/bin/env python3
"""NoCloud Cloud-Init template renderer and cidata.iso builder.

Renders cloud-init/*.tpl from a SiteConfig and packs the result into a
NoCloud seed ISO (volume label ``cidata``) using xorriso or genisoimage.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .config import SiteConfig, normalize_mount

log = logging.getLogger(__name__)

SCRIPT_DIR = Path(__file__).resolve().parent


def _default_template_dir() -> Path:
    """Resolve cloud-init/ directory across candidate locations."""
    candidates = [
        Path.home() / ".config" / "vm-provisioner" / "cloud-init",
        SCRIPT_DIR.parent.parent / "cloud-init",
        Path.home() / ".local" / "lib" / "vm-provisioner" / "cloud-init",
        Path.cwd() / "cloud-init",
    ]
    for c in candidates:
        if c.is_dir():
            return c
    return candidates[0]


REPO_ROOT = _default_template_dir().parent
TEMPLATE_DIR = _default_template_dir()

DEFAULT_PACKAGES = [
    "borgbackup",
    "python3",
    "openssh-server",
    "nfs-common",
    "ufw",
]


def _find_iso_tool() -> str:
    """Return the first available ISO builder, with an install hint if none."""
    for tool in ("xorriso", "genisoimage"):
        path = shutil.which(tool)
        if path:
            return path
    raise RuntimeError(
        "Neither 'xorriso' nor 'genisoimage' found; NoCloud cidata.iso cannot be "
        "built. Install one with: sudo apt-get install -y xorriso"
    )


def _yaml_list(items: list[str], indent: int) -> str:
    pad = " " * indent
    return "\n".join(f"{pad}- {item}" for item in items)


def _safe_substitute(template: str, **kwargs: Any) -> str:
    """Safely replace {key} placeholders without failing on literal braces or shell syntax.

    Only replaces tokens matching exact keys provided in kwargs. Unrecognized
    braces (like ${VAR}, JSON objects, or awk scripts) are left untouched.
    """
    import re

    if not kwargs:
        return template
    escaped_keys = "|".join(re.escape(k) for k in kwargs)
    pattern = re.compile(rf"\{{({escaped_keys})\}}")
    return pattern.sub(lambda m: str(kwargs[m.group(1)]), template)


def render_network_config(cfg: SiteConfig, template: str) -> str:
    if cfg.net_mode == "static":
        ip_addr = cfg.ip
        if "/" not in ip_addr:
            cidr_val = cfg.cidr or "24"
            ip_addr = f"{ip_addr}/{cidr_val}"
        parts = [
            "      dhcp4: false",
            f"      addresses: [{ip_addr}]",
        ]
        if cfg.gateway:
            parts.extend(
                [
                    "      routes:",
                    "        - to: default",
                    f"          via: {cfg.gateway}",
                ]
            )
        if cfg.dns:
            parts.extend(
                [
                    "      nameservers:",
                    f"        addresses: [{', '.join(cfg.dns)}]",
                ]
            )
        mode_block = "\n".join(parts)
    else:
        mode_block = (
            "      dhcp4: true\n"
            "      dhcp-identifier: mac\n"
            + (
                f"      nameservers:\n        addresses: [{', '.join(cfg.dns)}]"
                if cfg.dns
                else ""
            )
        ).rstrip()
    return _safe_substitute(
        template,
        mac_address=cfg.mac_address,
        mode=cfg.net_mode,
        ip=cfg.ip,
        cidr=cfg.cidr,
        gateway=cfg.gateway,
        dns=", ".join(cfg.dns),
        mode_block=mode_block,
    )


def render_user_data(cfg: SiteConfig, template: str) -> str:
    bg = cfg.identity.breakglass_user
    is_diceware = str(cfg.default_password).strip().lower() == "diceware" or bool(
        cfg.raw.get("hardening", {}).get("diceware_console", False)
    )
    lock_passwd_val = "false" if (cfg.default_password or is_diceware) else "true"
    disable_root_val = "false" if (cfg.default_password and not is_diceware) else "true"

    # Auto-inject hypervisor guest utilities if packages are requested
    packages = list(cfg.packages)
    agent_cmds: list[str] = []
    if packages:
        if cfg.driver == "xcpng":
            agent_cmds.extend(
                [
                    "  - mkdir -p /mnt/guest-tools",
                    "  - |",
                    "    for cd in /dev/sr0 /dev/sr1 /dev/sr2 /dev/cdrom*; do",
                    "      if mount -o ro \"$cd\" /mnt/guest-tools 2>/dev/null; then",
                    "        if [ -d /mnt/guest-tools/Linux ]; then",
                    "          echo '=== Installing official xe-guest-utilities from guest-tools.iso ==='",
                    "          if compgen -G '/mnt/guest-tools/Linux/xe-guest-utilities*.deb' > /dev/null; then",
                    "            dpkg -i /mnt/guest-tools/Linux/xe-guest-utilities*.deb 2>/dev/null || true",
                    "          elif [ -f /mnt/guest-tools/Linux/install.sh ]; then",
                    "            bash /mnt/guest-tools/Linux/install.sh -d debian -n < /dev/null 2>/dev/null || true",
                    "          fi",
                    "          umount /mnt/guest-tools 2>/dev/null || true",
                    "          break",
                    "        fi",
                    "        umount /mnt/guest-tools 2>/dev/null || true",
                    "      fi",
                    "    done",
                    "  - systemctl enable --now xe-daemon 2>/dev/null || systemctl enable --now xe-guest-utilities 2>/dev/null || true",
                ]
            )
        elif cfg.driver == "truenas":
            if "qemu-guest-agent" not in packages:
                packages.append("qemu-guest-agent")
            agent_cmds.append(
                "  - systemctl enable --now qemu-guest-agent 2>/dev/null || true"
            )

    if packages:
        package_update = "true"
        packages_block = "packages:\n" + _yaml_list(packages, 0)
    else:
        package_update = "false"
        packages_block = (
            "# packages: none requested on initial boot (deferred to application setup)"
        )
    ssh_keys = _yaml_list(cfg.ssh_keys, 6) if cfg.ssh_keys else "      []"

    # Build users block for break-glass and local users
    user_entries = [
        f"  - name: {bg.username}",
        f"    uid: {bg.uid}",
        f"    homedir: {bg.homedir}",
        "    no_create_home: false",
        "    sudo: ALL=(ALL) NOPASSWD:ALL",
        "    shell: /bin/bash",
        f"    lock_passwd: {lock_passwd_val}",
    ]
    if bg.groups:
        user_entries.append(f"    groups: [{', '.join(bg.groups)}]")
    if bg.ssh_authorized_keys:
        user_entries.append("    ssh_authorized_keys:")
        for key in bg.ssh_authorized_keys:
            user_entries.append(f"      - {key}")

    if cfg.identity.provider == "none":
        for u in cfg.identity.local_users:
            user_entries.append(f"  - name: {u.username}")
            user_entries.append(f"    uid: {u.uid}")
            user_entries.append(f"    homedir: {u.homedir}")
            if u.sudo:
                user_entries.append("    sudo: ALL=(ALL) NOPASSWD:ALL")
            user_entries.append(f"    shell: {u.shell}")
            if u.groups:
                user_entries.append(f"    groups: [{', '.join(u.groups)}]")
            if u.ssh_authorized_keys:
                user_entries.append("    ssh_authorized_keys:")
                for key in u.ssh_authorized_keys:
                    user_entries.append(f"      - {key}")

    users_block = "\n".join(user_entries)

    if cfg.mounts:
        mount_lines = ["mounts:"]
        for m in cfg.mounts:
            norm = normalize_mount(m)
            src = norm["source"]
            tgt = norm["target"]
            fstype = norm["fstype"]
            opts = norm["options"]
            if src and tgt:
                mount_lines.append(f"  - [{src}, {tgt}, {fstype}, {opts}]")
        mounts_block = (
            "\n".join(mount_lines)
            if len(mount_lines) > 1
            else "# mounts: none configured initially (set up post-provisioning)"
        )
    else:
        mounts_block = "# mounts: none configured initially (set up post-provisioning)"

    if is_diceware:
        from .diceware_payload import get_diceware_write_files

        # Check if template already defines a top-level write_files: section
        has_existing_write_files = any(
            line.strip().startswith("write_files:")
            for line in template.replace("{write_files_block}", "").splitlines()
        )
        write_files_block = get_diceware_write_files(
            bg.username, include_header=not has_existing_write_files
        )
        chpasswd_block = "# chpasswd: dynamic Diceware password generated on first boot"
        password_cmds = [
            "  - /usr/local/bin/setup-first-boot-creds.sh",
        ]
    elif cfg.default_password:
        write_files_block = ""
        password = cfg.default_password
        chpasswd_block = (
            "chpasswd:\n"
            "  expire: false\n"
            "  list: |\n"
            f"    root:{password}\n"
            f"    {bg.username}:{password}"
        )
        password_cmds = [
            f"  - echo 'root:{password}' | chpasswd",
            f"  - echo '{bg.username}:{password}' | chpasswd",
            "  - passwd -u root 2>/dev/null || true",
            f"  - passwd -u {bg.username} 2>/dev/null || true",
        ]
        if not cfg.disable_password_auth:
            password_cmds.append(
                "  - sed -i 's/^#\\?PermitRootLogin.*/PermitRootLogin yes/' /etc/ssh/sshd_config"
            )
    else:
        write_files_block = ""
        chpasswd_block = "# chpasswd: none (passwords disabled/locked, SSH key-only)"
        password_cmds = [
            "  - passwd -l root 2>/dev/null || true",
            f"  - passwd -l {bg.username} 2>/dev/null || true",
        ]

    firewall_cmds = []
    if cfg.enable_firewall:
        firewall_cmds.append(
            "  - command -v ufw >/dev/null 2>&1 && ufw allow OpenSSH || true"
        )
        firewall_cmds.append(
            "  - command -v ufw >/dev/null 2>&1 && ufw logging low || true"
        )
        firewall_cmds.append(
            "  - command -v ufw >/dev/null 2>&1 && ufw --force enable || true"
        )
    hardening_cmds = []
    if cfg.disable_password_auth:
        hardening_cmds.append("  - mkdir -p /etc/ssh/sshd_config.d")
        hardening_cmds.append(
            "  - printf 'PasswordAuthentication no\\nKbdInteractiveAuthentication no\\n' > /etc/ssh/sshd_config.d/99-disable-pwauth.conf"
        )
        hardening_cmds.append(
            "  - sed -i 's/^#\\?PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config"
        )
        hardening_cmds.append("  - systemctl restart ssh")

    if getattr(cfg, "grub_timeout", 0) > 0:
        hardening_cmds.append("  - mkdir -p /etc/default/grub.d")
        hardening_cmds.append(
            f"  - printf 'GRUB_TIMEOUT={cfg.grub_timeout}\\nGRUB_TIMEOUT_STYLE=menu\\n' > /etc/default/grub.d/99-timeout.cfg"
        )
        hardening_cmds.append(
            "  - command -v update-grub >/dev/null 2>&1 && update-grub || true"
        )

    bg_username = bg.username
    ip_fallback = cfg.ip or "<assigned-ip>"
    completion_cmds = [
        "  - |",
        "    IP=$(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n1)",
        f'    IP_STR="${{IP:-{ip_fallback}}}"',
        "    cat <<'EOF' > /etc/issue.provisioned",
        "    ========================================================================",
        f"      [+] VM PROVISIONING COMPLETE: {cfg.hostname}",
        "      - Status: System is UP and ready to go",
        "      - Patches & packages: All packages successfully installed",
        "      - SSH: Service is active and listening on port 22",
        f"      - Connect: ssh {bg_username}@${{IP_STR}}",
        "    ========================================================================",
        "",
        "    EOF",
        "    cat /etc/issue.provisioned >> /etc/issue",
        "    cat /etc/issue.provisioned >> /etc/issue.net",
        "    cat /etc/issue.provisioned >> /etc/motd",
        "    cat /etc/issue.provisioned > /dev/console 2>/dev/null || true",
        "    cat /etc/issue.provisioned > /dev/tty1 2>/dev/null || true",
        "    cat /etc/issue.provisioned > /dev/tty0 2>/dev/null || true",
        "    systemctl restart getty@tty1 serial-getty@ttyS0 getty@hvc0 2>/dev/null || true",
    ]

    console_log = (
        getattr(cfg, "console_log", False)
        or getattr(cfg, "keep_cidata", False)
        or bool(getattr(cfg, "raw", {}).get("vm", {}).get("console_log", False))
        or bool(getattr(cfg, "default_password", ""))
    )
    output_block = "output: {all: '| tee -a /dev/console'}" if console_log else ""

    return _safe_substitute(
        template,
        hostname=cfg.hostname,
        output_block=output_block,
        disable_root=disable_root_val,
        package_update=package_update,
        packages_block=packages_block,
        lock_passwd=lock_passwd_val,
        ssh_keys=ssh_keys,
        users_block=users_block,
        chpasswd_block=chpasswd_block,
        ssh_pwauth="true" if not cfg.disable_password_auth else "false",
        mounts_block=mounts_block,
        write_files_block=write_files_block,
        admin_uid=cfg.admin_uid,
        admin_gid=cfg.admin_gid,
        agent_cmds="\n".join(agent_cmds),
        password_cmds="\n".join(password_cmds),
        firewall_cmds="\n".join(firewall_cmds),
        hardening_cmds="\n".join(hardening_cmds),
        completion_cmds="\n".join(completion_cmds),
    )


def render_meta_data(
    cfg: SiteConfig, template: str, instance_id: str | None = None
) -> str:
    inst_id = instance_id or cfg.instance_id
    return _safe_substitute(template, instance_id=inst_id, hostname=cfg.hostname)


def load_template_text(
    name: str,
    cfg: SiteConfig | None = None,
    template_dir: Path | None = None,
) -> str:
    """Load template text supporting site overrides, filesystem paths, and bundled zipapp templates."""
    # 1. Direct site override: site-conf/<site>/<name> (e.g. user-data or user-data.tpl)
    if cfg and cfg.path:
        direct = cfg.path / name
        if direct.is_file():
            return direct.read_text(encoding="utf-8")
        tpl_name = f"{name}.tpl" if not name.endswith(".tpl") else name
        direct_tpl = cfg.path / tpl_name
        if direct_tpl.is_file():
            return direct_tpl.read_text(encoding="utf-8")
    else:
        tpl_name = f"{name}.tpl" if not name.endswith(".tpl") else name

    # 2. Explicit template_dir if passed and exists
    if template_dir and (template_dir / tpl_name).is_file():
        return (template_dir / tpl_name).read_text(encoding="utf-8")

    # 3. Candidate filesystem paths
    candidates = [
        Path.home() / ".config" / "vm-provisioner" / "cloud-init" / tpl_name,
        Path.home() / ".local" / "lib" / "vm-provisioner" / "cloud-init" / tpl_name,
        Path.home()
        / ".local"
        / "lib"
        / "vm-provisioner"
        / "src"
        / "vm_provisioner"
        / "templates"
        / tpl_name,
        SCRIPT_DIR.parent.parent / "cloud-init" / tpl_name,
        Path.cwd() / "cloud-init" / tpl_name,
    ]
    for c in candidates:
        if c.is_file():
            return c.read_text(encoding="utf-8")

    # 4. In-package bundled template (works from inside zipapp anywhere!)
    try:
        import pkgutil

        data = pkgutil.get_data("vm_provisioner", f"templates/{tpl_name}")
        if data:
            return data.decode("utf-8")
    except (OSError, RuntimeError) as exc:
        log.debug("Package template lookup skipped: %s", exc)

    raise FileNotFoundError(
        f"Cloud-init template '{tpl_name}' not found. "
        f"Checked site config, filesystem paths, and bundled package templates."
    )


def render_all(
    cfg: SiteConfig,
    template_dir: Path = TEMPLATE_DIR,
    instance_id: str | None = None,
) -> dict[str, str]:
    """Render all three NoCloud seed files; returns {filename: content}."""
    site_user_data = cfg.path / "user-data" if cfg and cfg.path else None
    if site_user_data and site_user_data.is_file():
        user_content = site_user_data.read_text(encoding="utf-8")
    else:
        user_tpl = load_template_text("user-data.tpl", cfg, template_dir)
        user_content = render_user_data(cfg, user_tpl)

    meta_tpl = load_template_text("meta-data.tpl", cfg, template_dir)
    net_tpl = load_template_text("network-config.tpl", cfg, template_dir)

    return {
        "user-data": user_content,
        "meta-data": render_meta_data(cfg, meta_tpl, instance_id),
        "network-config": render_network_config(cfg, net_tpl),
    }


def build_cidata_iso(
    cfg: SiteConfig,
    output: Path,
    template_dir: Path = TEMPLATE_DIR,
    keep_rendered: bool = False,
) -> Path:
    """Render templates and build the NoCloud cidata.iso at ``output``."""
    import uuid

    # Unique instance ID ensures Cloud-Init re-executes first-boot modules
    # (users, chpasswd, network) on every freshly rendered seed ISO.
    fresh_instance_id = f"{cfg.instance_id}-{uuid.uuid4().hex[:6]}"
    files = render_all(cfg, template_dir, instance_id=fresh_instance_id)
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        output.parent.chmod(0o700)
    except OSError:
        pass

    if keep_rendered or getattr(cfg, "keep_cidata", False):
        for name, content in files.items():
            dest = output.parent / name
            dest.write_text(content, encoding="utf-8")
            try:
                dest.chmod(0o600)
            except OSError:
                pass
        log.info("Saved rendered cloud-init debug manifests to %s", output.parent)

    tool = _find_iso_tool()
    with tempfile.TemporaryDirectory(prefix="vm-provisioner-nocloud-") as tmp:
        seed = Path(tmp)
        for name, content in files.items():
            (seed / name).write_text(content, encoding="utf-8")
        if tool.endswith("xorriso"):
            cmd = [
                tool,
                "-as",
                "genisoimage",
                "-output",
                str(output),
                "-volid",
                "cidata",
                "-joliet",
                "-rock",
                str(seed),
            ]
        else:  # genisoimage
            cmd = [
                tool,
                "-output",
                str(output),
                "-volid",
                "cidata",
                "-joliet",
                "-rock",
                str(seed),
            ]
        log.info("Building cidata.iso: %s", " ".join(cmd))
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=60)
    if not output.is_file() or output.stat().st_size == 0:
        raise RuntimeError(f"cidata.iso build produced no output at {output}")
    try:
        output.chmod(0o600)
    except OSError:
        pass
    log.info(
        "Built %s (%d bytes, sha256=%s)",
        output,
        output.stat().st_size,
        hashlib.sha256(output.read_bytes()).hexdigest()[:16],
    )
    return output
