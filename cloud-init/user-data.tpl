#cloud-config
# ==============================================================================
# vm-provisioner NoCloud user-data template (90% guest-portable layer)
# Rendered by src/vm_provisioner/cloud_init.py from site-conf/<site>/ values.
# Placeholders use Python str.format style: {hostname}, {ssh_keys},
# {packages}, {users}, {mounts}, {disable_password_auth}, {enable_firewall}.
# ==============================================================================

hostname: {hostname}
preserve_hostname: false

packages:
{packages}

users:
  - name: admin
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    lock_passwd: true
    ssh_authorized_keys:
{ssh_keys}

ssh:
  pwauth: {ssh_pwauth}

mounts:
{mounts}

runcmd:
  - systemctl enable --now ssh
{firewall_cmds}
{hardening_cmds}
