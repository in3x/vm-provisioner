#cloud-config
# ==============================================================================
# vm-provisioner NoCloud user-data template (90% guest-portable layer)
# Rendered by src/vm_provisioner/cloud_init.py from site-conf/<site>/ values.
# Placeholders (Python str.format names): hostname, ssh_keys, packages,
# ssh_pwauth, mounts, firewall_cmds, hardening_cmds.
# ==============================================================================

hostname: {hostname}
preserve_hostname: false

disable_root: {disable_root}
package_update: {package_update}
package_upgrade: false
package_reboot_if_required: false

{output_block}

{packages_block}

{write_files_block}

bootcmd:
  - mkdir -p /usr/local/home
  - rm -f /etc/ssh/sshd_not_to_be_run
  - ssh-keygen -A 2>/dev/null || true

users:
{users_block}

{chpasswd_block}

ssh_pwauth: {ssh_pwauth}

{mounts_block}

runcmd:
  - systemctl enable --now ssh
  - grep -q '^UID_MIN' /etc/login.defs && sed -i 's/^UID_MIN.*/UID_MIN 1001/' /etc/login.defs || echo 'UID_MIN 1001' >> /etc/login.defs
  - grep -q '^UID_MAX' /etc/login.defs && sed -i 's/^UID_MAX.*/UID_MAX 1999/' /etc/login.defs || echo 'UID_MAX 1999' >> /etc/login.defs
  - grep -q '^GID_MIN' /etc/login.defs && sed -i 's/^GID_MIN.*/GID_MIN 1001/' /etc/login.defs || echo 'GID_MIN 1001' >> /etc/login.defs
  - grep -q '^GID_MAX' /etc/login.defs && sed -i 's/^GID_MAX.*/GID_MAX 1999/' /etc/login.defs || echo 'GID_MAX 1999' >> /etc/login.defs
  - if [ -f /etc/adduser.conf ]; then sed -i 's/^FIRST_UID=.*/FIRST_UID=1001/' /etc/adduser.conf; sed -i 's/^LAST_UID=.*/LAST_UID=1999/' /etc/adduser.conf; sed -i 's/^FIRST_GID=.*/FIRST_GID=1001/' /etc/adduser.conf; sed -i 's/^LAST_GID=.*/LAST_GID=1999/' /etc/adduser.conf; fi
  - id -u debian >/dev/null 2>&1 && userdel -r debian || true
  - id -u ubuntu >/dev/null 2>&1 && userdel -r ubuntu || true
{agent_cmds}
{password_cmds}
{firewall_cmds}
{hardening_cmds}
{completion_cmds}
