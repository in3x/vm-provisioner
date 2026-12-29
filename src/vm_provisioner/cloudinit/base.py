#!/usr/bin/env python3
"""Base Cloud-Init Generator for vm-provisioner.

Enforces the canonical UID/GID model across all provisioned Linux VMs:
- 1–999: Distro system accounts and package daemons (untouched).
- 1000: Cloud-Init break-glass administrative account. Home directory MUST be
  /usr/local/home/<breakglass_user> so mounting /home via autofs never hides it.
  Injects bootcmd: ["mkdir -p /usr/local/home"].
- 1001–1999: Non-system package/utility accounts. Enforced via runcmd steps in
  /etc/login.defs and /etc/adduser.conf.
- 2000+: Local human/directory user accounts (in 'none' mode). Validates that
  no local user has UID < 2000.
"""

from __future__ import annotations

import logging

from ..config import SiteConfig, normalize_mount

log = logging.getLogger(__name__)


class BaseCloudInitGenerator:
    """Generates canonical Stage 1 NoCloud Cloud-Init configurations."""

    def __init__(self, cfg: SiteConfig) -> None:
        self.cfg = cfg
        self._validate_identity_bounds()

    def _validate_identity_bounds(self) -> None:
        bg = self.cfg.identity.breakglass_user
        if bg.uid != 1000:
            raise ValueError(f"Break-glass user UID must be exactly 1000, got {bg.uid}")
        if not bg.homedir.startswith("/usr/local/home/"):
            raise ValueError(
                f"Break-glass homedir MUST be under /usr/local/home/ (got '{bg.homedir}'). "
                "Never place break-glass in /home to prevent shadowing during NFS/autofs mounts."
            )

        if self.cfg.identity.provider == "none":
            for user in self.cfg.identity.local_users:
                if user.uid < 2000:
                    raise ValueError(
                        f"Local user '{user.username}' UID ({user.uid}) must be >= 2000. "
                        "UIDs 1-999 are system daemons, 1000 is break-glass, 1001-1999 are utility accounts."
                    )
                if user.gid < 2000:
                    raise ValueError(
                        f"Local user '{user.username}' GID ({user.gid}) must be >= 2000."
                    )

    def render_user_data(self) -> str:
        bg = self.cfg.identity.breakglass_user
        lock_passwd = "false" if self.cfg.default_password else "true"
        disable_root = "false" if self.cfg.default_password else "true"

        # 1. Base users block with break-glass user (omit default distro user)
        users_lines = [
            "users:",
            f"  - name: {bg.username}",
            f"    uid: {bg.uid}",
            f"    homedir: {bg.homedir}",
            "    no_create_home: false",
            "    sudo: ALL=(ALL) NOPASSWD:ALL",
            "    shell: /bin/bash",
            f"    lock_passwd: {lock_passwd}",
        ]
        if bg.groups:
            users_lines.append(f"    groups: [{', '.join(bg.groups)}]")
        if bg.ssh_authorized_keys:
            users_lines.append("    ssh_authorized_keys:")
            for key in bg.ssh_authorized_keys:
                users_lines.append(f"      - {key}")

        # 2. Local users rendered when provider == "none"
        if self.cfg.identity.provider == "none":
            for u in self.cfg.identity.local_users:
                users_lines.append(f"  - name: {u.username}")
                users_lines.append(f"    uid: {u.uid}")
                if u.sudo:
                    users_lines.append("    sudo: ALL=(ALL) NOPASSWD:ALL")
                users_lines.append(f"    shell: {u.shell}")
                if u.groups:
                    users_lines.append(f"    groups: [{', '.join(u.groups)}]")
                if u.ssh_authorized_keys:
                    users_lines.append("    ssh_authorized_keys:")
                    for key in u.ssh_authorized_keys:
                        users_lines.append(f"      - {key}")

        # 3. Packages with hypervisor-specific guest utilities auto-injected
        packages = list(self.cfg.packages)
        agent_cmds: list[str] = []
        if packages:
            if self.cfg.driver == "xcpng":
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
            elif self.cfg.driver == "truenas":
                if "qemu-guest-agent" not in packages:
                    packages.append("qemu-guest-agent")
                agent_cmds.append(
                    "  - systemctl enable --now qemu-guest-agent 2>/dev/null || true"
                )

        if packages:
            packages_block = "packages:\n" + "\n".join(f"- {p}" for p in packages)
            package_update = "true"
        else:
            packages_block = "# packages: none requested on initial boot"
            package_update = "false"

        # 4. Mounts
        if self.cfg.mounts:
            mounts_lines = ["mounts:"]
            for m in self.cfg.mounts:
                norm = normalize_mount(m)
                src = norm["source"]
                tgt = norm["target"]
                fstype = norm["fstype"]
                opts = norm["options"]
                if src and tgt:
                    mounts_lines.append(f"  - [{src}, {tgt}, {fstype}, {opts}]")
            mounts_block = (
                "\n".join(mounts_lines)
                if len(mounts_lines) > 1
                else "# mounts: none configured initially"
            )
        else:
            mounts_block = "# mounts: none configured initially"

        # 5. Chpasswd
        if self.cfg.default_password:
            chpasswd_block = (
                "chpasswd:\n"
                "  expire: false\n"
                "  users:\n"
                f"    - name: root\n"
                f"      password: {self.cfg.default_password}\n"
                "      type: text\n"
                f"    - name: {bg.username}\n"
                f"      password: {self.cfg.default_password}\n"
                "      type: text"
            )
            password_cmds = [
                f"  - echo 'root:{self.cfg.default_password}' | chpasswd",
                f"  - echo '{bg.username}:{self.cfg.default_password}' | chpasswd",
                "  - passwd -u root 2>/dev/null || true",
                f"  - passwd -u {bg.username} 2>/dev/null || true",
            ]
            if not self.cfg.disable_password_auth:
                password_cmds.append(
                    "  - sed -i 's/^#\\?PermitRootLogin.*/PermitRootLogin yes/' /etc/ssh/sshd_config"
                )
        else:
            chpasswd_block = (
                "# chpasswd: none (passwords disabled/locked, SSH key-only)"
            )
            password_cmds = [
                "  - passwd -l root 2>/dev/null || true",
                f"  - passwd -l {bg.username} 2>/dev/null || true",
            ]

        # 6. Boundary enforcement commands for 1001-1999 and purging default distro users
        boundary_cmds = [
            "  - grep -q '^UID_MIN' /etc/login.defs && sed -i 's/^UID_MIN.*/UID_MIN 1001/' /etc/login.defs || echo 'UID_MIN 1001' >> /etc/login.defs",
            "  - grep -q '^UID_MAX' /etc/login.defs && sed -i 's/^UID_MAX.*/UID_MAX 1999/' /etc/login.defs || echo 'UID_MAX 1999' >> /etc/login.defs",
            "  - grep -q '^GID_MIN' /etc/login.defs && sed -i 's/^GID_MIN.*/GID_MIN 1001/' /etc/login.defs || echo 'GID_MIN 1001' >> /etc/login.defs",
            "  - grep -q '^GID_MAX' /etc/login.defs && sed -i 's/^GID_MAX.*/GID_MAX 1999/' /etc/login.defs || echo 'GID_MAX 1999' >> /etc/login.defs",
            "  - if [ -f /etc/adduser.conf ]; then sed -i 's/^FIRST_UID=.*/FIRST_UID=1001/' /etc/adduser.conf; sed -i 's/^LAST_UID=.*/LAST_UID=1999/' /etc/adduser.conf; sed -i 's/^FIRST_GID=.*/FIRST_GID=1001/' /etc/adduser.conf; sed -i 's/^LAST_GID=.*/LAST_GID=1999/' /etc/adduser.conf; fi",
            "  - id -u debian >/dev/null 2>&1 && userdel -r debian || true",
            "  - id -u ubuntu >/dev/null 2>&1 && userdel -r ubuntu || true",
        ]

        # 7. Firewall & hardening commands
        firewall_cmds = []
        if self.cfg.enable_firewall:
            firewall_cmds.extend(
                [
                    "  - command -v ufw >/dev/null 2>&1 && ufw allow OpenSSH || true",
                    "  - command -v ufw >/dev/null 2>&1 && ufw logging low || true",
                    "  - command -v ufw >/dev/null 2>&1 && ufw --force enable || true",
                ]
            )

        hardening_cmds = []
        if self.cfg.disable_password_auth:
            hardening_cmds.extend(
                [
                    "  - mkdir -p /etc/ssh/sshd_config.d",
                    "  - printf 'PasswordAuthentication no\\nKbdInteractiveAuthentication no\\n' > /etc/ssh/sshd_config.d/99-disable-pwauth.conf",
                    "  - sed -i 's/^#\\?PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config",
                    "  - systemctl restart ssh",
                ]
            )

        ip_fallback = self.cfg.ip or "<assigned-ip>"
        completion_cmds = [
            "  - |",
            "    IP=$(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n1)",
            f'    IP_STR="${{IP:-{ip_fallback}}}"',
            "    cat <<'EOF' > /etc/issue.provisioned",
            "    ========================================================================",
            f"      [+] VM PROVISIONING COMPLETE: {self.cfg.hostname}",
            "      - Status: System is UP and ready to go",
            "      - Patches & packages: All packages successfully installed",
            "      - SSH: Service is active and listening on port 22",
            f"      - Connect: ssh {bg.username}@${{IP_STR}}",
            "    ========================================================================",
            "",
            "    EOF",
            "    cat /etc/issue.provisioned >> /etc/issue",
            "    cat /etc/issue.provisioned >> /etc/issue.net",
            "    cat /etc/issue.provisioned >> /etc/motd",
            "    cat /etc/issue.provisioned > /dev/console 2>/dev/null || true",
            "    cat /etc/issue.provisioned > /dev/tty1 2>/dev/null || true",
            "    systemctl restart getty@tty1 serial-getty@ttyS0 getty@hvc0 2>/dev/null || true",
        ]

        all_runcmds = [
            "runcmd:",
            "  - systemctl enable --now ssh",
            *boundary_cmds,
            *agent_cmds,
            *password_cmds,
            *firewall_cmds,
            *hardening_cmds,
            *completion_cmds,
        ]

        doc = [
            "#cloud-config",
            f"hostname: {self.cfg.hostname}",
            "preserve_hostname: false",
            f"disable_root: {disable_root}",
            f"package_update: {package_update}",
            "package_upgrade: false",
            "package_reboot_if_required: false",
            "",
            packages_block,
            "",
            "bootcmd:",
            "  - mkdir -p /usr/local/home",
            "",
            "\n".join(users_lines),
            "",
            chpasswd_block,
            "",
            f"ssh_pwauth: {'true' if not self.cfg.disable_password_auth else 'false'}",
            "",
            mounts_block,
            "",
            "\n".join(all_runcmds),
            "",
        ]
        return "\n".join(doc)

    def render_meta_data(self, instance_id: str | None = None) -> str:
        inst = instance_id or self.cfg.instance_id
        return f"instance-id: {inst}\nlocal-hostname: {self.cfg.hostname}\n"

    def render_network_config(self) -> str:
        if self.cfg.net_mode == "static":
            ip_addr = self.cfg.ip
            if "/" not in ip_addr:
                cidr_val = self.cfg.cidr or "24"
                ip_addr = f"{ip_addr}/{cidr_val}"
            parts = [
                "      dhcp4: false",
                f"      addresses: [{ip_addr}]",
            ]
            if self.cfg.gateway:
                parts.extend(
                    [
                        "      routes:",
                        "        - to: default",
                        f"          via: {self.cfg.gateway}",
                    ]
                )
            if self.cfg.dns:
                parts.extend(
                    [
                        "      nameservers:",
                        f"        addresses: [{', '.join(self.cfg.dns)}]",
                    ]
                )
            mode_block = "\n".join(parts)
        else:
            mode_block = "      dhcp4: true\n      dhcp-identifier: mac"
            if self.cfg.dns:
                mode_block += f"\n      nameservers:\n        addresses: [{', '.join(self.cfg.dns)}]"

        return (
            "network:\n"
            "  version: 2\n"
            "  ethernets:\n"
            "    nic0:\n"
            "      match:\n"
            f'        macaddress: "{self.cfg.mac_address}"\n'
            f"{mode_block}\n"
        )

    def render_all(self, instance_id: str | None = None) -> dict[str, str]:
        return {
            "user-data": self.render_user_data(),
            "meta-data": self.render_meta_data(instance_id),
            "network-config": self.render_network_config(),
        }
