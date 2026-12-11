# Architecture & System Topology

`vm-provisioner` is a declarative, hypervisor-modular VM provisioning orchestrator designed to run from an operator's local workstation (WSL) and deploy production Linux guest instances onto remote virtualization hosts over the network.

## 1. System Topology & Tiers

The system is organized into four distinct operational tiers:

```mermaid
flowchart TD
    subgraph Tier1 [Tier 1: Operator Workstation - WSL]
        WSL[WSL Terminal / Zed Editor]
        ZipApp[dist/vm-provisioner.pyz]
        SiteConf[site-conf/site-name/]
        LocalCache[~/.cache/vm-provisioner/]
    end

    subgraph Tier2 [Tier 2: TrueNAS SCALE Node]
        TN_API[WebSocket API - /websocket]
        TN_ZFS[ZFS Storage Pool - tank/vms]
        TN_KVM[KVM Hypervisor]
    end

    subgraph Tier3 [Tier 3: XCP-ng Virtualization Pool]
        XCP_Master[XCP-ng Pool Master]
        XCP_SR[Storage Repository - NFS / iSCSI]
    end

    subgraph Tier4 [Tier 4: Provisioned Linux Guest]
        GuestVM[Linux VM - Debian/Ubuntu]
        CloudInit[NoCloud Cloud-Init Agent]
        Netplan[Netplan v2 - MAC Matched]
        Services[Target Services - Borg Backup / Orchestrator]
    end

    WSL --> ZipApp
    ZipApp --> SiteConf
    ZipApp --> LocalCache
    ZipApp -->|WebSocket JSON-RPC 2.0 / Bearer Auth| TN_API
    ZipApp -.->|Future xe / XenAPI| XCP_Master
    TN_API --> TN_ZFS
    TN_API --> TN_KVM
    TN_ZFS -->|NFS Export / iSCSI Target| XCP_SR
    TN_KVM --> GuestVM
    GuestVM --> CloudInit
    CloudInit --> Netplan
    CloudInit --> Services
```

### Tier Descriptions

1. **Tier 1: Operator Workstation (Canonical WSL Environment)**
   - Runs on the administrator's local machine.
   - Contains the project repository, version control (`jj`), upstream configuration templates (`conf/`), and local site profiles (`site-conf/<site>/`).
   - Executes the pure Python 3.9+ standard library engine (`dist/vm-provisioner.pyz`).
   - Downloads, cryptographically verifies, and caches base cloud images.
   - Builds localized NoCloud `cidata.iso` volumes using `xorriso` or `genisoimage`.

2. **Tier 2: TrueNAS SCALE Node (Storage & Hypervisor)**
   - Houses the physical ZFS storage pools (e.g. `tank/vms`).
   - Provides the TrueNAS SCALE REST/WebSocket API v2.0 for creating datasets, zvols, virtual machines, and managing virtual hardware.
   - Runs KVM/QEMU virtual machines under Linux kernel virtualization.
   - Can simultaneously serve as an NFS/iSCSI storage provider for external hypervisors (such as XCP-ng).

3. **Tier 3: XCP-ng Virtualization Pool (Production Ready)**
   - Enterprise Xen-based virtualization environment.
   - Mounts local or shared Storage Repositories (SRs, such as `"Local storage"` or TrueNAS NFS shares).
   - Managed directly via Dom0 port 443 using native XenAPI XML-RPC and HTTP PUT VDI image streaming.

4. **Tier 4: Provisioned Guest OS**
   - Headless cloud-init enabled Linux distribution (Debian 12 Bookworm or Ubuntu Server).
   - Bootstrapped via NoCloud ISO on first boot.
   - Network interfaces deterministically bound by hardware MAC address.
   - Hardened out-of-the-box (password authentication disabled, SSH keys installed, firewall enabled).

---

## 2. The 90/10 Modular Architecture

To prevent vendor lock-in to any specific virtualization platform, `vm-provisioner` enforces a strict 90/10 architectural split:

```text
┌────────────────────────────────────────────────────────────────────────┐
│               90% Guest-Portable Layer (cloud-init/)                   │
│                                                                        │
│  - cloud-init/user-data.tpl      (Packages, users, keys, mounts, UFW)  │
│  - cloud-init/meta-data.tpl      (Instance ID, hostname)               │
│  - cloud-init/network-config.tpl (Netplan v2 matched by MAC address)   │
│                                                                        │
│  Identical across TrueNAS SCALE (KVM), XCP-ng (Xen), and libvirt       │
└───────────────────────────────────┬────────────────────────────────────┘
                                    │
┌───────────────────────────────────┴────────────────────────────────────┐
│              10% Pluggable Driver Layer (src/vm_provisioner/drivers/)  │
│                                                                        │
│  - base_driver.py                (Abstract lifecycle contract)         │
│  - drivers/truenas.py            (TrueNAS SCALE REST API v2.0 driver)  │
│  - drivers/xcpng.py              (XCP-ng native XenAPI XML-RPC driver) │
└────────────────────────────────────────────────────────────────────────┘
```

### Hypervisor Guest Code Auto-Injection Rule
Every VM target provisioned by `vm-provisioner` automatically injects the management guest agent appropriate for its hypervisor target to ensure zero-touch hypervisor telemetry, IP reporting, and clean shutdown coordination:
- **XCP-ng (`driver = "xcpng"`)**: Automatically injects `xe-guest-utilities` into packages and enables `xe-daemon` via `runcmd`. XenStore immediately receives guest IPs, memory stats, and OS version for display in Xen Orchestra / XenCenter.
- **TrueNAS SCALE / KVM (`driver = "truenas"`)**: Automatically injects `qemu-guest-agent` into packages and enables `qemu-guest-agent` via `runcmd`. QEMU Guest Agent communicates over the VirtIO serial channel to report guest network interfaces and state.

### Why Netplan MAC Matching is Critical
Kernel interface naming is non-deterministic across hypervisors:
- TrueNAS SCALE KVM: VirtIO NICs appear as `enp0s3` or `enp0s4`.
- XCP-ng Xen: Virtual interfaces appear as `eth0`.
- libvirt / bare metal: Interfaces appear as `ens3` or `eno1`.

By configuring Netplan v2 to match on hardware MAC address (`match: { macaddress: "..." }`) and rename the matched interface to `eth0`, the exact same Cloud-Init ISO runs unmodified across every hypervisor backend.

### MAC Collision Prevention & Storage Decoupling
1. **Dynamic MAC Generation**: Every site profile is assigned a unique `52:54:00:xx:xx:xx` address upon creation via `admin/site-profile.sh` or `vm-provisioner generate-mac`.
2. **Multi-Source Collision Probing**: During `validate-site` and `create`, the engine checks other site profiles, the local subnet's ARP/neighbor table (`/proc/net/arp`, `ip neigh`), and the hypervisor's registered VM hardware.
3. **Decoupled Storage Mounts**: Guest storage mounts (e.g. NFS shares) are optional and intentionally left empty initially (`entries = []`). SSH public keys provide immediate administrative access, and `nfs-common` is pre-installed in the guest, allowing the operator to inspect and mount storage targets manually or via orchestrator once inside the VM.
4. **Host Bridge Provisioning (Console Menu)**: TrueNAS SCALE hypervisor networking requires a Linux bridge (`br0`) containing the physical uplink port (`enp1s0`). Because configuring bridges in the TrueNAS Web UI causes temporary disconnection and automatic rollback, the bridge should be created via the **Console Setup Menu (`1) Configure Network Interfaces`)** on the TrueNAS machine.

---

## 3. Account & Credential Separation Architecture

A central architectural question is how accounts, tokens, and storage permissions are segregated across systems:

> **Key Rule**: The user account used by `vm-provisioner` to manage TrueNAS is **completely separate** from the storage authentication used by an XCP-ng Storage Repository (SR).

The system recognizes four distinct account domains:

| Domain | Role & Purpose | Where Configured | Protocol / Auth |
| :--- | :--- | :--- | :--- |
| **1. WSL Operator** | Runs `vm-provisioner` CLI, builds ISOs, manages git/jj | WSL Workstation | Local user account |
| **2. TrueNAS API Service Account** | Creates ZFS zvols, uploads ISOs, creates & starts KVM VMs | TrueNAS SCALE (`Credentials -> API Keys`) | HTTP Bearer Token (`site-conf/<site>/api-token`) |
| **3. XCP-ng Storage Repository (SR)** | Allows XCP-ng hypervisors to read/write VM disks on TrueNAS | TrueNAS NFS Export or iSCSI Target | **NFS:** Host IP network rule (no user)<br>**iSCSI:** CHAP initiator/target secrets |
| **4. Provisioned Guest OS Users** | Break-glass admin (UID 1000 at `/usr/local/home/`) & directory/human accounts (UID 2000+) | `cloud-init/user-data.tpl` | SSH Public Key (ED25519) |

### Why TrueNAS API Account $\neq$ XCP-ng SR Account

1. **Management Plane vs. Storage Plane**:
   - `vm-provisioner` talks to the TrueNAS **Management Plane** (REST API) to allocate storage and spin up VMs.
   - XCP-ng talks to the TrueNAS **Data/Storage Plane** (NFS/iSCSI kernel services) to store virtual disk images (VDIs).
2. **Authentication Mechanisms**:
   - The TrueNAS API uses a cryptographic API key generated in the web UI.
   - TrueNAS NFS shares use host IP allowlisting (e.g. allowing `192.168.1.10/32` belonging to the XCP-ng host), mapped to `maproot_user=root` or `nobody`. No TrueNAS user account login is used by NFS clients.
3. **Privilege Isolation**:
   - If an XCP-ng host is compromised, it only has access to its assigned NFS export dataset. It cannot access the TrueNAS REST API, delete other datasets, or manage hypervisor settings.
   - If a TrueNAS API token is revoked, storage operations on existing XCP-ng NFS SRs continue uninterrupted.
