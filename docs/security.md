# Security & Threat Model

This document outlines the security architecture, threat model, permission structures, and operational security recommendations for `vm-provisioner`.

## 1. Threat Model & Security Boundaries

```text
       [ WSL Workstation ]
               │
               ▼  (Boundary 1: REST API / Bearer Token)
     [ TrueNAS Control Plane ]
               │
               ├─────────────────────────┐
               ▼ (Boundary 2: Storage)    ▼ (Boundary 3: Guest Hypervisor)
       [ ZFS zvols / NFS ]         [ Linux VM Guest (KVM) ]
               ▲                         │
               │                         ▼ (Boundary 4: Network Services)
     [ XCP-ng Pool (SR) ]         [ Enterprise Network / Internet ]
```

### Boundary 1: Operator Workstation to Hypervisor Control Plane
- **Threat**: Interception, accidental repository leaks, or unauthorized issuance of hypervisor administrative commands.
- **Controls**:
  - API communications use TLS (HTTPS). When `verify_ssl = false` is configured for test environments, `vm-provisioner` emits a prominent security warning log on every execution.
  - **External Secrets Architecture**: Secrets (hypervisor tokens, passwords, connect keys) live outside the repository in `~/.config/vm-provisioner/secrets/<site>.toml` with permissions strictly enforced at `0600` (directory `0700`).
  - **Zero-Symlink Rule**: No symlinks to secrets are stored inside the repository worktree. This guarantees that `git`, `tar -h`, and directory transfers never dereference or package secret files into archives or commits.
  - **Pre-Flight User Access Audit**: During `validate-site`, `vm-provisioner` audits every user created by Cloud-Init, asserting that each user has viable SSH keys or passwords and failing fast before provisioning if an operator would be locked out on boot.
  - Site profiles (`site-conf/*/`) are permanently excluded from version control via `.gitignore`.
  - The repository backup script (`scripts/self-backup.sh`) restricts archive permissions to `0600`.

### Boundary 2: Storage Plane (TrueNAS ZFS to XCP-ng SR)
- **Threat**: Cross-tenant storage tampering or hypervisor breakout across hosts.
- **Controls**:
  - XCP-ng Storage Repositories (NFS or iSCSI) connect via isolated storage VLANs or dedicated direct links.
  - TrueNAS NFS exports are restricted by IP allowlisting (e.g. allowing only the XCP-ng pool master/hosts IP) with `maproot_user=root` scoped strictly to the `/mnt/tank/xcp-sr` dataset.
  - NFS exports do **not** use TrueNAS web user accounts or API tokens. A compromise of the XCP-ng storage mount cannot escalate to TrueNAS API administration.

### Boundary 3: Hypervisor to Guest Isolation
- **Threat**: Malicious guest escaping virtual hardware to compromise TrueNAS.
- **Controls**:
  - Linux KVM processes on TrueNAS SCALE run as unprivileged `qemu` service accounts.
  - Virtual disks are provisioned as raw ZFS zvols (`/dev/zvol/<pool>/<dataset>/<vm>`), preventing guest access to host root filesystems.
  - Virtual NICs use standard VirtIO network emulation.

### Boundary 4: Guest OS Services & Ingress
- **Threat**: Network unauthorized access to the newly deployed VM.
- **Controls**:
  - Cloud-Init permanently disables password-based SSH authentication (`ssh_pwauth: false` and `PasswordAuthentication no`).
  - System administrative user (`admin`) account is locked with no password set (`lock_passwd: true`); login is possible only via cryptographic SSH keys (ED25519/RSA).
  - Uncomplicated Firewall (`ufw`) is enabled during early boot, dropping all incoming traffic by default and allowing only OpenSSH on TCP port 22.

### Boundary 5: Ephemeral Bootstrap Secret Eradication
- **Threat**: Residual bootstrap secrets (initial Cloud-Init `user-data`, temporary credentials, injection manifests) lingering on hypervisor block storage or reachable via guest block devices after first boot.
- **Controls**:
  - **Hardware Bus & Storage Wiping**: On XCP-ng, the NoCloud seed drive is declared with `unpluggable: True`. As soon as `wait_for_ssh()` verifies machine initialization, `vm-provisioner` issues `VBD.unplug`, deletes the attachment record (`VBD.destroy`), and deletes the underlying VDI (`VDI.destroy`). The seed drive is physically removed from the hypervisor storage pool and guest PCI bus.
  - **Deterministic Byte Preservation**: In-flight stream modifications (`--grub-timeout [0-9]`) strictly enforce identical byte-length substitution. This eliminates memory/buffer overrun vulnerabilities and guarantees that ext4 inode pointers and block allocations remain mathematically aligned.
  - **Golden Template Immutability**: Golden master template VDIs are marked read-only. Child VMs run on isolated copy-on-write delta VDIs, guaranteeing that child VM mutations (such as local `update-grub` runs or root filesystem updates) can never modify the golden master image.

### Boundary 6: ZFS Storage Clone Dependency & Mass Deletion Hazard
- **Threat**: Accidental cascade destruction of all active virtual machine disks when managing or decommissioning TrueNAS ZFS golden templates.
- **Vulnerability**: In ZFS, child clones (`zfs clone`) are bound to their parent snapshot. Executing recursive destruction (`zfs destroy -R` or `recursive=True`) on a parent dataset permanently eradicates every child VM disk on the pool.
- **Controls**:
  - `vm-provisioner destroy-template` actively queries `zfs.snapshot.query` for dependent clones before deleting any dataset.
  - **Fail-Closed Dependency Audit**: If TrueNAS is unreachable or returns malformed data during dependency checks, deletion is hard-blocked immediately.
  - **Deep Origin Checking**: Inspects both `zfs.snapshot.query` clone lists and `pool.dataset.query` for datasets whose `origin` pointer links to the template snapshot or zvol.
  - If any active child VMs exist, deletion is hard-blocked with an explicit `EXTREME DANGER` error listing the blocking child volumes.
  - Non-recursive deletion: `vm-provisioner` strictly forbids recursive ZFS dataset deletion calls on template datasets (`recursive: False`).
  - **Production Detachment**: Long-lived VMs can be decoupled from the parent snapshot using local ZFS replication (`zfs send | zfs receive`) as documented in [`docs/truenas-setup.md`](truenas-setup.md).

### Boundary 7: Startup Seed Image & SSH Transport Security
- **Threat**: Interception or tampering of the ~380 KB Cloud-Init seed (`cidata.iso`) in transit or from inside the guest. The seed contains full administrative root access (SSH authorized keys, sudo rules, and network configs).
- **Vulnerability**: In private or lab infrastructure environments, hypervisors frequently use self-signed TLS certificates or bare IP addresses where `verify_ssl = false` is active, exposing HTTP multipart uploads to local Wi-Fi / LAN Man-in-the-Middle (MITM) attacks. Furthermore, un-ejected block devices (`/dev/sr0`, `/dev/xvdb`) expose seed credentials to unprivileged local users inside the guest.
- **Controls**:
  - **Host-Key Pinned SSH Streaming**: Sensitive seed data is piped directly over authenticated, host-key-pinned SSH connections (`ssh -o BatchMode=yes root@<host> "cat > /mnt/.../cidata.iso"` on TrueNAS, and `xe vdi-import` on XCP-ng Dom0), providing mutual cryptographic authentication without Web PKI dependencies.
  - **In-Guest Block Device Bleed Protection**: The seed disk is declared `unpluggable: True` on XCP-ng and hot-unplugged and deleted (`VBD.unplug` $\rightarrow$ `VBD.destroy` $\rightarrow$ `VDI.destroy`) immediately upon verified SSH boot.
  - **Local Workstation DAC Locking**: Temporary staging directories enforce `0700` and seed files enforce `0600`.

---

## 2. TrueNAS User Account & API Token Hardening

### Question: "Do I need a dedicated user account on TrueNAS?"
**Recommendation**: While you can generate an API key for the built-in `admin` account during initial testing, for production environments you should create a **dedicated service account**.

### Creating a Dedicated Service Account on TrueNAS SCALE
1. Navigate to **Credentials → Local Users → Add**.
2. Configure:
   - **Full Name**: `VM Provisioner Service Account`
   - **Username**: `vm-provisioner`
   - **Password**: Generate a secure random passphrase.
   - **Shell**: `nologin` (or `bash` if you intend to use SSH image streaming under this account).
   - **Auxiliary Groups**: `builtin_administrators` (or configure custom RBAC roles in TrueNAS 24.04+).
3. In TrueNAS SCALE 24.04+ (Electric Eel / Dragonfish), assign role-based privileges:
   - `Read and Write Virtual Machines`
   - `Read and Write Datasets`
4. Navigate to **Credentials → API Keys → Add**:
   - **Name**: `vm-provisioner-key`
   - **User**: Select `vm-provisioner`
   - Copy the generated API key immediately into `site-conf/<site>/api-token`.

---

## 3. Cryptographic Image Verification

To guard against supply chain tampering and corrupted downloads:
1. Every site profile requires an explicit `image.sha256` hexadecimal string (64 characters).
2. The core engine (`src/vm_provisioner/image_cache.py`) verifies the image file against this checksum using SHA256 before allowing it to be used.
3. If a hash mismatch is detected, the downloaded artifact is immediately deleted from disk, and execution halts with a clear error.
4. Images are downloaded to a `.part` file and atomically moved into place only after the SHA256 digest is verified.

---

## 4. Operational Checklist for Production Deployments

- [ ] **WSL Host**: Ensure `umask 077` or verify `site-conf/<site>/api-token` has permissions `0600`.
- [ ] **TrueNAS API**: Use a valid HTTPS certificate (Let's Encrypt or private enterprise CA) and keep `verify_ssl = true`.
- [ ] **TrueNAS Storage**: Dedicate an isolated ZFS dataset (e.g. `tank/vms`) with `sync=standard` or `sync=always`.
- [ ] **Network Separation**: Place the VM's virtual NIC on an isolated management or service VLAN rather than the hypervisor's untagged management network.
- [ ] **Guest SSH**: Provide only modern ED25519 public keys in `ssh.authorized_keys`.
- [ ] **Backups**: Run `scripts/self-backup.sh` regularly and copy the `chmod 600` tarball to secure offline storage.
