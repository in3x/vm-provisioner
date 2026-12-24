# VM-Provisioner Operator Guide & Architecture

This guide provides a vendor-agnostic explanation of `vm-provisioner`. It explains how the commands operate in the **abstract** across hypervisors, how to validate hosts with the tester, and how to interpret diagnostic scorecards.

For vendor-specific instructions, parameters, and storage layouts, consult:
* [**TrueNAS SCALE Setup Guide**](truenas-setup.md)
* [**XCP-ng / XenServer Setup Guide**](xcpng-setup.md)

---

# Part 1: Simplified Operator Guide

This section is a concise, high-level summary of how to use `vm-provisioner`, what the pre-flight tester looks for, and how to read the output.

---

## 1. How to Use It (The 4-Step Abstract Workflow)

Regardless of the underlying virtualization platform, every virtual machine follows a predictable four-step lifecycle:

```mermaid
flowchart LR
    A[1. Validate Site] --> B[2. Pre-Flight Host]
    B --> C[3. Create & Boot]
    C --> D[4. Verify & Teardown]
```

### Step 1: Validate Your Local Profile
Before talking to any remote server, verify your local configuration syntax, credential permissions, and MAC address uniqueness:
```bash
vm-provisioner validate-site <site>
```

### Step 2: Test the Remote Hypervisor Host
Actively probe the hypervisor control plane to verify compute, memory, storage permissions, and networking before provisioning:
```bash
vm-provisioner preflight <site>
```

### Step 3: Provision the Virtual Machine
Deploy the machine, stream or clone storage, inject Cloud-Init, and wait for verified SSH access:
```bash
vm-provisioner create <site> --wait
```

### Step 4: Inspect or Destroy
Inspect real-time hypervisor state, or tear down the machine when finished:
```bash
vm-provisioner status <site>
vm-provisioner destroy <site>
```

---

## 2. What It's Looking For (The 4 Core Domains)

When you run `preflight`, the tester interrogates four foundational domains on the hypervisor host:

| Domain | What the Tester Verifies |
| :--- | :--- |
| **1. Access & Engine** | Valid API credentials, active session, hardware virtualization enabled (Intel VT-x / AMD-V / Xen HVM), and host not in maintenance mode. |
| **2. Resource Headroom** | Host has sufficient uncommitted physical RAM and vCPUs; target VM name does not collide with an existing machine. |
| **3. Storage Readiness** | Target storage pool or Storage Repository exists, is healthy, is writable (not read-only), and has enough unreserved capacity for the requested disk size. |
| **4. Network Integrity** | The bridge or virtual network uplink is active (`LINK_UP`), and the proposed MAC address is not already used by another VM on the hypervisor. |

---

## 3. How to Understand the Results

The tester returns a clean, symbol-coded scorecard:

* **`[✓] PASS`**: The subsystem is 100% verified and ready.
* **`[!] WARN`**: Non-blocking notice (e.g. golden template not found, so the system will automatically fall back to direct streaming; or low storage headroom). Provisioning will succeed.
* **`[✗] FAIL`**: Hard-blocking failure (e.g. invalid credentials, storage dataset configured read-only, missing bridge, or MAC collision). **Provisioning is halted.** Every failure includes an explicit remediation fix.

```text
========================================================================
[+] PREFLIGHT PASSED: Hypervisor host is 100% ready for provisioning!
    Run 'vm-provisioner create <site> --wait' to launch.
========================================================================
```

---

# Part 2: Detailed Technical Reference

This section provides an in-depth explanation of the commands in the abstract, detailed check mechanics, and diagnostic resolution procedures.

---

## 1. Abstract Command Architecture

`vm-provisioner` separates concerns into a **90% guest-portable layer** (Cloud-Init templates, Netplan v2 configuration, and CLI workflows) and a **10% hypervisor driver layer** (translating abstract intents into native WebSocket JSON-RPC or XML-RPC calls).

```mermaid
flowchart TD
    subgraph CoreEngine [90% Guest-Portable Core Engine]
        CLI[vm-provisioner CLI]
        Config[SiteConfig & External Secrets]
        CloudInit[NoCloud ISO Generator]
    end

    subgraph DriverAbstraction [10% Pluggable Driver Interface]
        BaseDriver[BaseDriver Contract]
        TNDriver[TrueNASDriver]
        XCPDriver[XCPngDriver]
    end

    CLI --> BaseDriver
    BaseDriver --> TNDriver
    BaseDriver --> XCPDriver
```

### The Ingestion Duality: Golden Templates vs. Direct Streaming
Every site profile supports two distinct storage deployment paths:

1. **Golden Fast-Clone Engine (Sub-Second Deployment)**:
   * **Abstract Concept**: A golden master OS disk is ingested once onto shared or local hypervisor storage and marked read-only. New machines branch from an immutable snapshot (`@golden` on TrueNAS, or a master VDI record on XCP-ng) via copy-on-write cloning in **under 500 milliseconds**.
   * **Network Footprint**: 0 bytes of OS data traverse the network during deployment; only the 380 KB Cloud-Init seed travels over the wire.
2. **Direct Block Streaming (Fallback Path)**:
   * **Abstract Concept**: When no template exists, `vm-provisioner` streams the raw OS image directly into the target virtual volume or VDI over an authenticated SSH pipe, applying in-flight console or bootloader patches without writing intermediate temporary disk copies.
   * **Reliability**: Guarantees that any site can be deployed from scratch even on clean hypervisors with no pre-existing templates.

---

## 2. In-Depth Pre-Flight Validation Matrix

The `vm-provisioner preflight <site>` command executes 11 distinct checks against the target hypervisor:

```mermaid
flowchart TD
    subgraph PreflightBattery [Pre-Flight Validation Engine]
        C1[1. Workstation Tooling] --> C2[2. Control Plane Auth]
        C2 --> C3[3. Compute Virtualization]
        C3 --> C4[4. Host Availability]
        C4 --> C5[5. Memory Headroom]
        C5 --> C6[6. VM Name Safety]
        C6 --> C7[7. Storage Health]
        C7 --> C8[8. Dataset Writability]
        C8 --> C9[9. Golden Template]
        C9 --> C10[10. Network Uplink]
        C10 --> C11[11. MAC Safety]
    end
```

### Detailed Check Descriptions

#### 1. Workstation Tooling
* **Method**: Verifies presence of `xorriso` or `genisoimage` in local `$PATH`.
* **Why it matters**: Cloud-Init NoCloud ISOs require rock-ridge and joliet extensions to be readable by Linux kernels.

#### 2. Control Plane Authentication
* **Method**: Performs live handshake and authentication (WebSocket DDP login on TrueNAS; XML-RPC session creation on XCP-ng).
* **Why it matters**: Guarantees tokens are valid and not expired before beginning deployment.

#### 3. Compute Virtualization Capabilities
* **Method**: Queries CPU virtualization extensions (KVM kernel modules on Linux; `hvm-3.0-x86_64` capability on Xen Dom0).
* **Why it matters**: Detects disabled BIOS virtualization flags or nested hypervisor restrictions before attempting to boot 64-bit guests.

#### 4. Host Operational State
* **Method**: Queries host maintenance status (`host.get_enabled`).
* **Why it matters**: Prevents provisioning against hosts evacuated for maintenance or pool upgrades.

#### 5. Memory Headroom
* **Method**: Compares uncommitted physical host RAM against requested `vm.memory_mb`.
* **Why it matters**: Type-1 hypervisors reject virtual machine power-on if physical allocation limits are exceeded.

#### 6. VM Name Uniqueness
* **Method**: Queries hypervisor inventory for `cfg.vm_name` and sanitized hostnames.
* **Why it matters**: Prevents overwriting or conflicting with existing virtual machines on the cluster.

#### 7. Storage Pool & Repository Health
* **Method**: Verifies ZFS pool status is `ONLINE` or Storage Repository PBDs are `currently_attached`.
* **Why it matters**: Rejects degraded, faulted, or detached storage backends.

#### 8. Dataset Writability & Write Segments
* **Method**: Tests dataset creation privileges and asserts that ZFS `readonly` is `off`.
* **Why it matters**: Prevents silent allocation failures on write-locked datasets.

#### 9. Golden Template Presence
* **Method**: Queries ZFS snapshot `@golden` or Xen template registry.
* **Why it matters**: Validates fast-cloning readiness, providing an advance warning if the run will fall back to direct streaming.

#### 10. Network Bridge & Carrier Detect
* **Method**: Verifies Linux Bridge (`br0`) or virtual network has active physical carrier interfaces (`LINK_STATE_UP`).
* **Why it matters**: Prevents spawning VMs into disconnected virtual networks.

#### 11. Hypervisor-Wide MAC Safety
* **Method**: Queries all virtual network interfaces across every active and stopped VM on the host.
* **Why it matters**: Guarantees ARP collision prevention across the entire virtualization estate.

---

## 3. Diagnostic Scorecard & Failure Remediation

When pre-flight encounters issues, it halts with clear diagnostic guidance:

| Check Failure | Root Cause | Remediation Procedure |
| :--- | :--- | :--- |
| **`[✗] Hypervisor Auth`** | Token expired or invalid endpoint URL | Run `vm-provisioner edit <site> --secrets` and verify token. |
| **`[✗] Compute Engine`** | VT-x / AMD-V disabled in BIOS | Enable hardware virtualization in host motherboard BIOS. |
| **`[✗] Host State`** | Host is in maintenance mode | Disable maintenance mode in hypervisor management console. |
| **`[✗] Memory Headroom`** | Host RAM exhausted | Lower `vm.memory_mb` in `vm-provisioner.conf` or free host RAM. |
| **`[✗] VM Name Safety`** | Machine already exists | Run `vm-provisioner destroy <site>` or choose a new `vm.name`. |
| **`[✗] Storage Readiness`** | Pool faulted or dataset read-only | Run `zfs set readonly=off <dataset>` or resolve pool faults. |
| **`[!] Golden Template`** | Snapshot or master VDI not found | Run `vm-provisioner create-template <site>` to ingest template. |
| **`[✗] Network Bridge`** | Bridge missing or link down | Set up `br0` on physical hypervisor console. |
| **`[✗] MAC Address Safety`**| Duplicate hardware address | Run `vm-provisioner generate-mac` to assign a unique address. |

---

## 4. Post-Boot Completion Verification

Once a VM is created, `vm-provisioner` verifies that the guest OS has fully booted and passed all Cloud-Init stages:

1. **SSH Verification Loop (`wait_for_ssh`)**: Polls TCP port 22 until the SSH daemon answers with a valid host banner.
2. **Ephemeral Scaffolding Eradication**: Automatically unplugs and destroys the secondary seed drive (`cleanup_seed_drive`), physically wiping temporary bootstrap credentials from the running guest OS.
3. **Console Readiness Banner**: The guest displays an automated provisioning completion banner on `/dev/console`, `/etc/issue`, and `/etc/motd`, restarting gettys so the screen refreshes with the active login prompt immediately.
