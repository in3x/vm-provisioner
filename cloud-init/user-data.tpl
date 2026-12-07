#cloud-config
# ==============================================================================
# vm-provisioner NoCloud user-data template (90% guest-portable layer)
# Rendered by src/vm_provisioner/cloud_init.py from site-conf/<site>/ values.
# Placeholders (Python str.format names): hostname, ssh_keys, packages,
# ssh_pwauth, mounts, firewall_cmds, hardening_cmds.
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
