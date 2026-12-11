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

{packages_block}

users:
  - default
  - name: admin
    uid: {admin_uid}
    gid: {admin_gid}
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    lock_passwd: {lock_passwd}
    ssh_authorized_keys:
{ssh_keys}

{chpasswd_block}

ssh_pwauth: {ssh_pwauth}

{mounts_block}

runcmd:
  - systemctl enable --now ssh
{password_cmds}
{firewall_cmds}
{hardening_cmds}
