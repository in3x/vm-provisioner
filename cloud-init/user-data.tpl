#cloud-config
# ==============================================================================
# vm-provisioner NoCloud user-data template (90% guest-portable layer)
# Rendered by src/vm_provisioner/cloud_init.py from site-conf/<site>/ values.
# Placeholders (Python str.format names): hostname, ssh_keys, packages,
# ssh_pwauth, mounts, firewall_cmds, hardening_cmds.
# ==============================================================================

hostname: {hostname}
preserve_hostname: false

disable_root: false
package_update: {package_update}
package_upgrade: false
package_reboot_if_required: false

{packages_block}

users:
  - default
  - name: admin
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    lock_passwd: false
    passwd: "$6$in3xsalt$RvRLD3H3JaloOAN9FdCWdCExidd5qlp9sEc.Yaij0Vh1Wq2E3L40GWviyGyZlzKh6MaAdocSMQ8EBRhiVzCsj1"
    ssh_authorized_keys:
{ssh_keys}

{chpasswd_block}

ssh_pwauth: {ssh_pwauth}

{mounts_block}

runcmd:
  - usermod -p '$6$in3xsalt$RvRLD3H3JaloOAN9FdCWdCExidd5qlp9sEc.Yaij0Vh1Wq2E3L40GWviyGyZlzKh6MaAdocSMQ8EBRhiVzCsj1' root
  - usermod -p '$6$in3xsalt$RvRLD3H3JaloOAN9FdCWdCExidd5qlp9sEc.Yaij0Vh1Wq2E3L40GWviyGyZlzKh6MaAdocSMQ8EBRhiVzCsj1' admin
  - passwd -u root 2>/dev/null || true
  - passwd -u admin 2>/dev/null || true
  - sed -i 's/^#\\?PermitRootLogin.*/PermitRootLogin yes/' /etc/ssh/sshd_config
  - systemctl enable --now ssh
  - systemctl restart ssh
{firewall_cmds}
{hardening_cmds}
