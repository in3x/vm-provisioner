# TrueNAS SCALE Hypervisor Setup Guide

This guide walks you through configuring **TrueNAS SCALE** (Electric Eel, Dragonfish, or Cobia) as a KVM hypervisor target for `vm-provisioner`.

---

## 1. Prerequisites & Components Needed to Start

Before creating virtual machines, prepare the storage and network foundations on TrueNAS and verify your WSL workstation tools.

### A. Workstation Tools (WSL)
On your local WSL environment, ensure `xorriso` (for building NoCloud seeds) and `python3` (3.9+) are installed:
```bash
sudo apt-get update && sudo apt-get install -y xorriso python3
```

### B. TrueNAS Storage Preparation
Decide where VM disks (zvols) and boot media will live on your TrueNAS ZFS pool:
1. Log in to the TrueNAS SCALE Web UI.
2. Navigate to **Datasets**.
3. Under your primary ZFS pool (e.g. `<pool>`), click **Add Dataset**:
   - **Dataset Name**: `vms` (giving a parent path of `<pool>/vms`)
   - **Dataset Type**: `Generic (Filesystem)`
4. When `vm-provisioner create` runs, it automatically manages zvols under this dataset (e.g. `/dev/zvol/<pool>/vms/<vm-name>-disk`) and uploads localized `cidata.iso` seed media into the dataset filesystem.

### C. TrueNAS Service Account & API Key
While you can use an API key from the built-in `admin` user for quick initial testing, we recommend creating a dedicated service account:
1. In the TrueNAS Web UI, navigate to **Credentials → Local Users → Add**:
   - **Username**: `vm-provisioner`
   - **Shell**: `nologin` (or `bash` if streaming raw images directly over SSH)
   - **Auxiliary Groups**: `builtin_administrators` (or assign custom RBAC in TrueNAS 24.04+)
2. In TrueNAS 24.04+ (Dragonfish / Electric Eel), assign role privileges:
   - `Virtual Machine Management (Read/Write)`
   - `Dataset Management (Read/Write)`
3. Navigate to **Credentials → API Keys → Add**:
   - **Name**: `vm-provisioner-key`
   - **User**: `vm-provisioner`
   - Copy the generated API key string immediately (you will paste this into your external secrets file via `vm-provisioner edit <site> --secrets`).

### D. Linux Bridge (`br0`) Setup via Console
To allow VMs to acquire DHCP addresses, access the LAN/Internet, and mount TrueNAS NFS shares directly, a Linux Bridge (`br0`) is required.

> **Operational Warning**: Do **not** create the bridge through the TrueNAS Web UI. Modifying the physical interface you are connected through triggers an HTTP session disconnect during TrueNAS's 60-second test window, causing automatic rollback.

**The Reliable Method: Configure from the Physical Console / IPMI**:
1. Connect to the TrueNAS physical console, IPMI, or local KVM screen.
2. In the TrueNAS Console Setup Menu, select:
   ```text
   1) Configure Network Interfaces
   ```
3. Edit your physical uplink interface (e.g. `enp1s0`):
   - Remove any static IP address and uncheck DHCP (leave the physical port unconfigured).
4. Select **Add Interface**:
   - **Type**: `Bridge`
   - **Name**: `br0`
   - **Bridge Members**: Select your physical interface (`<physical-nic>`, e.g. `enp1s0`)
   - **IP Configuration**: Enable DHCP or assign your TrueNAS static IP (e.g. `<truenas-host-ip>/<cidr>` with gateway `<gateway-ip>`)
5. Save and commit. `vm-provisioner` will automatically detect `br0` and bind virtual NICs to it.

---

## 2. Minimal Site Profile Configuration

`vm-provisioner` enforces the `xdg-site-conf-pattern`. The repository remains 100% stateless code, while concrete machine profiles and credentials live entirely outside the repository under `~/.config/vm-provisioner/`.

### A. Initialize the Site Profile
Run the profile initialization script from the repository root:
```bash
admin/site-profile.sh truenas-test-vm
```
This initializes:
* `~/.config/vm-provisioner/site-conf/truenas-test-vm/vm-provisioner.conf` (machine configuration)
* `~/.config/vm-provisioner/secrets/truenas-test-vm.toml` (external credentials, chmod 0600)

### B. Add Your API Token
Open the external secrets file using `vm-provisioner edit` (or `admin/site-profile.sh --secrets`):
```bash
vm-provisioner edit truenas-test-vm --secrets
```
Paste your TrueNAS API key into the credentials file (enforcing permissions `0600`):
```toml
# ~/.config/vm-provisioner/secrets/truenas-test-vm.toml
hypervisor_token = "YOUR_TRUENAS_API_KEY_HERE"
```
*(Tip: Run `vm-provisioner show-path truenas-test-vm` at any time to view the exact filesystem paths).*

### C. Minimal `vm-provisioner.conf`
Edit the profile with `vm-provisioner edit truenas-test-vm` (opens `~/.config/vm-provisioner/site-conf/truenas-test-vm/vm-provisioner.conf` in `$EDITOR`). A minimal, working configuration requires only these core fields:

```toml
driver = "truenas"

[hypervisor]
endpoint = "https://<truenas-host-ip>"  # Your TrueNAS SCALE IP or hostname
verify_ssl = false                  # Set false for self-signed certificates
timeout_sec = 30

[storage]
pool = "<pool>"                     # Primary ZFS storage pool name
dataset = "vms"                     # Parent dataset for VM zvols and ISOs
sparse = true                       # Thin provisioning (saves physical space)

[image]
# IMPORTANT FOR KVM/TRUENAS: Use 'generic' (NOT 'genericcloud').
# The 'generic' image includes SATA AHCI drivers needed to read the cidata.iso.
url = "https://cloud.debian.org/images/cloud/bookworm/latest/debian-12-generic-amd64.raw"
sha256 = "32bc19d928787d384a96851985457f9cb7670bdeef0a5ea59b233191e300ef0bb42ba0cc61abca0b5f79c81c8658639d79f836a6f863a68950de84ba37997ac1"

[vm]
name = "truenas-test-vm"
vcpus = 2
memory_mb = 4096
disk_gb = 64
mac_address = "52:54:00:a1:b2:c3"   # Unique MAC generated by site-profile.sh

[network]
mode = "dhcp"                       # Use router DHCP (or "static" if needed)
nic_attach = ""                     # Empty auto-detects br0; or specify "br0"

[ssh]
authorized_keys = [
  "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI... operator@workstation"
]

[hardening]
disable_password_auth = true
enable_firewall = true
```

> **Detailed Options Reference**: For advanced features like break-glass user identities, NFS guest mounts, Diceware ceremonies, and local user mappings, consult [`docs/design.md`](design.md) and the fully commented template at [`conf/vm-provisioner.conf`](../conf/vm-provisioner.conf).

---

## 3. The VM Development Lifecycle

Follow this step-by-step cycle to validate, provision, iterate, and promote your VM.

```text
[1. Data Setup] ──► [2. Validate] ──► [3. Create & Boot] ──► [4. Verify & Use] ──► [5. Destroy/Iterate]
                                                                                            │
                                                                       (Transition to Prod) ▼
                                                                         [Layer 3: updates-notify]
```

### Step 1: Data Setup & Validation
Verify syntax, network reachability, and MAC collision safety without touching the hypervisor, then actively probe the host:
```bash
# 1. Validate local profile syntax and secrets permissions
vm-provisioner validate-site truenas-test-vm

# 2. Actively probe TrueNAS host readiness (pool health, dataset writability, bridge status)
vm-provisioner preflight truenas-test-vm

# 3. Inspect rendered Cloud-Init manifests (dry run)
vm-provisioner render-iso truenas-test-vm --render-only
```

### Step 2: Provision & Boot (Single Command)
Run the automated provisioning pipeline:
```bash
vm-provisioner create truenas-test-vm --stream --wait
```
This single command executes the complete Layer 1 lifecycle:
1. Downloads and SHA256-verifies `debian-12-generic-amd64.raw` into `~/.cache/vm-provisioner/images/`.
2. Automatically creates the thin-provisioned sparse zvol `/dev/zvol/<pool>/vms/truenas-test-vm-disk`.
3. Streams the verified OS image into the zvol over SSH.
4. Generates and uploads the NoCloud `cidata.iso` seed drive to TrueNAS.
5. Configures the VM (UEFI, OS disk at `bootindex: 1`, CD-ROM at `bootindex: 2`, virtual NIC on `br0`).
6. Powers on the VM, discovers the dynamically leased DHCP IP, and waits until SSH port 22 is open.

### Step 3: Verify Access
Connect to your freshly provisioned virtual machine:
```bash
# SSH access (keys are pre-installed; root is locked)
ssh admin@<assigned-ip>

# Inspect live hypervisor status
vm-provisioner status truenas-test-vm
```

### Step 4: Ephemeral Development / Destroy Cycle
When modifying configuration or iterating during development, tear down the VM definition:
```bash
vm-provisioner destroy truenas-test-vm
```
* On TrueNAS, `destroy` stops and removes the virtual machine hardware definition while **preserving the zvol disk** to prevent accidental data loss.

### Step 5: Clean-Slate Scrub (Starting Completely Fresh)
To perform an end-to-end scrub and re-install:
1. Destroy the VM definition:
   ```bash
   vm-provisioner destroy truenas-test-vm
   ```
2. Delete the zvol and uploaded ISO in TrueNAS Web UI (**Datasets → `<pool>/vms`**), or via SSH:
   ```bash
   ssh root@<truenas-host-ip> "zfs destroy <pool>/vms/truenas-test-vm-disk"
   ```
3. Clear any cached SSH host key for the recycled IP:
   ```bash
   ssh-keygen -R <assigned-ip>
   ```
4. Re-run creation:
   ```bash
   vm-provisioner create truenas-test-vm --stream --wait
   ```

---

## 5. Storage Isolation: Why Template Fast-Cloning is an Anti-Pattern

`vm-provisioner` strictly enforces **Standalone Disk Isolation** (see [Anti-Pattern #12](anti-patterns.md#12-fast-cloning-templates-without-chain-decoupling-vhd--zfs-dependency-chains)). While fast-cloning via `zfs clone` allows sub-second disk instantiation, it introduces an **extreme risk of cascade destruction**:

```mermaid
flowchart TD
    subgraph MasterTemplate [Golden Template Zvol]
        MasterZvol[<pool>/vms/debian-12-golden-disk]
        MasterSnap[<pool>/vms/debian-12-golden-disk@golden]
        MasterZvol --> MasterSnap
    end

    subgraph ClonedVMs [Child VMs - Dependent Clones]
        VM1[<pool>/vms/app-node-01-disk]
        VM2[<pool>/vms/app-node-02-disk]
    end

    MasterSnap ==>|Origin Pointer: Hard ZFS Lock| VM1
    MasterSnap ==>|Origin Pointer: Hard ZFS Lock| VM2

    classDef danger fill:#ff4444,stroke:#333,stroke-width:2px,color:#fff;
    class MasterSnap danger;
```

---

### The Three Critical Dangers of ZFS Clones

#### 1. Immutable Parent Snapshot Locking
In ZFS, a child clone (`zfs.snapshot.clone`) is permanently tethered to its origin snapshot (`@golden`).
* **ZFS strictly forbids deleting the parent snapshot while any child clone exists**.
* If you run `zfs destroy <pool>/vms/debian-12-golden-disk@golden`, ZFS rejects it with:
  ```text
  cannot destroy '...': snapshot has dependent clones
  ```

#### 2. The Mass Destruction Hazard (`zfs destroy -R`)
If an operator tries to bypass the lock using TrueNAS Web UI or command line recursive destruction (`zfs destroy -R` or `pool.dataset.delete` with `recursive=True`):
* **ZFS WILL RECURSIVELY DESTROY ALL ACTIVE PRODUCTION VMS CLONED FROM THE TEMPLATE!**
* A single command intended to delete the template can permanently eradicate your entire fleet of virtual machine disks.

#### 3. The `zfs promote` Entanglement Minefield
To decouple a clone from its parent, ZFS provides `zfs promote`. However, `zfs promote <child>` reverses the hierarchy: the child becomes the parent, the original template becomes a clone of the child, and all sibling VMs now depend on that child! If that child VM is ever deleted, the remaining VMs lose their backing blocks.

---

### Guardrails Implemented in `vm-provisioner`

To accommodate this extreme danger safely, `vm-provisioner` enforces strict safety invariants:

1. **Active Clone Dependency Audit**:
   `vm-provisioner destroy-template` queries the TrueNAS API (`zfs.snapshot.query`) for active clones *before* attempting deletion. If any child VM is still attached to the snapshot, execution halts immediately with an explicit error listing every blocking VM.
2. **Strictly Non-Recursive Deletion**:
   `vm-provisioner` never issues recursive dataset deletion commands for templates.
3. **Audit Your ZFS Dependencies**:
   You can inspect all active clone dependencies directly on TrueNAS via SSH:
   ```bash
   ssh root@<truenas-host-ip> "zfs list -t snapshot -o name,clones"
   ```

---

### Operational Walkthrough: Using TrueNAS Golden Templates

#### Step 1: Ingest the Golden Template (One-Time Setup)
Stream the 3.0 GiB base image once to TrueNAS to create the golden zvol and snapshot:
```bash
vm-provisioner create-template truenas-test-vm --name debian-12-golden
```
This creates:
* `/dev/zvol/<pool>/vms/debian-12-golden-disk`
* Snapshot: `<pool>/vms/debian-12-golden-disk@golden`

#### Step 2: Instant VM Fast-Cloning
In `~/.config/vm-provisioner/site-conf/<site>/vm-provisioner.conf`, declare the template:
```toml
[vm]
name = "app-node-01"
template = "debian-12-golden"
vcpus = 2
memory_mb = 4096
disk_gb = 64
```
Run creation:
```bash
vm-provisioner create app-node-01 --wait
```
* TrueNAS clones the zvol in **0.01 seconds** (`zfs.snapshot.clone`).
* The 3.0 GiB upload over Wi-Fi is **100% skipped**.
* The VM boots in seconds.

#### Step 3: Safe Template Decommissioning
When upgrading base OS images, delete the child VMs first:
```bash
# 1. Destroy child VMs first
vm-provisioner destroy app-node-01
ssh root@<truenas-host-ip> "zfs destroy <pool>/vms/app-node-01-disk"

# 2. Safely destroy the golden template (guardrail will verify 0 clones remain)
vm-provisioner destroy-template truenas-test-vm --name debian-12-golden
```

#### Step 4: Detaching a Long-Lived VM from the Golden Template (`zfs send` / `zfs receive`)
If an ephemeral VM evolves into a permanent production host, you can sever its storage dependency on the `@golden` snapshot without downtime:

1. Create a point-in-time snapshot of the child zvol:
   ```bash
   ssh root@<truenas-host-ip> "zfs snapshot <pool>/vms/app-node-01-disk@detach"
   ```
2. Replicate it to a new standalone zvol (creates a fully independent block sequence):
   ```bash
   ssh root@<truenas-host-ip> "zfs send <pool>/vms/app-node-01-disk@detach | zfs receive <pool>/vms/app-node-01-standalone-disk"
   ```
3. Swap the zvol in place:
   ```bash
   ssh root@<truenas-host-ip> "zfs destroy <pool>/vms/app-node-01-disk && zfs rename <pool>/vms/app-node-01-standalone-disk <pool>/vms/app-node-01-disk"
   ```
The child zvol is now a standalone volume with zero origin links to `<pool>/vms/debian-12-golden-disk@golden`, freeing the golden template to be upgraded or deleted.
