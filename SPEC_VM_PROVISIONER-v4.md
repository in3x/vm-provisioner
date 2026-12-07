# Project Directive: `vm-provisioner` (Phase 1)

## 1. Workspace & Agent Execution Rules
* **Repository Path:** `~/Projects/vm-provisioner`
* **Shared Standards & `site-conf-pattern`:** Read and strictly adhere to all conventions in `~/Projects/z-standards`—specifically the **`site-conf-pattern` skill** (`conf/` upstream templates, `site-conf/<site>/` concrete production configs, deterministic CLI-arg-or-menu `resolve_site()`, and `admin/site-profile.sh` two-stage diff/merge lifecycle).
* **Version Control (`jj` only):** Use Jujutsu (`jj`) exclusively (`jj status`, `jj diff`, `jj new`). **Never run `git` commands.**
* **Execution Environment (Local WSL):** This repository runs from the operator's local **Windows Subsystem for Linux (WSL)** workstation to provision remote VMs over the network.
* **Host Prerequisites (WSL):** Verify `xorriso` or `genisoimage` is available for building NoCloud `cidata.iso` images; fail with a clear installation hint (`sudo apt-get install -y xorriso`) if missing.
* **Architecture & Packaging Philosophy:**
  * Implement the core provisioning engine in **Python 3.9+ using only the standard library** (`urllib.request`, `json`, `subprocess`, `pathlib`, `hashlib`, `argparse`, `logging`, `shutil`, `tempfile`), packaged via `python3 -m zipapp` into `dist/vm-provisioner.pyz`.
  * Use thin, hardened Bash wrappers (`set -euo pipefail`) for lifecycle, profile management (`admin/site-profile.sh`), and deployment tasks.

---

## 2. System Scope & Hypervisor Modularity
Build a hypervisor-modular VM provisioning and Cloud-Init bootstrapper that turns a declarative site profile into a running, SSH-accessible Linux VM ready to host services (such as the `xcp-ng-borg-backup` orchestrator).

1. **90% Guest Portability via NoCloud Cloud-Init:**
   * OS packages (`borgbackup`, `python3`, `openssh-server`, `nfs-common`), system users, SSH authorized keys, storage mounts (e.g., `/var/backups/borg-repo`), and firewall/sysctl hardening live in portable Cloud-Init templates (`user-data.tpl`, `meta-data.tpl`, `network-config.tpl`).
   * **Cross-Hypervisor Networking Rule:** Match network interfaces by **MAC address** (`match: { macaddress: "..." }`) in Netplan v2 `network-config.tpl` rather than interface names (`enp0s3` vs `eth0`) so configs work identically across TrueNAS SCALE, XCP-ng, and libvirt/KVM.
2. **10% Pluggable Hypervisor Driver Layer (`drivers/`):**
   * `base_driver.py`: Defines the abstract lifecycle contract (`create_vm()`, `destroy_vm()`, `status()`, `wait_for_ssh()`).
   * `drivers/truenas.py` (Phase 1 Target): Provisions VMs on **TrueNAS SCALE** via the TrueNAS REST/WebSocket API v2.0 (creating ZFS zvols/datasets, streaming SHA256-verified Debian/Ubuntu cloud images, uploading the NoCloud `cidata.iso`, configuring NIC/MAC, and starting the VM).
   * `drivers/xcpng.py` (Stub / Interface Ready): Clean placeholder demonstrating how future XCP-ng `xe` drivers plug in without changing Cloud-Init templates or CLI flags.

---

## 3. Site-Conf Pattern Implementation (`conf/`, `site-conf/`, `admin/site-profile.sh`)
Follow the **`site-conf-pattern` skill** from `~/Projects/z-standards` verbatim:
* **`conf/` (Canonical Upstream Templates):**
  * `conf/vm-provisioner.conf` (or `.json`/`.ini` matching `z-standards`): Upstream default template defining hypervisor endpoint, storage pool, base cloud image URL + SHA256, VM hardware sizing (`vcpus`, `memory_mb`, `disk_gb`), MAC address, IP/CIDR/gateway/DNS, SSH public keys, and mount points.
  * Avoid intermediate `.env` files; store concrete configuration files directly.
* **`site-conf/<site>/` (Concrete Site Profiles — Git/JJ Ignored for Local Secrets):**
  * Each target VM/site lives in its own directory (e.g., `site-conf/truenas-backup-vm/vm-provisioner.conf` and `site-conf/truenas-backup-vm/api-token` with `chmod 600`).
  * Include an example profile directory (e.g., `site-conf/example-truenas-vm/`) or generate via `admin/site-profile.sh`.
* **Deterministic Site Resolution (`resolve_site`):**
  * Never guess site profiles from hostnames, environment variables, or hidden state files.
  * When a CLI argument (`<site>`) is passed, validate `site-conf/<site>` exists and use it immediately.
  * When omitted in interactive invocations, display a numbered menu of directories inside `site-conf/`.
* **`admin/site-profile.sh`:**
  * Implements the two-stage lifecycle from `site-conf-pattern`:
    * **Run 1 (New Profile):** Copies canonical templates from `conf/` into `site-conf/<site>/`.
    * **Run N (Existing Profile):** Performs a structured diff/merge between new upstream keys in `conf/` and the customized files in `site-conf/<site>/`.

---

## 4. Required Repository Deliverables

Create the complete project structure under `~/Projects/vm-provisioner` following `z-standards`:

```text
~/Projects/vm-provisioner/
├── conf/
│   └── vm-provisioner.conf            # Canonical upstream template/defaults
├── site-conf/
│   └── .gitkeep                       # Concrete profiles live in site-conf/<site>/ (ignored by jj/git)
├── admin/
│   └── site-profile.sh                # Two-stage profile creator & upstream diff/merge tool
├── cloud-init/
│   ├── user-data.tpl                  # Packages, users, SSH keys, NFS/local mounts
│   ├── meta-data.tpl                  # Instance ID & hostname
│   └── network-config.tpl             # MAC-matched Netplan v2 static/DHCP config
├── src/vm_provisioner/
│   ├── __main__.py                    # CLI: create, destroy, status, render-iso, validate-site
│   ├── site_resolver.py               # Deterministic CLI-arg or interactive menu resolver for site-conf/<site>
│   ├── cloud_init.py                  # Template renderer & NoCloud cidata.iso builder (xorriso/genisoimage)
│   ├── image_cache.py                 # Downloads & SHA256-verifies base cloud images locally
│   ├── base_driver.py                 # Abstract hypervisor driver interface
│   └── drivers/
│       ├── __init__.py
│       ├── truenas.py                 # TrueNAS SCALE API v2.0 driver (Zvol + VM + ISO + boot)
│       └── xcpng.py                   # Stub driver documenting XCP-ng extension interface
├── scripts/
│   ├── build-zipapp.sh                # Builds dist/vm-provisioner.pyz (Python 3.9+ stdlib only)
│   ├── install.sh                     # Installs vm-provisioner.pyz locally in WSL
│   ├── uninstall.sh                   # Clean removal of installed local artifacts
│   └── self-backup.sh                 # Project/config backup script per z-standards
├── tests/
│   └── test_provisioner.py            # Stdlib unittest suite (site-conf resolution, ISO rendering, driver mocks)
└── README.md                          # Architecture, WSL setup, site-profile lifecycle, TrueNAS API guide, anti-patterns
```

---

## 5. Phased Execution Plan for Zed Agent
1. **Phase 1 (Inspect & Scaffold):** Read `~/Projects/z-standards` (including `site-conf-pattern`) and initialize `~/Projects/vm-provisioner` with `jj init`. Create `conf/`, `site-conf/`, `admin/site-profile.sh`, and `cloud-init/*.tpl`.
2. **Phase 2 (Core Engine & Driver):** Implement `src/vm_provisioner/*.py`, `drivers/truenas.py`, `scripts/build-zipapp.sh`, and `tests/test_provisioner.py`. Verify `unittest` passes and `dist/vm-provisioner.pyz` builds cleanly.
3. **Phase 3 (Lifecycle & Documentation):** Implement `scripts/install.sh`, `scripts/uninstall.sh`, `scripts/self-backup.sh`, and write `README.md` covering architecture, `site-profile.sh` usage, TrueNAS SCALE API token setup, security notes, and anti-patterns (no hardcoded secrets, no interface-name matching in Netplan, no hostname guessing). Summarize `jj status` and `jj diff`.
