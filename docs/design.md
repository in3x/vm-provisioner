# Design & Technical Specifications

This document outlines the core technical mechanisms, state transitions, and design patterns powering `vm-provisioner`.

## 1. Two-Stage Configuration Lifecycle (`site-conf-pattern`)

Configuration is managed in two explicit stages, completely decoupling generic upstream defaults from sensitive, site-specific infrastructure settings:

```text
┌────────────────────────┐
│  conf/                 │ Canonical upstream templates & defaults
│  ├── vm-provisioner.conf│ (Committed to VCS; zero secrets)
│  └── secrets.toml      │
└───────────┬────────────┘
            │
            │ Stage 1: admin/site-profile.sh <site>
            ▼
┌────────────────────────┐
│ ~/.config/vm-prov/     │ User State (Outside repository, XDG directory)
│ ├── site-conf/<site>/  │ Non-secret production settings (IPs, MAC, disk size)
│ └── secrets/<site>.toml│ Real credentials (Permissions strictly 0600)
└───────────┬────────────┘
            │
            │ Stage 2: vm-provisioner create <site>
            ▼
┌────────────────────────┐
│  Target Hypervisor     │ Running VM instance + provisioned storage
│  (TrueNAS / XCP-ng)    │
└────────────────────────┘
```

### Stage 1 Mechanics
- **First Run (Initialization)**: `admin/site-profile.sh <site>` initializes `~/.config/vm-provisioner/site-conf/<site>/vm-provisioner.conf` and creates an empty external secrets file `~/.config/vm-provisioner/secrets/<site>.toml` with permissions strictly enforced at `0600`.
- **Subsequent Runs (Upstream Merge)**: When upstream adds new configuration sections (e.g. `[mounts]` or `[hardening]`), `admin/site-profile.sh` performs a key-wise deep merge. It appends newly introduced keys with their default values into the site profile while strictly preserving all existing site-customized values.

---

## 2. Deterministic Site Resolution (`resolve_site`)

In compliance with the project's **Zero-Magic** engineering standard:
- **No environment variable overrides** (`$SITE`, `$TARGET_VM`).
- **No hostname guessing** based on `$(hostname)` or DNS lookups.
- **No hidden state files** or `.last-used` tracking caches.

### Resolution Logic
```text
Invocation:
├── CLI argument passed ($1 / args.site)?
│   ├── YES ──► Validate regex ^[a-zA-Z0-9_-]+$
│   │           Validate site-conf/<site>/ exists
│   │           Use immediately (supports non-interactive CI/CD)
│   └── NO
│       ├── Interactive TTY session?
│       │   ├── YES ──► Scan site-conf/*, display numbered menu, prompt user
│       │   └── NO  ──► Exit 1 with error: "Site argument required in non-interactive environment"
```

Both the Bash wrapper (`admin/site-profile.sh`) and the Python core engine (`src/vm_provisioner/site_resolver.py`) implement identical resolution algorithms.

---

## 3. Cloud-Init NoCloud Seed Generation

The guest operating system is configured using Cloud-Init's `NoCloud` datasource.

### Rendered Artifacts
1. **`user-data`**:
   - `bootcmd`: Pre-creates parent directory (`mkdir -p /usr/local/home`) prior to user provisioning.
   - `users`: Configures canonical UID 1000 break-glass user (`homedir: /usr/local/home/<username>`, `no_create_home: false`, passwordless sudo, authorized SSH keys). In `provider = "none"` mode, renders any declared local human users strictly with UID/GID $\ge 2000$.
   - `runcmd`: Enforces the `1001–1999` non-system utility range in `/etc/login.defs` and `/etc/adduser.conf`, starts `ssh`, and enables `ufw` firewall rules.
   - Package installation list (`borgbackup`, `python3`, `openssh-server`, `nfs-common`, `ufw`).
   - Hypervisor guest agent auto-injection (`xe-guest-utilities` on XCP-ng, `qemu-guest-agent` on TrueNAS KVM).
   - Disable password-based SSH authentication (`ssh_pwauth: false`).
   - Remote storage mounts are optional (`entries = []` by default); `nfs-common` is pre-installed so storage mounts can be configured flexibly post-provisioning once storage exports are verified inside the machine.
   - **Live Console Streaming**: When `--console-log` or `--keep-cidata` is active, injects `output: {all: '| tee -a /dev/console'}` to stream Cloud-Init execution steps line-by-line directly to the hypervisor video console.
   - **GRUB Timeout Configuration**: When `grub_timeout > 0`, drops `/etc/default/grub.d/99-timeout.cfg` to ensure all subsequent boots maintain the configured bootloader countdown.

### Guest Mount Aliases & Multiline Configuration

Guest mount entries in `vm-provisioner.conf` map directly to `/etc/fstab` inside the guest. To eliminate the need for mental translation from existing mountpoints, the parser accepts standard `fstab` field aliases:

- **Source / Spec**: `filesystem`, `file_system`, `source`, `spec`, `device`, `fs`
- **Target / Mountpoint**: `mounted_on`, `mounted`, `mount_point`, `mountpoint`, `target`, `dir`, `path`, `destination`
- **FS Type**: `fs_type`, `fstype`, `type`, `vfstype` (defaults to `"nfs"`)
- **Options**: `options`, `opts`, `mntops` (defaults to `"defaults,_netdev"`)

Entries can be configured using either syntax:

> **TOML Syntax Note**: In the TOML specification, inline tables `{ ... }` cannot contain internal line breaks between the `{` and `}`. To write each field on its own line, use **Format B (`[[mounts.entries]]`)**.

**Format A — Multiline Array (each inline table on a single line):**
```toml
[mounts]
entries = [
  { filesystem = "<nfs-storage-host>:/mnt/tank/backups", mounted_on = "/var/backups/borg-repo", fs_type = "nfs", options = "defaults,_netdev" },
  { filesystem = "<nfs-storage-host>:/mnt/tank/scratch", mounted_on = "/mnt/scratch" },
]
```

**Format B — TOML Array of Tables (recommended for one field per line):**
```toml
[[mounts.entries]]
filesystem = "<nfs-storage-host>:/mnt/tank/backups"
mounted_on = "/var/backups/borg-repo"
fs_type    = "nfs"
options    = "defaults,_netdev"

[[mounts.entries]]
filesystem = "<nfs-storage-host>:/mnt/tank/scratch"
mounted_on = "/mnt/scratch"
```
2. **`meta-data`**:
   - `instance-id`: Deterministically set to `vm-provisioner-<site>-<vm_name>`.
   - `local-hostname`: Set to `<vm_name>`.
3. **`network-config`**:
   - Netplan v2 configuration matching the physical MAC address of the virtual NIC.
   - **DHCP by default**: Defaults to `mode = "dhcp"`. We strongly recommend using **static DHCP reservations (leases)** on your router or DHCP server bound to the generated MAC address, rather than hardcoding static routing inside the guest.
   - Optional static assignment: Subnet CIDR, default gateway, and DNS servers when `mode = "static"`.

---

## 4. Secondary Virtual Disk Seeding & Ephemeral Wipe Lifecycle

To guarantee uniform behavior across operating system distributions (Debian, Ubuntu, Rocky Linux, Alpine) without fighting ATAPI CD-ROM emulation quirks:

```text
[Provisioning Phase]
├── 1. Build cidata volume (ISO9660 / VFAT labeled 'cidata')
├── 2. Upload to 10 MB VDI on target Storage Repository
├── 3. Attach as userdevice: 1 (type: Disk, unpluggable: True)
└── 4. Boot VM (Cloud-Init probes /dev/xvdb, mounts, and configures OS)

[Verification & Teardown Phase]
├── 5. wait_for_ssh() verifies port 22 is answering and cloud-init has completed
├── 6. Is --keep-cidata enabled?
│      ├── YES ──► Leave /dev/xvdb attached for operator debugging
│      │           Log: Run 'vm-provisioner cleanup-seed <site>' when done
│      └── NO   ──► Hot-unplug VBD (VBD.unplug -> VBD.destroy)
│                   Permanently wipe seed VDI from hypervisor storage (VDI.destroy)
└── 7. VM lives on with only its clean, auto-expanded root drive (/dev/xvda)
```

---

## 5. In-Flight Stream Patching Architecture (`_ImageStreamPatcher`)

To eliminate multi-gigabyte local disk copies on the developer workstation while maintaining strict byte alignment:

1. **Length-Invariant Byte Replacement**:
   Replacements are allowed **strictly when `len(old) == len(new)`**.
   - GRUB Timeout: `b"set timeout=0"` (13 bytes) <-> `b"set timeout=N"` (13 bytes). Constrained strictly to `0 <= N <= 9`.
   - Console Swap: `b"console=tty0 console=ttyS0,115200"` (33 bytes) <-> `b"console=ttyS0,115200 console=tty0"` (33 bytes).
2. **Boundary-Safe Streaming Buffer**:
   `_ImageStreamPatcher` wraps the raw file object during HTTP PUT transmission. It keeps an internal overlap buffer of `max_pattern_len - 1` bytes across chunk boundaries (`read(size)`), guaranteeing that multi-byte search tokens straddling 64 KB or 8 KB read buffers are caught and replaced without shifting stream offsets.

---

## 6. MAC Address Lifecycle & Multi-Tier Collision Detection

To prevent IP/MAC duplicate address conflicts across hypervisors and local subnets:

### 1. MAC Generation Standard
- Virtual MAC addresses default to the standard KVM/QEMU OUI prefix `52:54:00` (or `02:xx:xx` locally administered unicast).
- `admin/site-profile.sh <site>` calls `vm_provisioner.mac_util.generate_unique_mac()` upon profile creation, auto-assigning a collision-free address into `site-conf/<site>/vm-provisioner.conf`.
- Standalone CLI command: `vm-provisioner generate-mac [--prefix PREFIX]`.

### 2. Multi-Tier Collision Verification
Before provisioning begins (`vm-provisioner create` and `validate-site`), the engine conducts four pre-flight collision checks:
1. **Cross-Profile Collision**: Verifies that no other profile in `site-conf/` shares this MAC address.
2. **Local Network ARP Cache**: Reads `/proc/net/arp` and `ip neigh` to ensure the candidate MAC is not currently active on the local subnet.
3. **Static IP Probing**: If a static IP is configured, pings the target address to check if another device is already answering with a different MAC.
4. **Hypervisor Hardware Check**: Queries the TrueNAS SCALE API (`GET /api/v2.0/vm/device`) to verify that no existing virtual machine already has the candidate MAC bound to its virtual NIC.

---

## 5. Hypervisor Driver Lifecycle Contract

All hypervisor backends implement the `BaseDriver` abstract base class:

```mermaid
stateDiagram-v2
    [*] --> absent: Site profile defined
    absent --> creating: create_vm(iso, image)
    creating --> running: Zvol created + image streamed + ISO attached + VM started
    running --> waiting: wait_for_ssh()
    waiting --> ready: Port 22 open & answering
    ready --> stopped: stop_vm()
    stopped --> absent: destroy_vm()
    running --> absent: destroy_vm() (Force stop & delete)
```

### Driver Methods
- `create_vm(cidata_iso: Path, image: Path) -> dict`: Ensures ZFS datasets and zvols exist, uploads the NoCloud ISO, configures VM hardware (UEFI bootloader, memory in MiB, VirtIO disk and NIC), and starts the VM.
- `destroy_vm() -> None`: Idempotently stops the virtual machine and deletes the VM definition from the hypervisor.
- `status() -> dict`: Returns the live execution state (`{"state": "running"|"stopped"|"absent", "id": ...}`).
- `wait_for_ssh(timeout_sec: int, poll_sec: int) -> bool`: Probes TCP port 22 on the configured guest IP address until the SSH server becomes responsive.

---

## 5. Base Image Caching & Verification Pipeline

Base cloud images (e.g. Debian 12 `genericcloud.raw`) are managed through `src/vm_provisioner/image_cache.py`:

1. **Resolution**: Determines cache destination under `~/.cache/vm-provisioner/images/<filename>`.
2. **Cache Hit Check**: If the target file exists, its SHA256 checksum is computed. If it matches `image.sha256` in the site profile, the local file is returned immediately.
3. **Download**: If missing or corrupted, the image is downloaded to a temporary `.part` file using Python standard library `urllib.request`.
4. **Verification**: The SHA256 digest is verified before replacing the final destination. A checksum mismatch immediately aborts provisioning and deletes the partial artifact.
---

## 7. Cloud-Init Schema Compliance & Safe Template Substitution

To ensure rendered configurations pass strict distribution schema checks (`cloud-init schema --system`):

1. **Modern Structured Passwords (`chpasswd.users`)**:
   - Cloud-Init $\ge 22.2$ deprecated legacy multiline `list: |` and list-of-strings `list: [...]` formats.
   - `vm-provisioner` renders modern, structured dictionary lists:
     ```yaml
     chpasswd:
       expire: false
       users:
         - name: root
           password: <password>
           type: text
         - name: admin
           password: <password>
           type: text
     ```
2. **Schema-Compliant Group Mapping**:
   - Cloud-Init enforces `additionalProperties: false` on user definitions and rejects `gid`.
   - `vm-provisioner` relies on standard `useradd` conventions (omitting `gid` so a primary group matching the username is generated automatically) and supplies secondary groups via `groups: [sudo, systemd-journal, adm]`.
3. **Safe Placeholder Substitution (`_safe_substitute`)**:
   - Replaces brittle Python `str.format()` calls with regex-anchored token replacement matching known configuration keys.
   - Shell variables (`${VAR}`), awk commands (`awk '{print $1}'`), and JSON objects in custom site templates are preserved without triggering `KeyError` or `ValueError`.

---

## 8. Automated Completion Banner & Instant Getty Refresh

To eliminate visual stalls during the package installation stage and provide immediate visual confirmation of readiness:

1. **Dynamic IP Resolution & Banner Assembly**:
   At the end of `runcmd` (executed in `cloud-final.service`), the guest runs:
   ```bash
   IP=$(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n1)
   ```
2. **Multi-Target Broadcast**:
   - Injects the readiness banner into `/etc/issue` and `/etc/issue.net` (displayed above the console login prompt).
   - Injects into `/etc/motd` (displayed upon SSH login).
   - Pipes directly to `/dev/console` and `/dev/tty1`.
3. **Immediate Terminal Refresh**:
   Executes `systemctl restart getty@tty1 serial-getty@ttyS0 getty@hvc0 2>/dev/null || true` to immediately refresh the console screen with the active login prompt and readiness notice.

---

## 9. Active Pre-Flight Host Verification Engine (`BaseDriver.preflight`)

`vm-provisioner preflight` executes an automated test battery before any storage is modified:
- **Compute**: Verifies Xen 64-bit HVM flags or Linux KVM kernel modules.
- **Resources**: Verifies uncommitted host RAM $\ge$ `cfg.memory_mb`.
- **Storage**: Verifies pool status is `ONLINE`, dataset exists and `readonly` is `off`.
- **Networking**: Verifies bridge status is `LINK_STATE_UP` and checks for duplicate MACs across all existing hypervisor VM devices.
