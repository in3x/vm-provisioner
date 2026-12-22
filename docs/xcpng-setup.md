# XCP-ng / XenServer Hypervisor Setup Guide

This guide details how to configure and provision virtual machines on an **XCP-ng** (or Citrix XenServer) hypervisor using `vm-provisioner`.

---

## 1. Architecture & Protocol Overview

Unlike traditional setups that require Xen Orchestra (XO) or third-party Python SDKs (`XenAPI.py`), `vm-provisioner` communicates directly with XCP-ng Dom0 using the **native XenAPI XML-RPC protocol** via the Python 3.9+ standard library (`xmlrpc.client`).

```
+-------------------------------------------------------------+
| Operator Workstation (WSL)                                  |
|   ~/.local/bin/vm-provisioner (dist/vm-provisioner.pyz)     |
+-------------------------------------------------------------+
          |                                  |
          | XenAPI XML-RPC                   | HTTPS PUT
          | (session.login, VM.clone,        | (/import_raw_vdi)
          |  VDI.create, VIF.create, etc.)   | Raw disk & ISO stream
          v                                  v
+-------------------------------------------------------------+
| XCP-ng Dom0 Master (e.g. thyme @ 192.168.21.99:443)         |
|   - Storage Repository: "Local storage" (or NFS SR)        |
|   - Virtual Network: Pool-wide network (xenbr0)             |
|   - Bootloader: UEFI firmware (OVMF)                        |
|   - Disk 0: Bootable OS Disk (raw cloud image)              |
|   - Disk 1: NoCloud cidata.iso seed drive                   |
+-------------------------------------------------------------+
```

### Key Technical Advantages
- **Zero Dependencies**: Pure Python standard library (`xmlrpc.client`, `ssl`, `urllib.request`). No `xe` CLI binaries, no Xen Orchestra, and no external pip packages are needed on the WSL development host.
- **Identical CLI Interface**: All `vm-provisioner` commands (`validate-site`, `plan`, `create`, `status`, `destroy`, `cleanup-seed`) function identically whether targeting TrueNAS SCALE or XCP-ng.
- **Automated UEFI Boot**: VMs are cloned from the built-in `"Other install media"` template and configured with `HVM_boot_params = {"firmware": "uefi"}` and `platform = {"boot": "uefi", "secureboot": "false"}`.
- **Secondary Virtual Disk Seeding**: The NoCloud `cidata` seed drive is streamed into a dedicated 10 MB VDI and attached as non-bootable Disk 1 (`userdevice: 1`, `type: Disk`, `unpluggable: True`), completely eliminating optical ATAPI CD-ROM quirks and shared NFS ISO scanning delays.
- **Post-Boot Ephemeral Wipe**: Upon verified SSH login, `vm-provisioner` issues `VBD.unplug` and deletes the seed VDI, wiping bootstrap secrets from hypervisor storage and the guest bus.
- **In-Flight Stream Patching**: Supports `--grub-timeout [0-9]` to hold the GRUB menu on screen and `--console-log` / `--keep-cidata` to swap primary console routing to `console=tty0`, streaming all startup units and Cloud-Init logs directly to the XenCenter graphical console.
- **Golden Template Fast-Cloning**: Eliminates multi-gigabyte OS image transfers over Wi-Fi. Master templates pre-staged in `TrueNAS-VMs` clone in under 500 milliseconds via native copy-on-write.
- **Automated Guest Utilities Injection**: `vm-provisioner` automatically injects `xe-guest-utilities` and enables `xe-daemon` on first boot, establishing full XenStore communication for IP discovery and Xen Orchestra telemetry without manual intervention.

---

## 2. Hypervisor Prerequisites

On the XCP-ng host (e.g. `thyme` at `192.168.21.99`):

1. **Dom0 Network Accessibility**: Ensure port 443 (HTTPS) is accessible from your WSL workstation:
   ```bash
   curl -k -I https://192.168.21.99/
   ```
2. **Storage Repository (SR)**: Confirm your target Storage Repository exists and has sufficient free space:
   - Built-in default is usually `"Local storage"`.
   - NFS or shared block SRs can also be targeted by setting `sr_name` in `vm-provisioner.conf`.
3. **Network**: Ensure the primary pool network is configured (typically `"Pool-wide network associated with eth0"` on bridge `xenbr0`).
4. **Templates**: Verify that the standard `"Other install media"` template exists (present on all default XCP-ng installations).

---

## 3. Site Profile Configuration

Create a dedicated site profile using [`admin/site-profile.sh`](../admin/site-profile.sh):

```bash
admin/site-profile.sh just-in-thyme
```

This creates `site-conf/just-in-thyme/vm-provisioner.conf` and `site-conf/just-in-thyme/api-token`.

### 3.1 Credentials (`api-token`)
Place your XCP-ng Dom0 credentials into `site-conf/just-in-thyme/api-token` with permissions restricted to `0600`:

```bash
# Format: root:password (or plain password if user is root)
echo "root:YourSecretPassword" > site-conf/just-in-thyme/api-token
chmod 600 site-conf/just-in-thyme/api-token
```

### 3.2 Configuration File (`vm-provisioner.conf`)
Edit `site-conf/just-in-thyme/vm-provisioner.conf`:

```toml
driver = "xcpng"

[hypervisor]
endpoint = "https://192.168.21.99"
verify_ssl = false                  # Set false for self-signed XCP-ng certificates
timeout_sec = 30

[storage]
# Storage Repository name on XCP-ng Dom0.
# Defaults to "Local storage" if left blank.
sr_name = "Local storage"

[image]
url = "https://cloud.debian.org/images/cloud/bookworm/latest/debian-12-generic-amd64.raw"
sha256 = "32bc19d928787d384a96851985457f9cb7670bdeef0a5ea59b233191e300ef0bb42ba0cc61abca0b5f79c81c8658639d79f836a6f863a68950de84ba37997ac1"

[vm]
name = "just-in-thyme"
vcpus = 2
memory_mb = 4096
disk_gb = 64
mac_address = "52:54:00:21:99:01"   # Unique MAC generated by site-profile.sh

[network]
mode = "dhcp"
ip = "192.168.21.30"                # Expected DHCP reservation IP (probed during create --wait)
nic_attach = ""                     # Empty auto-detects primary pool network; or specify "xenbr0"

[ssh]
authorized_keys = [
  "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI... operator@workstation"
]

[packages]
# NFS Client Node Preset
include = ["python3", "openssh-server", "ufw", "nfs-common", "nfswatch", "sysstat", "fio"]

[mounts]
# Optional guest mounts (using fstab aliases or [[mounts.entries]])
entries = []

[hardening]
default_password = ""               # Locks console/password authentication
disable_password_auth = true        # Enforces SSH key-only access
enable_firewall = true
```

---

## 4. Provisioning & Lifecycle Operations

Run the standard `vm-provisioner` pipeline:

### Step 1: Pre-flight Site Validation
Verify configuration syntax, required fields, and credential presence:
```bash
vm-provisioner validate-site just-in-thyme
```

### Step 2: Dry-Run Plan
Inspect the hypervisor status, template, storage repository, and network parameters without applying changes:
```bash
vm-provisioner plan just-in-thyme
```

### Step 3: Provision and Wait for SSH
Downloads and cryptographically verifies the base image, builds `cidata.iso`, creates VDIs, uploads images, attaches VBDs and VIFs, boots the VM, and waits for SSH to answer:
```bash
vm-provisioner create just-in-thyme --wait
```

### Step 4: Status Inspection
Check the live state of the VM:
```bash
vm-provisioner status just-in-thyme
```

### Step 5: Booting Off a Rescue ISO (Offline Disk Examination)
Attach a bootable rescue ISO (e.g. from an existing ISO Storage Repository like `"TrueNAS-ISOs"`), prioritize the CD drive, and keep the OS root disk attached as a secondary non-booting drive (`/dev/xvda`):
```bash
vm-provisioner rescue just-in-thyme --iso erasestation_26.12_1.iso
```

From the VM console in Xen Orchestra or XenCenter, mount the root partition to inspect filesystem layout, cloud-init logs, and canonical UID/GID allocations:
```bash
mkdir -p /mnt/sysroot
mount -o ro /dev/xvda1 /mnt/sysroot
cat /mnt/sysroot/etc/passwd | grep -E "admin|sysbreak"
ls -la /mnt/sysroot/usr/local/home/
```

### Step 6: Reverting from Rescue Mode
Eject the rescue ISO, restore the primary OS disk as bootable, and restart the VM back into normal OS operation:
```bash
vm-provisioner rescue just-in-thyme --revert
```

### Step 7: Clean Teardown
Stops the VM, removes the VM definition, and deletes the associated root disk and seed VDIs from the Storage Repository:
```bash
vm-provisioner destroy just-in-thyme
```
