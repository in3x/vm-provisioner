# vm-provisioner

Hypervisor-modular VM provisioning and Cloud-Init bootstrapper. It turns a
declarative **site profile** (`site-conf/<site>/`) into a running, SSH-accessible
Linux VM ready to host services such as an `xcp-ng-borg-backup` orchestrator.

Runs from the operator's local **WSL** workstation and provisions remote VMs
over the network. Core engine is **Python 3.9+ standard library only**, packaged
as a zipapp (`dist/vm-provisioner.pyz`); thin hardened Bash wrappers handle
lifecycle and profile management.

---

## Technical Documentation

Detailed architectural, technical, and operational specifications are available in `docs/`:

- [**VM-Provisioner Operator Guide**](docs/provisioner-guide.md): Vendor-agnostic command guide, simplified and detailed pre-flight tester specifications, and diagnostic scorecard resolution.
- [**System Architecture & Topology**](docs/architecture.md): 4-tier model, WSL vs TrueNAS vs XCP-ng, 90/10 split, data flows, account boundary segregation, and Golden Template fast-clone topology.
- [**TrueNAS SCALE Hypervisor Setup**](docs/truenas-setup.md): ZFS storage preparation, dedicated service account creation, physical console Linux bridge (`br0`) setup, minimal config, and full development lifecycle.
- [**XCP-ng / XenServer Hypervisor Setup**](docs/xcpng-setup.md): Native XenAPI XML-RPC provisioning, Storage Repository selection, secondary virtual disk NoCloud seeding (`/dev/xvdb`), in-flight console/timeout stream patching, and Golden Template fast-cloning.
- [**Design & Specifications**](docs/design.md): Two-stage XDG configuration lifecycle, deterministic site resolution, Netplan MAC matching, in-flight byte patching (`_ImageStreamPatcher`), and secondary disk ephemeral wipe.
- [**Security & Threat Model**](docs/security.md): Security boundaries, external secrets (`chmod 0600`), cryptographic SHA256 image verification, ephemeral bootstrap secret wiping, and guest hardening.
- [**Anti-Patterns Catalog**](docs/anti-patterns.md): Documented architectural traps, failed patterns, and approved alternatives.
- [**Core Specification (v4)**](SPEC_VM_PROVISIONER-v4.md): Canonical technical specification, phase roadmap, and architectural compliance criteria.

---

## Architectural Highlights

```text
site-conf/<site>/vm-provisioner.conf ──► config.py (validate) ──► cloud_init.py ──► cidata.iso (NoCloud)
                                          │                                    │
                                          │                            drivers/<hypervisor>.py
                                          ▼                                    ▼
                                   CLI (__main__.py): create / destroy / status / render-iso / validate-site / preflight
```

- **90% guest-portable layer — `cloud-init/` templates.** OS packages
  (`borgbackup`, `python3`, `openssh-server`, `nfs-common`, `ufw`), users, SSH
  authorized keys, mounts (e.g. `/var/backups/borg-repo`), and firewall/sysctl
  hardening live in `user-data.tpl`, `meta-data.tpl`, and `network-config.tpl`.
  They run identically on any hypervisor backend.
- **10% pluggable driver layer — `src/vm_provisioner/drivers/`.**
  `base_driver.py` defines the lifecycle contract (`create_vm`, `destroy_vm`,
  `status`, `wait_for_ssh`, `cleanup_seed_drive`). `truenas.py` provisions on TrueNAS SCALE via
  the supported WebSocket JSON-RPC 2.0 API at `/websocket` (zvol + VM + ISO +
  NIC/MAC + boot), completely avoiding the deprecated REST API. `xcpng.py`
  provisions on XCP-ng / XenServer via native XenAPI XML-RPC on Dom0 port 443
  (VDI creation, raw HTTP image streaming with synchronous task-polling,
  secondary virtual disk NoCloud seeding on `/dev/xvdb`, post-boot hot-unplug,
  VIF/MAC, and boot).
- **Secondary Virtual Disk Seeding & Ephemeral Wipe (XCP-ng):**
  On XCP-ng, NoCloud Cloud-Init data is attached as a secondary virtual disk
  (`xvdb`, `userdevice: 1`, `type: Disk`, `unpluggable: True`) rather than an optical CD-ROM.
  This avoids hypervisor ATAPI emulation quirks and eliminates shared NFS ISO repository scanning.
  Once Cloud-Init finishes and SSH responds, `vm-provisioner` automatically hot-unplugs and destroys
  the ephemeral 10 MB seed VDI from the hypervisor storage pool, leaving only the clean root drive.
- **In-Flight Stream Patching & Live Console Streaming:**
  `vm-provisioner` includes an in-flight byte patcher (`_ImageStreamPatcher`) that operates during
  raw image streaming without requiring local disk copies:
  - `--grub-timeout [0-9]`: Replaces `set timeout=0` with `set timeout=N` (exact 13-byte match) to
    give operators a 5–9 second countdown window in XenCenter/XO console.
  - `--console-log` / `--keep-cidata`: Swaps kernel console priority (`console=ttyS0,115200 console=tty0`,
    exact 33-byte match) and injects `output: {all: '| tee -a /dev/console'}` into Cloud-Init, streaming
    all systemd startup units and Cloud-Init execution steps live to the graphical screen.
- **Golden Template Fast-Clone Architecture (Zero-Wi-Fi Provisioning):**
  To avoid transferring 3.0 GiB OS images over wireless connections on every deployment,
  the master OS disk can be staged once as a golden template on hypervisor storage:
  - **XCP-ng**: Native copy-on-write `VM.clone` of a registered golden template record with read-only parent VDI on Dom0/SR, paired with an ephemeral secondary virtual disk (`/dev/xvdb`) for NoCloud `cidata`.
  - **TrueNAS SCALE**: Native `zfs.snapshot.clone` of `<pool>/<dataset>/<template>-disk@golden` zvol, paired with a virtual SATA CD-ROM ISO for NoCloud `cidata`.
  New VMs are created in **under 500 milliseconds**, leaving only the tiny 380 KB Cloud-Init seed to traverse the network.
- **Cross-hypervisor networking & collision prevention:**
  `cloud-init/network-config.tpl` matches NICs by **MAC address**
  (`match: { macaddress: "..." }`) in Netplan v2 — never by kernel interface name
  (`enp0s3` vs `eth0`), which differs across TrueNAS SCALE, XCP-ng, and
  libvirt/KVM.
  - **Auto-generation:** `admin/site-profile.sh` automatically generates a fresh,
    unique `52:54:00:xx:xx:xx` MAC for every newly initialized site profile.
  - **Collision detection:** Both `validate-site` and `create` scan all existing
    site profiles, the local network ARP cache (`/proc/net/arp`, `ip neigh`), and
    hypervisor VM devices to ensure the MAC address is not already in use.
- **SSH access & storage mount decoupling:**
  SSH public keys are injected on boot for immediate access. Guest storage
  mounts (such as NFS repositories) are left empty by default (`entries = []`);
  `nfs-common` is pre-installed so mounts can be set up flexibly once logged into
  the machine after storage endpoints are verified.

---

## Repository Layout

```text
vm-provisioner/
├── conf/
│   ├── vm-provisioner.conf         # Canonical upstream TOML template
│   └── secrets.toml                # Upstream secrets template with placeholders
├── admin/site-profile.sh           # Two-stage profile creator & upstream merge tool
├── cloud-init/*.tpl                # NoCloud user-data / meta-data / network-config
├── docs/                           # Architecture, design, security, and hypervisor guides
│   ├── architecture.md             # Topology & 90/10 split
│   ├── design.md                   # Technical specs & stream patcher
│   ├── security.md                 # Threat model & secret eradication
│   ├── truenas-setup.md            # TrueNAS SCALE hypervisor guide
│   ├── xcpng-setup.md              # XCP-ng / XenServer hypervisor guide
│   └── anti-patterns.md            # Documented failure modes & traps
├── src/vm_provisioner/             # Stdlib-only engine + drivers/
├── scripts/                        # build-zipapp.sh, install.sh, uninstall.sh, self-backup.sh
└── tests/                          # Stdlib unittest suite (84 tests)
```

> **User State (Outside Repository)**: Concrete site profiles and credentials live permanently outside the git worktree under `~/.config/vm-provisioner/site-conf/<site>/` and `~/.config/vm-provisioner/secrets/<site>.toml` (`chmod 0600`).

---

## WSL Workstation Setup

Run these commands locally in your WSL distribution:

```bash
# 1. Install prerequisites (ISO generator for NoCloud seed)
sudo apt-get update && sudo apt-get install -y xorriso

# 2. Build the self-contained zipapp
./scripts/build-zipapp.sh

# 3. Execute the unit test suite
python3 -m unittest discover -s tests -v

# 4. (Recommended) Install vm-provisioner to ~/.local/bin
./scripts/install.sh
```

When installed via [`scripts/install.sh`](#scriptsinstallsh), the zipapp is placed into `~/.local/bin/vm-provisioner` and configures a clean drop-in loader in `~/.bashrc.d/vm-provisioner.bash` (with explicit confirmation).

---

## Hypervisor Setup Guides

Dedicated, step-by-step guides for preparing your hypervisors:

* **[TrueNAS SCALE Setup Guide](docs/truenas-setup.md)**: ZFS storage pool and dataset preparation, dedicated service account creation, and the reliable physical console Linux Bridge (`br0`) setup.
* **[XCP-ng / XenServer Setup Guide](docs/xcpng-setup.md)**: Native XenAPI Dom0 communication, Storage Repository (SR) selection, secondary virtual disk seeding, and Golden Template fast-cloning.

---

## The 2/3-Layer Deployment Model

Deployments follow a clean separation between **Development Velocity** and **Production Governance**:

```text
               ┌──────────────────────────────┐
               │    Layer 1: Host Machine     │
               │      (vm-provisioner)        │
               └──────────────┬───────────────┘
                              │
               ┌──────────────▼───────────────┐
               │    Layer 2: Application      │  ◄── Core Dev / Debug Loop
               │ (e.g. xcp-ng-borg-backup)    │      (Fast, lean, ephemeral)
               └──────────────┬───────────────┘
                              │
             =================▼=================
                  PRODUCTION TRANSITION ONLY
             =================┬=================
                              │
               ┌──────────────▼───────────────┐
               │  Optional Fleet Maintenance  │  ◄── Production Path
               │       (updates-notify)       │      (Security patches, ntfy, reboots)
               └──────────────────────────────┘
```

1. **Layer 1: Host Machine (`vm-provisioner`)**: Allocates thin ZFS storage / VHD disks, streams the base OS, attaches Cloud-Init seed media, configures virtual hardware, boots the VM, and verifies SSH port 22 access.
2. **Layer 2: Application Payload (`admin/deploy.sh`)**: Deploys application binaries into `/opt/<app>/` over SSH, configures systemd units, and mounts storage repositories.
3. **Layer 3: Fleet Maintenance (`updates-notify`) (Production Only)**: Manages automated CVE patches via `unattended-upgrades`, dispatches mobile notifications via `ntfy`, and coordinates maintenance reboots. Omitted during rapid development cycles.

---

## Unified Quickstart

Once hypervisor prerequisites are met ([TrueNAS](docs/truenas-setup.md) or [XCP-ng](docs/xcpng-setup.md)):

```bash
# 1. Initialize site profile from canonical templates
admin/site-profile.sh app-node-01

# 2. Add hypervisor credentials to external secrets (~/.config/vm-provisioner/secrets/)
# TrueNAS: API Key | XCP-ng: root:password
vm-provisioner edit app-node-01 --secrets

# 3. Configure site settings (endpoint, storage, network)
vm-provisioner edit app-node-01

# 4. Validate profile syntax, token, and MAC uniqueness
vm-provisioner validate-site app-node-01

# 5. Actively probe the hypervisor host with pre-flight tester
vm-provisioner preflight app-node-01

# 6. Provision and boot the VM
vm-provisioner create app-node-01 --wait

# 7. Connect over SSH (keys pre-installed)
ssh admin@<assigned-ip>

# 8. Check live hypervisor state
vm-provisioner status app-node-01

# 9. Destroy VM definition when iterating
vm-provisioner destroy app-node-01
```

---

## Command & CLI Reference

All CLI subcommands accept an optional `[SITE]` argument. If omitted in an interactive terminal, `vm-provisioner` displays a numbered menu of profiles in `site-conf/`.

```text
vm-provisioner create [SITE] [--output-dir DIR] [--wait] [--ssh-timeout N] [--force]
    Pre-flight MAC check, build cidata.iso, verify image, create ZFS volume, upload ISO, boot VM.
vm-provisioner destroy [SITE]
    Stop and delete the VM definition (idempotent).
vm-provisioner status [SITE]
    Print live hypervisor execution state (exit 0 if running, 2 otherwise).
vm-provisioner rescue [SITE] [--iso ISO] [--sr SR] [--revert]
    Boot VM into rescue mode off specified ISO (keeping OS disk attached as non-booting drive), or revert back to normal OS boot.
vm-provisioner render-iso [SITE] [-o OUT.iso] [--render-only]
    Render templates into cidata.iso; --render-only prints seed text to stdout.
vm-provisioner validate-site [SITE]
    Verify profile schema, endpoint, token, and run MAC collision checks.
vm-provisioner preflight [SITE]
    Actively probe hypervisor host control plane, compute, RAM, storage, and networking before provisioning.
vm-provisioner generate-mac [--prefix PREFIX]
    Generate a unique MAC address and verify it against all profiles and active ARP hosts.
vm-provisioner get-image-hash [TARGET] [--update]
    Fetch official distribution SHA256/SHA512 checksum from Debian/Ubuntu mirrors.
```

### Administrative Scripts

| Script | Purpose | Privileges | Anchor Link |
| :--- | :--- | :--- | :--- |
| `admin/site-profile.sh` | Two-stage profile creator, secrets manager & upstream merge | User | [`admin/site-profile.sh`](#adminsite-profilesh) |
| `scripts/build-zipapp.sh` | Package `dist/vm-provisioner.pyz` (stdlib guard included) | User | [`scripts/build-zipapp.sh`](#scriptsbuild-zipappsh) |
| `scripts/install.sh` | Install zipapp to `~/.local/bin` with `~/.bashrc.d` drop-in | User | [`scripts/install.sh`](#scriptsinstallsh) |
| `scripts/uninstall.sh` | Clean removal of binaries (`--purge-data` removes cache) | User | [`scripts/uninstall.sh`](#scriptsuninstallsh) |
| `scripts/self-backup.sh` | Tarball backup including `site-conf/` (chmod 0600) | User | [`scripts/self-backup.sh`](#scriptsself-backupsh) |

---

## Security Best Practices

1. **External Secrets Outside VCS**: Secrets are stored outside the repository tree in `~/.config/vm-provisioner/secrets/<site>.toml` with permissions strictly enforced at `chmod 600` (directory `0700`).
2. **Zero-Symlinks Rule**: `vm-provisioner` avoids placing symlinks to secrets inside the repository, preventing accidental leaks during `git`, `tar -h`, or directory transfers.
3. **Pre-Flight User Access Audit**: `validate-site` proactively checks that every Cloud-Init user has valid SSH keys or console passwords before provisioning to prevent guest lockout.
4. **Verify SSL**: Always set `verify_ssl = true` in production environments.
5. **Isolated Storage**: Ensure ZFS datasets used for VMs do not expose sensitive host mountpoints.
6. **Guest Security**: The default cloud-init profile enforces `ufw` firewall activation, disables SSH password authentication, and isolates break-glass access under `/usr/local/home/`.

## Canonical UID / GID Architecture

Every Linux VM provisioned by this tool strictly enforces immutable numeric UID/GID boundaries to isolate break-glass administrative access, utility accounts, and directory/human users:

```text
0                     999 1000       1001                  1999 2000+
┌────────────────────────┬──────────┬──────────────────────────┬─────────────────────────┐
│ Linux System Daemons   │ Break-   │ Utility / Local Package  │ Human & Directory Users │
│ (distro SYS_UID_MIN/MAX)│ Glass    │ Accounts (login.defs &   │ (JumpCloud / local >=2k)│
│ Untouched (1 - 999)    │ UID 1000 │ adduser.conf enforced)   │ Auto-assigned: 2000...  │
└────────────────────────┴──────────┴──────────────────────────┴─────────────────────────┘
```

1. **System Daemons (`1 – 999`)**: Reserved strictly for distro packages and system daemons (`SYS_UID_MIN` to `SYS_UID_MAX`). Untouched across all provisioning stages.
2. **Break-Glass Administrative Account (`1000`)**: The break-glass user (e.g. `admin` or `sysbreak`) is anchored at **UID 1000**.
   - **Critical Invariant**: Its home directory **must be `/usr/local/home/<username>`** (never `/home/<username>`) so that mounting `/home` via NFS `autofs` never hides or shadows the break-glass user.
   - Cloud-init injects `bootcmd: ["mkdir -p /usr/local/home"]` before user creation.
3. **Non-System Utility Accounts (`1001 – 1999`)**: Enforced at boot time in `/etc/login.defs` (`UID_MIN 1001`, `UID_MAX 1999`, `GID_MIN 1001`, `GID_MAX 1999`) and `/etc/adduser.conf` (`FIRST_UID=1001`, `LAST_UID=1999`, etc.).
4. **Human & Directory Users (`2000+`)**: All human users start at **UID 2000+**:
   - In `provider = "none"` mode: declared local users must have UID/GID $\ge 2000$.
   - In `provider = "jumpcloud"` mode: JumpCloud Organization settings start user allocation at UID 2000+.

### Identity Configuration Example

In `site-conf/<site>/vm-provisioner.conf`:

```toml
[identity]
provider = "none"

[identity.breakglass_user]
username = "admin"
uid = 1000
gid = 1000
homedir = "/usr/local/home/admin"
ssh_authorized_keys = ["ssh-ed25519 AAAAC3NzaC..."]

# Local human users (strictly >= 2000)
[[identity.local_users]]
username = "operator"
uid = 2000
gid = 2000
sudo = true
ssh_authorized_keys = ["ssh-ed25519 AAAAC3NzaC..."]

[home_storage]
use_autofs = false
nfs_home_export = ""
autofs_timeout = 300
```

---

## Detailed Command & CLI Reference

### Global Options
Available on all `vm-provisioner` commands:
* `-h, --help`: Show help message and command syntax.
* `--version`: Show version number and exit.
* `-v, --verbose`: Enable detailed DEBUG logging.
* `--site-conf-dir DIR`: Custom site profile directory (defaults to `site-conf/` or `~/.config/vm-provisioner/site-conf/`).
* `--secrets PATH`: Path to external secrets file (overrides default `~/.config/vm-provisioner/secrets/<site>.toml`).

---

### `vm-provisioner create`
* **Syntax**: `vm-provisioner create [SITE] [options]`
* **Purpose**: Fully automated provisioning pipeline. Builds `cidata.iso`, streams/creates the OS disk image, attaches network and storage devices, and powers on the VM.
* **Options**:
  * `site`: Site profile name from `site-conf/` (displays interactive menu if omitted).
  * `--wait`: Blocks execution until dynamic IP is acquired and SSH port 22 is answering.
  * `--ssh-timeout SEC`: Seconds to wait for SSH when `--wait` is enabled (default: 600).
  * `--force`: Bypasses pre-flight MAC collision check warnings.
  * `--stream`: Automatically streams verified base OS image over SSH/PUT before starting VM.
  * `--no-stream`: Skips image streaming (assumes disk image is already written).
  * `--output-dir DIR`: Directory to write `cidata.iso` (default: `site-conf/<site>/artifacts`).
  * `--keep-cidata`: Retains rendered manifests in `artifacts/` and prevents post-boot hot-unplug of the seed drive for debugging.
  * `--grub-timeout [0-9]`: Holds the GRUB boot menu on screen for the specified number of seconds before autobooting (0 = default).
  * `--console-log`: Swaps primary console routing and streams all systemd startup units and Cloud-Init execution steps live to the graphical console window.
* **Privileges**: User (WSL local).
* **Example**:
  ```bash
  vm-provisioner create just-in-thyme --wait --keep-cidata --grub-timeout 5 --console-log
  ```

### `vm-provisioner stream-image`
* **Syntax**: `vm-provisioner stream-image [SITE]`
* **Purpose**: Pre-creates the storage volume/zvol on the hypervisor and streams the verified base OS image over SSH with live progress.
* **Example**:
  ```bash
  vm-provisioner stream-image truenas-test-vm
  ```

### `vm-provisioner create-template`
* **Syntax**: `vm-provisioner create-template [SITE] [--name TEMPLATE_NAME] [--sr SR_NAME]`
* **Purpose**: Builds a golden master VM template on the hypervisor (XCP-ng template record + read-only master VDI, or TrueNAS zvol `@golden` snapshot). Streams the 3.0 GiB OS image once with pre-baked 5-second GRUB menu and VGA console routing, and enables sub-second copy-on-write fast-cloning.
* **Options**:
  * `--name TEMPLATE_NAME`: Custom template label (defaults to `<site>-template`).
  * `--sr SR_NAME`: Target Storage Repository name on hypervisor (defaults to site's configured `sr_name`).
* **Example**:
  ```bash
  vm-provisioner create-template just-in-thyme --name debian-12-golden
  ```

### `vm-provisioner destroy-template`
* **Syntax**: `vm-provisioner destroy-template [SITE] [--name TEMPLATE_NAME]`
* **Purpose**: Deletes a golden master VM template and wipes its underlying master disk from the hypervisor storage pool. On TrueNAS, fails closed and hard-blocks deletion if any active child clones depend on the snapshot.
* **Example**:
  ```bash
  vm-provisioner destroy-template just-in-thyme --name debian-12-golden
  ```

### `vm-provisioner list-templates`
* **Syntax**: `vm-provisioner list-templates [SITE]`
* **Purpose**: Queries and displays all available stock and golden templates on the hypervisor, showing vCPUs, memory, and disk presence.
* **Example**:
  ```bash
  vm-provisioner list-templates just-in-thyme
  ```

### `vm-provisioner cleanup-seed`
* **Syntax**: `vm-provisioner cleanup-seed [SITE]`
* **Purpose**: Manually hot-unplugs and destroys the ephemeral NoCloud seed disk (`userdevice: 1`) and wipes its VDI from hypervisor storage after debugging is finished.
* **Example**:
  ```bash
  vm-provisioner cleanup-seed just-in-thyme
  ```

### `vm-provisioner status`
* **Syntax**: `vm-provisioner status [SITE]`
* **Purpose**: Queries live execution state directly from the hypervisor. Returns exit code 0 if running, 2 otherwise.
* **Example**:
  ```bash
  vm-provisioner status just-in-thyme
  ```

### `vm-provisioner destroy`
* **Syntax**: `vm-provisioner destroy [SITE]`
* **Purpose**: Stops and deletes the VM definition from the hypervisor. On TrueNAS, zvol disk data is preserved for safety; on XCP-ng, VM metadata is cleanly removed.
* **Example**:
  ```bash
  vm-provisioner destroy just-in-thyme
  ```

### `vm-provisioner rescue`
* **Syntax**: `vm-provisioner rescue [SITE] [--iso ISO_NAME] [--sr SR_NAME] [--revert]`
* **Purpose**: Reboots the VM off a rescue ISO (e.g. `erasestation_26.12_1.iso` from an ISO SR), keeping the provisioned OS disk attached as `/dev/xvda` for offline forensic examination. When passed `--revert`, ejects the rescue CD, restores the OS disk as bootable, and boots back into the regular OS.
* **Options**:
  * `--iso ISO_NAME`: Rescue ISO name on the Storage Repository (default: `erasestation_26.12_1.iso`).
  * `--sr SR_NAME`: Storage Repository containing the ISO (optional).
  * `--revert`: Eject rescue ISO, restore OS disk bootability, and reboot back to regular OS.
* **Example**:
  ```bash
  # Boot into rescue mode
  vm-provisioner rescue just-in-thyme --iso erasestation_26.12_1.iso

  # Restore normal boot
  vm-provisioner rescue just-in-thyme --revert
  ```

### `vm-provisioner render-iso`
* **Syntax**: `vm-provisioner render-iso [SITE] [-o OUT.iso] [--render-only] [--keep-cidata]`
* **Purpose**: Renders NoCloud `user-data`, `meta-data`, and `network-config`. When `--render-only` is passed, prints the exact configuration to stdout without building an ISO.
* **Options**:
  * `-o, --output OUT`: Output ISO path (default: `site-conf/<site>/artifacts/cidata.iso`).
  * `--render-only`: Print rendered text manifests to stdout instead of building the ISO file.
  * `--keep-cidata`: Save individual rendered template manifests in `artifacts/` alongside `cidata.iso`.
* **Example**:
  ```bash
  vm-provisioner render-iso just-in-thyme --render-only
  ```

### `vm-provisioner validate-site`
* **Syntax**: `vm-provisioner validate-site [SITE]`
* **Purpose**: Validates profile syntax, verifies credentials, audits Cloud-Init user access, and checks for MAC collisions across profiles and active network ARP caches.
* **Example**:
  ```bash
  vm-provisioner validate-site just-in-thyme
  ```

### `vm-provisioner preflight`
* **Syntax**: `vm-provisioner preflight [SITE]`
* **Purpose**: Actively probes the hypervisor host over its control plane before provisioning. Checks API authentication, Xen HVM / KVM hardware extensions, available memory headroom, storage pool / SR health, write permissions on parent dataset, golden template presence, network bridge uplink, and MAC uniqueness.
* **Example**:
  ```bash
  vm-provisioner preflight just-in-thyme
  ```

### `vm-provisioner generate-mac`
* **Syntax**: `vm-provisioner generate-mac [--prefix PREFIX]`
* **Purpose**: Generates a random, collision-free MAC address (default prefix `52:54:00`).
* **Options**:
  * `--prefix PREFIX`: Hardware MAC address prefix (default: `52:54:00`).
* **Example**:
  ```bash
  vm-provisioner generate-mac
  ```

### `vm-provisioner get-image-hash`
* **Syntax**: `vm-provisioner get-image-hash [TARGET] [--update]`
* **Purpose**: Queries upstream distribution mirrors (Debian/Ubuntu) for official SHA256/SHA512 checksums. If `--update` is passed, writes the checksum directly into the site profile.
* **Options**:
  * `target`: Site profile name or direct image URL (defaults to active site).
  * `--update`: Automatically write the fetched checksum into `site-conf/<site>/vm-provisioner.conf`.
* **Example**:
  ```bash
  vm-provisioner get-image-hash just-in-thyme --update
  ```

### `vm-provisioner show-path`
* **Syntax**: `vm-provisioner show-path [SITE]`
* **Purpose**: Displays the exact filesystem locations for a site profile's directory, `vm-provisioner.conf`, external secrets file, and generated artifacts without needing deep filesystem knowledge.
* **Example**:
  ```bash
  vm-provisioner show-path just-in-thyme
  ```

### `vm-provisioner edit`
* **Syntax**: `vm-provisioner edit [SITE] [--secrets]`
* **Purpose**: Opens the site's `vm-provisioner.conf` (or external secrets file if `--secrets` is passed) in `$EDITOR` (or `nano`/`vim`), eliminating the need to memorize XDG directory paths.
* **Options**:
  * `--secrets`: Open external secrets file instead of `vm-provisioner.conf`.
* **Example**:
  ```bash
  # Edit main machine configuration
  vm-provisioner edit just-in-thyme

  # Edit hypervisor credentials and console passwords
  vm-provisioner edit just-in-thyme --secrets
  ```