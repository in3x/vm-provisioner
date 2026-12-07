# ==============================================================================
# vm-provisioner NoCloud network-config template (Netplan v2)
# ------------------------------------------------------------------------------
# CROSS-HYPERVISOR RULE: interfaces are matched by MAC address, never by
# kernel interface name (enp0s3 vs eth0 differ across TrueNAS SCALE, XCP-ng,
# and libvirt/KVM). The MAC comes from site-conf/<site>/ vm.mac_address.
# Placeholders (Python str.format names): mac_address, mode, ip, cidr,
# gateway, dns, mode_block.
# ==============================================================================

network:
  version: 2
  ethernets:
    nic0:
      match:
        macaddress: "{mac_address}"
      set-name: eth0
{mode_block}
