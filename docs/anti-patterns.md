# Anti-Patterns: vm-provisioner

This document logs rejected architectural patterns and common operational traps encountered when provisioning virtual machines across TrueNAS SCALE, XCP-ng, and Linux hypervisors.

---

### 1. Using `debian-12-genericcloud` on TrueNAS KVM

- **The Anti-Pattern:** Selecting `debian-12-genericcloud-amd64.raw` as the base cloud image for local TrueNAS SCALE VMs.
- **Why It Fails:** Debian's `genericcloud` build uses `linux-image-cloud-amd64`, which strips out AHCI/SATA controller drivers specifically for AWS EC2 and Azure. Because TrueNAS SCALE attaches the NoCloud `cidata.iso` seed via a virtual SATA CD-ROM (`sata0`), the guest kernel cannot detect `/dev/sr0`. Cloud-Init fails to find `cidata.iso`, leaving the VM at `localhost login:` with no passwords, no hostname, and no network.
- **Approved Alternative:** Use Debian's standard `generic` image (`debian-12-generic-amd64.raw`). It includes the standard `linux-image-amd64` kernel with full AHCI and SATA support, detecting `cidata.iso` immediately on boot.

---

### 2. Booting Unwritten ZFS Zvols

- **The Anti-Pattern:** Powering on a virtual machine before the base OS image has finished streaming into the target ZFS zvol.
- **Why It Fails:** A newly created sparse zvol contains only 56 KiB of empty ZFS volume metadata (zero partitions, zero bootloader). When OVMF (UEFI firmware) inspects the disk, it finds no EFI System Partition and drops directly into the interactive UEFI Shell (`Shell>`).
- **Approved Alternative:** The engine automatically checks `_is_zvol_empty()` (detecting if `used < 100 MiB`). If the zvol is newly created or scrubbed, `create_vm` automatically streams the base image over SSH before powering on the VM.

---

### 3. Setting CD-ROM to `bootindex: 1` with Strict Boot Enabled

- **The Anti-Pattern:** Creating the virtual CD-ROM device with a lower `order` than the virtual hard disk on TrueNAS SCALE.
- **Why It Fails:** TrueNAS maps device `order` directly to QEMU `bootindex`. If CD-ROM gets `order: 1000` (`bootindex: 1`) and `-boot strict=on` is set, OVMF strictly attempts to boot from `cidata.iso`. Because `cidata.iso` is a NoCloud configuration seed (not a bootable OS installer), boot fails or halts.
- **Approved Alternative:** Explicitly enforce device ordering on TrueNAS:
  - `DISK`: `order: 1000` $\rightarrow$ `bootindex: 1`
  - `NIC`: `order: 1001`
  - `CDROM`: `order: 1002` $\rightarrow$ `bootindex: 2`
  - `DISPLAY`: `order: 1003`

---

### 4. Forcing Virtual Interface Renames in Netplan (`set-name: eth0`)

- **The Anti-Pattern:** Adding `set-name: eth0` to Netplan v2 configurations.
- **Why It Fails:** VirtIO NICs receive predictable kernel names (e.g. `enp0s3` or `ens3`). Requesting udev to rename a live interface during early boot introduces race conditions (`Device or resource busy`), which prevents `systemd-networkd` and DHCP clients from running.
- **Approved Alternative:** Match interfaces strictly by hardware MAC address (`match: { macaddress: "..." }`) and let Netplan bind DHCP directly to the kernel-assigned device name.

---

### 5. Creating Bridge Interfaces via the TrueNAS Web UI

- **The Anti-Pattern:** Modifying the physical interface you are connected through in the TrueNAS Web UI to build a Linux bridge (`br0`).
- **Why It Fails:** Rebinding `enp1s0` to `br0` causes an immediate TCP session disconnect. TrueNAS interprets this as a network configuration failure and automatically rolls back to the physical interface when its 60-second test timer expires.
- **Approved Alternative:** Configure `br0` from the **TrueNAS Console Setup Menu (`1) Configure Network Interfaces`)** on the physical machine, IPMI, or local console. Console configuration binds `br0` permanently without session rollbacks.

---

### 6. Passing Bare `name: root` inside Cloud-Init `users:` Block

- **The Anti-Pattern:** Including `- name: root` inside the `users:` array in `user-data`.
- **Why It Fails:** Cloud-Init's `cc_users_groups` module executes `useradd <name>` for every item in `users:`. When it attempts `useradd root`, Linux fails with exit code 9 (*"user 'root' already exists"*), which aborts the entire user setup module and prevents passwords from being assigned.
- **Approved Alternative:** Manage `root` using `disable_root: false` and `chpasswd` (or direct shadow hashes via `usermod -p`). Keep the `users:` array strictly for non-root users (like `admin`).

---

### 7. Declaring `gid` in Cloud-Init `users:` Array

- **The Anti-Pattern:** Adding `gid: 1000` under user definitions in `user-data`.
- **Why It Fails:** Cloud-Init's user schema enforces `additionalProperties: false` and explicitly rejects `gid` (`'gid' was unexpected`). This triggers `schema.py[WARNING]: Invalid cloud-config provided` during boot, and `useradd` ignores the property.
- **Approved Alternative:** Omit `gid` (Linux `useradd` automatically provisions a primary group matching the username) or specify the schema-compliant `primary_group: "<group_name>"`.

---

### 8. Using Deprecated `chpasswd.list` or Multiline Strings

- **The Anti-Pattern:** Formatting `chpasswd` as a multiline string `list: |\n root:password` or list of strings.
- **Why It Fails:** Cloud-Init $\ge 22.2$ deprecated `chpasswd.list` and emits deprecation warnings on boot, warning that multiline strings will become fatal errors in future releases.
- **Approved Alternative:** Use structured dictionary lists under `chpasswd.users:` with `name`, `password`, and `type: text` (or `hash`).

---

### 9. Fail-Open Hypervisor Checks during Decommissioning

- **The Anti-Pattern:** Catching network or RPC errors during snapshot clone queries and falling through into dataset deletion.
- **Why It Fails:** If the hypervisor API times out or drops during clone dependency verification, assuming "no clones exist" and deleting the template zvol triggers recursive cascade destruction of all active production VMs cloned from the template.
- **Approved Alternative:** All hypervisor dependency queries must fail closed: any network, RPC, or query error must immediately abort execution with a blocking `DriverError`.

---

### 10. Blindly Trusting Web PKI over Bare LAN IP Addresses

- **The Anti-Pattern:** Relying on HTTPS over raw local IP endpoints (`https://192.168.x.x`) with `verify_ssl = false` to upload raw disks or bootstrap seeds.
- **Why It Fails:** Disabling SSL verification permits Wi-Fi and LAN Man-in-the-Middle (MITM) attacks, allowing eavesdroppers to intercept Cloud-Init seeds containing root SSH keys and credentials.
- **Approved Alternative:** Stream sensitive bootstrap artifacts (`cidata.iso` and raw images) directly over an authenticated, host-key-pinned SSH pipe (`~/.ssh/known_hosts`), which provides mutual authentication and encryption without Web PKI certificate authority friction.

---

### 11. Coupling `--keep-cidata` to Console Log Kernel Patching

- **The Anti-Pattern:** Forcing in-flight kernel `console=` replacements whenever `--keep-cidata` is passed.
- **Why It Fails:** `--keep-cidata` is intended to retain debug manifests and seed block devices for post-boot inspection; it should not silently rewrite the guest bootloader kernel arguments.
- **Approved Alternative:** Keep `--keep-cidata` strictly focused on retention, and require explicit `--console-log` for in-flight console routing modifications.

---

### 12. Fast-Cloning Templates Without Chain Decoupling (VHD & ZFS Dependency Chains)

- **The Anti-Pattern:** Relying on hypervisor copy-on-write "Fast Clone" mechanisms (`zfs clone` on TrueNAS SCALE or VHD differencing fast-clones on XCP-ng) to provision production virtual machines.
- **Why It Fails / Root Cause:** Fast-cloning trades a few seconds of initial transfer time for dangerous, long-term storage dependency chains:
  1. **XCP-ng / XenServer (VHD Differencing Chains)**: Fast-cloning links child VHDs back to the parent template VHD. Over time, snapshots and clones grow chains toward Xen's hard 30-VHD limit, cause significant read-latency amplification, trigger VDI locks and timeouts during background leaf-coalesce operations on NFS SRs, and risk destroying every child VM if the parent VHD is ever damaged or moved.
  2. **TrueNAS SCALE (ZFS Snapshot Tethers & Cascade Destruction)**: Clones are permanently tethered to the parent snapshot (`@golden`). If an operator or automated cleanup executes recursive dataset destruction (`zfs destroy -R`) on the template, ZFS instantly eradicates every production child VM in the chain.
- **Approved Alternative:** Stream or copy the base OS image directly into an independent, unchained virtual disk (an independent zvol on TrueNAS, or a standalone base VHD on XCP-ng). While streaming takes ~45 seconds over the network, the resulting VM has **zero parent dependencies**, zero coalesce overhead, and can be deleted, backed up, or encrypted in total isolation without risking any other machine.
