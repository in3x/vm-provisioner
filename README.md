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

- [**System Architecture & Topology**](docs/architecture.md): 4-tier model, WSL vs TrueNAS vs XCP-ng, 90/10 split, data flows, and account boundary segregation.
- [**XCP-ng / XenServer Hypervisor Setup**](docs/xcpng-setup.md): Native XenAPI XML-RPC provisioning, Storage Repository selection, and NoCloud VDI seeding on XCP-ng.
- [**Design & Specifications**](docs/design.md): Two-stage configuration lifecycle, deterministic site resolution, Netplan MAC matching, and driver lifecycle contracts.
- [**Security & Threat Model**](docs/security.md): Security boundaries, token storage (`chmod 0600`), cryptographic SHA256 image verification, and guest hardening.
- [**Anti-Patterns Catalog**](docs/anti-patterns.md): Documented architectural traps, failed patterns, and approved alternatives.

---

## Architectural Highlights

```text
site-conf/<site>/vm-provisioner.conf ──► config.py (validate) ──► cloud_init.py ──► cidata.iso (NoCloud)
                                          │                                    │
                                          │                            drivers/<hypervisor>.py
                                          ▼                                    ▼
                                   CLI (__main__.py): create / destroy / status / render-iso / validate-site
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
  the master OS disk can be staged once as a golden template on `TrueNAS-VMs` (or local NVMe).
  New VMs are created via native copy-on-write `VM.clone` in **under 500 milliseconds**, leaving
  only the tiny 380 KB Cloud-Init seed to traverse the network.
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
├── conf/vm-provisioner.conf        # Canonical upstream TOML template
├── site-conf/<site>/               # Concrete profiles (jj-ignored; holds api-token, 0600)
├── admin/site-profile.sh           # Two-stage profile creator & upstream merge tool
├── cloud-init/*.tpl                # NoCloud user-data / meta-data / network-config
├── docs/                           # Architecture, design, and security specifications
├── src/vm_provisioner/             # Stdlib-only engine + drivers/
├── scripts/                        # build-zipapp.sh, install.sh, uninstall.sh, self-backup.sh
└── tests/test_provisioner.py       # Stdlib unittest suite (52 tests)
```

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

## TrueNAS SCALE System Setup

Follow these steps on your TrueNAS SCALE server before provisioning your first VM:

### 1. Storage Pool & Dataset Preparation
Ensure the storage pool and parent dataset exist for VM disks and ISOs:
```bash
# From TrueNAS web UI: Datasets -> Add Dataset
# Dataset Name: vms (under your primary pool, e.g. tank/vms)
# Dataset Type: Generic (filesystem)
```
When `vm-provisioner create` runs, it automatically creates the zvol `/dev/zvol/<pool>/<dataset>/<vm-name>` and uploads `cidata.iso` into `/mnt/<pool>/<dataset>/`.

### 2. User Accounts & API Keys: "Do I need a dedicated user account?"

> **Short Answer**: You can use an API key from the built-in `admin` account for testing, but in production, **create a dedicated service account** (e.g. `vm-provisioner`).
>
> **Is this the same user account as what is needed for the SR on XCP-ng?**
> **NO.** They operate in completely separate layers and security boundaries:

| Account / Credential | System Plane | Protocol | Role & Purpose |
| :--- | :--- | :--- | :--- |
| **`vm-provisioner` (TrueNAS)** | TrueNAS Management Plane | HTTPS REST API (`Bearer <token>`) | Creates datasets, zvols, VM hardware definitions, and starts/stops VMs. |
| **XCP-ng Storage Repository (SR)** | TrueNAS Storage Data Plane | NFSv3/NFSv4 or iSCSI | Stores VM disks for XCP-ng hypervisors. Uses **host IP allowlists** (NFS) or **CHAP secrets** (iSCSI). No TrueNAS user account is used by NFS clients. |
| **XCP-ng Pool Master (Future)** | XCP-ng Control Plane | XenAPI / `xe` over SSH | Communicates with the XCP-ng pool coordinator using XCP-ng PAM/root credentials. |
| **Guest OS User (`admin`)** | Guest Operating System | SSH (Port 22) | Injected into the guest by Cloud-Init with SSH public keys; runs inside the VM only. |

### 3. Step-by-Step TrueNAS Service Account Setup
1. Log in to the TrueNAS SCALE Web UI.
2. Navigate to **Credentials → Local Users → Add**:
   - **Full Name**: `VM Provisioner Service`
   - **Username**: `vm-provisioner`
   - **Shell**: `nologin` (or `bash` if you wish to stream disk images over SSH under this user)
   - **Auxiliary Groups**: `builtin_administrators` (or assign custom RBAC privileges in TrueNAS 24.04+)
3. In TrueNAS SCALE 24.04+ (Dragonfish / Electric Eel):
   - Under **Privileges / Roles**, grant:
     - `Virtual Machine Management (Read/Write)`
     - `Dataset Management (Read/Write)`
4. Navigate to **Credentials → API Keys → Add**:
   - **Name**: `vm-provisioner-key`
   - **User**: `vm-provisioner`
   - Click **Save** and copy the generated token immediately.

### 4. Linux Bridge (`br0`) Setup via Console (Critical for VM Networking)

To allow VMs to access the LAN, reach the internet, and communicate with TrueNAS directly (e.g. for NFS mounts), a Linux Bridge (`br0`) must be configured on TrueNAS.

> **Operational Warning**: Setting up the bridge through the TrueNAS Web UI often fails or rolls back because modifying the physical interface you are connected through triggers an HTTP session disconnect during TrueNAS's 60-second test window.
>
> **The Reliable Method: Configure from the TrueNAS Console Setup Menu**:
>
> 1. Connect to the TrueNAS **Physical Console**, IPMI, or local console screen.
> 2. From the TrueNAS Console Setup Menu, select:
>    ```text
>    1) Configure Network Interfaces
>    ```
> 3. Edit your physical interface (e.g. `enp1s0`):
>    - Remove all IP addresses / uncheck DHCP so it has no IP configuration.
> 4. Select **Add Interface**:
>    - **Type**: `Bridge`
>    - **Name**: `br0`
>    - **Bridge Members**: Select your physical interface (`enp1s0`)
>    - **IP Configuration**: Configure DHCP or set static IP (e.g. `192.168.21.12/24` with default gateway `192.168.21.1`)
> 5. Commit and save the network settings.
> 
> Because this is executed from the console, the bridge starts and sticks permanently without rolling back. `vm-provisioner` automatically detects `br0` and binds virtual NICs to it.

---

## Quickstart: Provision a TrueNAS VM

Step-by-step walkthrough from initial profile creation to a running, hardened VM:

```bash
# 1. Initialize a new site profile from canonical templates
admin/site-profile.sh truenas-backup-vm

# 2. Store the TrueNAS API token (enforces chmod 0600)
printf '%s\n' 'YOUR_TRUENAS_API_TOKEN_HERE' > site-conf/truenas-backup-vm/api-token
chmod 600 site-conf/truenas-backup-vm/api-token

# 3. Configure site settings
$EDITOR site-conf/truenas-backup-vm/vm-provisioner.conf
```

### Example `site-conf/truenas-backup-vm/vm-provisioner.conf`:
```toml
driver = "truenas"

[hypervisor]
endpoint = "https://truenas.example.lan"
verify_ssl = true
timeout_sec = 30

[storage]
pool = "tank"
dataset = "vms"

[image]
# Use 'generic' (NOT 'genericcloud') on on-premise KVM / TrueNAS SCALE so the kernel
# includes AHCI/SATA CD-ROM drivers to read the NoCloud cidata.iso seed drive.
url = "https://cloud.debian.org/images/cloud/bookworm/latest/debian-12-generic-amd64.raw"
sha256 = "32bc19d928787d384a96851985457f9cb7670bdeef0a5ea59b233191e300ef0bb42ba0cc61abca0b5f79c81c8658639d79f836a6f863a68950de84ba37997ac1"

[vm]
name = "truenas-backup-vm"
vcpus = 2
memory_mb = 4096
disk_gb = 64
mac_address = "52:54:00:a1:b2:c3"       # Auto-generated by admin/site-profile.sh

[network]
# Recommended: "dhcp" with a static DHCP lease configured on your router
# bound to the mac_address above. Set mode = "static" only if manual IP is required.
mode = "dhcp"
ip = "192.168.1.50"                      # Expected IP from static lease (used for --wait SSH check)
cidr = ""                                # Blank for DHCP; set (e.g. "24") only when mode = "static"
# Gateway and DNS default to blank ("" and []).
# - With DHCP: Router provides gateway and DNS automatically.
# - With static mode: Blank is valid ONLY if communicating on the local L2 subnet.
# - Cross-subnet requirement: If reaching a different subnet or the internet, set gateway.
gateway = ""
dns = []

[ssh]
# Primary access method: your public keys injected into the guest
authorized_keys = ["ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI... operator@workstation"]

[mounts]
# Optional: mounts can be configured as a multiline array or [[mounts.entries]]
# using traditional fstab aliases (filesystem, mounted_on, fs_type, opts).
# entries = [
#   { filesystem = "192.168.1.12:/mnt/tank/backups", mounted_on = "/var/backups" },
# ]
entries = []

[hardening]
disable_password_auth = true
enable_firewall = true
```

### 4. Validate & Stream the Base OS Image
```bash
# 1. Verify profile syntax, endpoint, and MAC uniqueness
vm-provisioner validate-site truenas-backup-vm

# 2. Inspect rendered Cloud-Init seed files (dry run, optional)
vm-provisioner render-iso truenas-backup-vm --render-only

# 3. Stream the base OS image to the TrueNAS zvol over SSH
# (This ensures the ZFS zvol is created on TrueNAS before writing the image)
vm-provisioner stream-image truenas-backup-vm
```
*Tip: You can also run the manual SSH command displayed by the tool if you prefer:*
```bash
ssh root@<truenas-host> 'dd of=/dev/zvol/<pool>/<dataset>/<vm> bs=4M status=progress conv=fsync' < ~/.cache/vm-provisioner/images/debian-12-generic-amd64.raw
```

### 5. Provision and Boot the VM
```bash
# Create the VM, attach disk (bootindex=1) + NoCloud ISO (bootindex=2) + NIC, boot and wait for SSH
vm-provisioner create truenas-backup-vm --wait
```

### 6. Access and Teardown
```bash
# Connect to the newly provisioned guest
ssh admin@<assigned-ip>

# Check live state
vm-provisioner status truenas-backup-vm

# Stop and delete the VM definition when needed (zvol disk is preserved)
vm-provisioner destroy truenas-backup-vm
```

### 7. Clean-Slate Scrub & Reinstall (Testing Workflow)

When testing end-to-end provisioning from an empty slate, follow this scrub and reinstall procedure:

#### Step 1: Scrub Existing State
1. **Remove the VM on TrueNAS:**
   ```bash
   vm-provisioner destroy <site>
   ```
2. **Remove the ZFS Dataset/Zvol on TrueNAS:**
   In the TrueNAS Web UI (**Datasets**), delete the parent dataset (e.g. `doombox/xcp-vm-backup`). This wipes the zvol and any uploaded ISOs.
3. **Clear Cached SSH Host Key on WSL:**
   Because a fresh OS install generates new SSH host keys, clear the old key for the target IP:
   ```bash
   ssh-keygen -R <assigned-ip>
   ```

#### Step 2: Run the Single-Command Automated Pipeline
```bash
vm-provisioner create <site> --stream --wait
```

This single command executes the complete pipeline:
- Auto-detects that the parent dataset and zvol are missing, creating the parent dataset (`type: FILESYSTEM`) and the thin-provisioned sparse zvol (`type: VOLUME`, `sparse: true`).
- Streams the cached, verified base OS image (`debian-12-generic-amd64.raw`) into the zvol over SSH with a live `dd` progress bar.
- Generates and uploads `cidata.iso` (with `root` and `admin` passwords, Netplan DHCP, and a unique `instance-id`).
- Creates the VM on TrueNAS (UEFI, DISK at `bootindex: 1`, virtual NIC on `br0`, CD-ROM at `bootindex: 2`, SPICE display).
- Powers on the VM and monitors port 22 until SSH answers.

#### Step 3: Verify Access
```bash
# SSH access (keys are accepted automatically):
ssh admin@<assigned-ip>

# Console login (via TrueNAS Serial Shell or Display):
# Username: root (or admin)
# Password: password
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

### `vm-provisioner create`
- **Syntax**: `vm-provisioner create [SITE] [--output-dir DIR] [--wait] [--ssh-timeout SEC] [--stream] [--force] [--keep-cidata] [--grub-timeout [0-9]] [--console-log]`
- **Purpose**: Fully automated provisioning pipeline. Builds `cidata.iso`, streams/creates the OS disk image, attaches network and storage devices, and powers on the VM.
- **Options**:
  - `--wait`: Blocks until dynamic IP is acquired and SSH port 22 is answering.
  - `--keep-cidata`: Retains rendered manifests in `site-conf/<site>/artifacts/` and prevents automatic post-boot hot-unplug of the seed drive on the VM for debugging.
  - `--grub-timeout [0-9]`: Holds the GRUB boot menu on screen for the specified number of seconds before autobooting (0 = default).
  - `--console-log`: Streams all systemd service startups and Cloud-Init execution steps live to the graphical console window.
- **Privileges**: User (WSL local).
- **Example**:
  ```bash
  vm-provisioner create just-in-thyme --wait --keep-cidata --grub-timeout 5 --console-log
  ```

### `vm-provisioner cleanup-seed`
- **Syntax**: `vm-provisioner cleanup-seed [SITE]`
- **Purpose**: Hot-unplugs and destroys the ephemeral NoCloud seed disk (`userdevice: 1`) and wipes its VDI from hypervisor storage after manual inspection is complete.
- **Example**:
  ```bash
  vm-provisioner cleanup-seed just-in-thyme
  ```

### `vm-provisioner status`
- **Syntax**: `vm-provisioner status [SITE]`
- **Purpose**: Queries live execution state directly from the hypervisor. Returns exit code 0 if running, 2 otherwise.
- **Example**:
  ```bash
  vm-provisioner status just-in-thyme
  ```

### `vm-provisioner destroy`
- **Syntax**: `vm-provisioner destroy [SITE]`
- **Purpose**: Stops and deletes the VM definition from the hypervisor. On TrueNAS, zvol disk data is preserved for safety; on XCP-ng, VM metadata is cleanly removed.
- **Example**:
  ```bash
  vm-provisioner destroy just-in-thyme
  ```

### `vm-provisioner rescue`
- **Syntax**: `vm-provisioner rescue [SITE] [--iso ISO_NAME] [--sr SR_NAME] [--revert]`
- **Purpose**: Reboots the VM off a rescue ISO (e.g. `erasestation_26.12_1.iso` from an ISO SR), keeping the provisioned OS disk attached as `/dev/xvda` for offline forensic examination. When passed `--revert`, ejects the rescue CD, restores the OS disk as bootable, and boots back into the regular OS.
- **Example**:
  ```bash
  # Boot into rescue mode
  vm-provisioner rescue just-in-thyme --iso erasestation_26.12_1.iso

  # Restore normal boot
  vm-provisioner rescue just-in-thyme --revert
  ```

### `vm-provisioner render-iso`
- **Syntax**: `vm-provisioner render-iso [SITE] [-o OUT.iso] [--render-only]`
- **Purpose**: Renders NoCloud `user-data`, `meta-data`, and `network-config`. When `--render-only` is passed, prints the exact configuration to stdout without building an ISO.
- **Example**:
  ```bash
  vm-provisioner render-iso just-in-thyme --render-only
  ```

### `vm-provisioner validate-site`
- **Syntax**: `vm-provisioner validate-site [SITE]`
- **Purpose**: Validates profile syntax, verifies credentials, and checks for MAC collisions across profiles and active network ARP caches.
- **Example**:
  ```bash
  vm-provisioner validate-site just-in-thyme
  ```

### `vm-provisioner generate-mac`
- **Syntax**: `vm-provisioner generate-mac [--prefix PREFIX]`
- **Purpose**: Generates a random, collision-free MAC address (default prefix `52:54:00`).
- **Example**:
  ```bash
  vm-provisioner generate-mac
  ```

### `vm-provisioner get-image-hash`
- **Syntax**: `vm-provisioner get-image-hash [TARGET] [--update]`
- **Purpose**: Queries upstream distribution mirrors (Debian/Ubuntu) for official SHA256/SHA512 checksums. If `--update` is passed, writes the checksum directly into the site profile.
- **Example**:
  ```bash
  vm-provisioner get-image-hash just-in-thyme --update
  ```

### `vm-provisioner show-path`
- **Syntax**: `vm-provisioner show-path [SITE]`
- **Purpose**: Displays the exact filesystem locations for a site profile's directory, `vm-provisioner.conf`, external secrets file, and generated artifacts without needing deep filesystem knowledge.
- **Example**:
  ```bash
  vm-provisioner show-path just-in-thyme
  ```

### `vm-provisioner edit`
- **Syntax**: `vm-provisioner edit [SITE] [--secrets]`
- **Purpose**: Opens the site's `vm-provisioner.conf` (or external secrets file if `--secrets` is passed) in `$EDITOR` (or `nano`/`vim`), eliminating the need to memorize XDG directory paths.
- **Example**:
  ```bash
  # Edit main machine configuration
  vm-provisioner edit just-in-thyme

  # Edit hypervisor credentials and console passwords
  vm-provisioner edit just-in-thyme --secrets
  ```