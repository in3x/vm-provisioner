# Problems for Future Me

This file tracks deferred technical debt, transition migrations, and future cleanups for `vm-provisioner`.

---

### [2026-12-08] Per-VM Encrypted Datasets for NFS Repositories (NIST SP 800-88 Cryptographic Erase)

- **Issue**: When creating virtual machines on NFS storage (e.g. TrueNAS-backed NFS Storage Repositories for XCP-ng or Linux hypervisors), each VM's disks and file sets should reside in their own dedicated dataset with an optional encryption toggle (`encryption = true | false`).
- **Context & Security Principle**: Isolating each VM into its own dedicated encrypted dataset allows instantaneous, cryptographically secure sanitization (NIST SP 800-88 Rev. 1 Cryptographic Erase / Purge). When a virtual machine is destroyed or decommissioned, throwing away or destroying its dataset encryption key renders all underlying disk blocks mathematically unrecoverable without requiring long, high-overhead disk scrubbing or physical overwriting.
- **Why Deferred**: Currently focusing on core single-command provisioning and driver stability across TrueNAS and XCP-ng using standard pool/dataset and Storage Repository targets (`Local storage` and existing NFS SRs).
- **Trigger / Criteria for Future Me**: When implementing advanced multi-tenant NFS provisioning or automated TrueNAS/XCP-ng dataset management, add `encrypted_dataset = true|false` to `[storage]` in `vm-provisioner.conf` and integrate dataset key lifecycle management into `create_vm` and `destroy_vm`.

---

### [2026-12-08] Secondary Application Data Disks (`[[storage.disks]]`)

- **Issue**: Certain application workloads (e.g. Gitea/Git repositories, PostgreSQL databases, Docker storage) require a separate secondary virtual drive isolated from the root OS disk (e.g. 64 GiB OS disk + 100 GiB `/var/lib/gitea` data disk).
- **Context & Architectural Blueprint**:
  1. **Configuration (`vm-provisioner.conf`)**: Under `[storage]`, define optional secondary disks via `[[storage.disks]]` table (specifying `name`, `disk_gb`, `mount`, and `fstype`).
  2. **10% Hypervisor Driver Layer**:
     - *TrueNAS SCALE*: Creates a second zvol `<pool>/<dataset>/<vm>-<name>` and attaches it as a DISK device at `order = 1010` (`/dev/sdb`).
     - *XCP-ng*: Creates a second VDI on the Storage Repository (`sr_name`) and attaches it as a VBD at `userdevice = "2"` (`/dev/xvdb`).
  3. **90% Cloud-Init Guest Layer**: Renders `disk_setup` and `fs_setup` in `cloud-init/user-data.tpl` to auto-partition the secondary drive with GPT, format it with the specified filesystem, and mount it via `/dev/disk/by-label/<label>`.
  4. **Preservation Benefit**: Enables detaching or preserving the application data volume during OS re-provisioning without wiping application data.
- **Why Deferred**: Focusing on stabilizing and validating the baseline single-disk provisioning pipeline across TrueNAS and XCP-ng before extending schema and drivers for multi-disk topology.
- **Trigger / Criteria for Future Me**: When implementing production application profiles (e.g. `gitea-server`), add `disks: list[dict[str, Any]]` to `SiteConfig`, update `cloud_init.py` with `disk_setup`/`fs_setup` templates, and add secondary disk creation to `TrueNASDriver` and `XCPngDriver`.
