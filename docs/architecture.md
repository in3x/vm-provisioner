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
    ZipApp -->|XenAPI XML-RPC / HTTPS & SSH| XCP_Master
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
   - Managed directly via Dom0 port 443 using native XenAPI XML-RPC, synchronous task-polling VDI streaming, secondary disk NoCloud seeding, and Golden Template fast-cloning.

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
119	4. **Host Bridge Provisioning (Console Menu)**: TrueNAS SCALE hypervisor networking requires a Linux bridge (`br0`) containing the physical uplink port (`enp1s0`). Because configuring bridges in the TrueNAS Web UI causes temporary disconnection and automatic rollback, the bridge should be created via the **Console Setup Menu (`1) Configure Network Interfaces`)** on the TrueNAS machine.
120	
121	---
122	
123	## 3. Media Delivery & In-Flight Stream Synchronization
124	
125	### Secondary Virtual Disk Seeding (`userdevice: 1`)
126	Traditional cloud provisioning models present NoCloud seeds as optical CD-ROM drives (`type: CD`). On XCP-ng / XenServer, attaching a VDI from a general-purpose disk Storage Repository (VHD/ext/NFS) as a CD drive causes:
127	1. XenCenter / Xen Orchestra warning indicators (red badge showing raw UUID because the disk is not located in an ISO library SR).
128	2. Guest kernel module auto-load timing issues (Debian cloud kernels only auto-load `isofs` on physical `/dev/sr*` devices).
129	
130	`vm-provisioner` solves this by attaching the seed data as a **secondary virtual disk** (`/dev/xvdb`, `userdevice: 1`, `type: Disk`, `unpluggable: True`). Cloud-Init's `DataSourceNoCloud` automatically probes all block devices, discovers the `cidata` filesystem label via `blkid`, and mounts it without optical emulation.
131	
132	### Synchronous Stream Flushing & Task Polling
133	During image streaming via Dom0's HTTP PUT `/import_raw_vdi`:
134	1. **Full Stream Read**: `urllib.request` explicitly reads the response body to EOF (`resp.read()`), ensuring all sectors are delivered before the socket closes.
135	2. **Task State Machine**: The client captures Dom0's `task-id` HTTP header and polls XenAPI `task.get_record` until `status == "success"`. This guarantees the hypervisor and backing storage have completed writing blocks to physical media before VBDs are attached or `VM.start` is invoked.
136	
137	### In-Flight Stream Patcher (`_ImageStreamPatcher`)
138	To avoid generating multi-gigabyte temporary files on the operator workstation, `vm-provisioner` uses an in-flight byte stream patcher during raw image transmission:
139	- **GRUB Timeout (`--grub-timeout [0-9]`)**: Replaces `b"set timeout=0"` with `b"set timeout=N"` (exact 13-byte match) to provide an interactive boot countdown in XenCenter/XO.
140	- **Primary Console Routing (`--console-log`)**: Swaps `b"console=tty0 console=ttyS0,115200"` to `b"console=ttyS0,115200 console=tty0"` (exact 33-byte match), promoting the XenCenter VGA console (`tty0`) to primary `/dev/console` so systemd startup units and Cloud-Init logs paint directly on the graphical screen. Decoupled from `--keep-cidata` so debug file retention does not silently rewrite kernel arguments.
141	
142	---
143	
144	## 4. The Golden Template Fast-Clone Architecture
145	
146	For high-frequency provisioning cycles over Wi-Fi, streaming 3.0 GiB OS images across the air introduces network latency, packet loss, and long wait times.
147	
148	```mermaid
149	flowchart TD
150	    subgraph Workstation [Operator Workstation - Wi-Fi]
151	        CLI[vm-provisioner create / create-template]
152	        SeedDisk[cidata 380 KB]
153	    end
154	
155	    subgraph StoragePool [Shared TrueNAS-VMs NFS / ZFS]
156	        GoldenVDI[(Golden Master VDI - debian-12-base)]
157	        ChildVDI[(Child VM Delta VDI - just-in-thyme)]
158	    end
159	
160	    subgraph Hypervisor [XCP-ng Dom0 / XenServer]
161	        MasterTpl[Golden Template Record]
162	        RunningVM[Guest VM - just-in-thyme]
163	    end
164	
165	    CLI -->|One-time upload 3.0 GB| GoldenVDI
166	    MasterTpl -.-> GoldenVDI
167	    CLI -->|XML-RPC VM.clone: 0.5s| MasterTpl
168	    MasterTpl -->|Copy-on-Write Clone| RunningVM
169	    GoldenVDI -->|Read-Only Parent| ChildVDI
170	    RunningVM --> ChildVDI
171	    CLI -->|Stream 380 KB over Wi-Fi| SeedDisk
172	    SeedDisk -->|Attach as userdevice 1| RunningVM
173	```
174	
### Hypervisor Fast-Clone & Seeding Matrix

| Hypervisor | Fast-Clone Primitive | Master Storage Object | Child VM Storage | NoCloud Seed Media | Ephemeral Cleanup Method |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **XCP-ng / XenServer** | Native XenAPI `VM.clone` | Read-only Golden Template Record + Master VDI | Thin CoW delta VDI on Dom0 / SR | Secondary virtual disk (`/dev/xvdb`, `userdevice: 1`) | `VBD.unplug` + `VDI.destroy` on SSH boot |
| **TrueNAS SCALE** | Native ZFS `zfs.snapshot.clone` | `<pool>/<dataset>/<template>-disk@golden` | Cloned zvol (`/dev/zvol/<pool>/<dataset>/<vm>-disk`) | Virtual SATA CD-ROM (`cidata.iso` upload) | Local ISO wipe on SSH boot |

### TrueNAS SCALE ZFS Fast-Clone Topology

```mermaid
flowchart TD
    subgraph StoragePool [TrueNAS ZFS Storage Pool]
        MasterZvol[<pool>/<dataset>/debian-12-golden-disk]
        MasterSnap[<pool>/<dataset>/debian-12-golden-disk@golden]
        MasterZvol --> MasterSnap
        ChildZvol[<pool>/<dataset>/app-node-01-disk]
        MasterSnap -.->|Copy-on-Write Origin Lock| ChildZvol
    end

    subgraph Compute [TrueNAS KVM Middleware]
        VM[KVM Virtual Machine - app-node-01]
        CDROM[SATA CD-ROM - cidata.iso]
    end

    VM -->|bootindex 1: VirtIO Disk| ChildZvol
    VM -->|bootindex 2: NoCloud Seed| CDROM
```

### Lifecycle Operations:
1. **One-Time Master Ingestion (`create-template`)**: The pristine OS image is uploaded once to the Storage Repository (XCP-ng) or streamed to a master zvol with `@golden` snapshot (TrueNAS), configured with a default 5-second GRUB window.
2. **Instant Sub-Second Provisioning (`create`)**: `VM.clone` (XCP-ng) or `zfs.snapshot.clone` (TrueNAS) clones the template in **under 500 milliseconds**.
3. **Minimal Over-The-Air Data**: Only the 380 KB Cloud-Init seed travels over Wi-Fi, reducing total VM deployment time from ~5 minutes to **under 5 seconds**.
4. **Steady-State Autonomy**: Cloud-Init applies the site profile's specific `grub_timeout` into `/etc/default/grub.d/99-timeout.cfg` on the child disk; the master template remains pristine and locked.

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
---

## 5. Dual-Layer Validation Architecture

To guarantee zero runtime surprises, `vm-provisioner` enforces a strict dual-layer testing pipeline before modifying any remote storage:

```mermaid
flowchart LR
    subgraph Layer1 [Layer 1: Offline Local Syntax]
        VS[vm-provisioner validate-site]
        Schema[TOML Schema & Syntax]
        Audit[Cloud-Init Users Access Audit]
        LocalMAC[Local Site-Conf MAC Collisions]
    end

    subgraph Layer2 [Layer 2: Active Remote Pre-Flight]
        PF[vm-provisioner preflight]
        Auth[Live WebSocket / XML-RPC Auth]
        Compute[Xen HVM / KVM Virtualization Engine]
        Storage[Storage Pool & Writable Datasets]
        Network[Linux Bridge & Live Hypervisor MAC Check]
    end

    Layer1 --> Layer2
```

1. **Layer 1: Offline Local Validation (`validate-site`)**:
   - Zero-network syntax and schema verification.
   - Audits Cloud-Init break-glass and local user accounts, verifying that every account has valid SSH keys or passwords.
   - Evaluates local `site-conf/` profiles to detect duplicate MAC addresses across configs.
2. **Layer 2: Active Hypervisor Pre-Flight (`preflight`)**:
   - Actively probes hypervisor control planes over WebSocket or XML-RPC.
   - Validates physical hardware virtualization extensions (Xen 64-bit HVM, KVM kernel modules).
   - Validates memory headroom, storage pool health, parent dataset write permissions, and network bridge carrier states.
   - Queries all active and stopped VM devices on the remote hypervisor to guarantee 100% MAC uniqueness across the estate.

---

## 6. Zero-Trust SSH Streaming Transport Tier

In private lab and homelab environments, hypervisors often use self-signed TLS certificates or bare IP endpoints where Web PKI (X.509) verification fails.

To prevent Man-in-the-Middle (MITM) attacks while eliminating certificate authority friction:
1. **Host-Key Pinned SSH Pipes**:
   - Both large raw OS images and small Cloud-Init seed files (`cidata.iso`) are streamed directly over authenticated SSH pipes (`ssh -o BatchMode=yes root@<host>`).
   - Transport authentication relies on SSH host-key pinning (`~/.ssh/known_hosts`), providing mutual authentication and encryption without Web PKI dependency.
2. **Native Platform Ingestion**:
   - **TrueNAS**: Directly pipes the ISO into `/mnt/<pool>/<dataset>/cidata.iso` via `cat > ...`.
   - **XCP-ng**: Directly pipes the raw seed bytes into Dom0's native `xe vdi-import uuid=<uuid> format=raw` over SSH, bypassing HTTP PUT upload limits on Dom0 port 443.
