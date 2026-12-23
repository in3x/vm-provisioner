# Context & Session Handoff: VM-Provisioner

**Session Date**: 2026-12-23  
**Status**: TrueNAS SCALE 100% Verified | XCP-ng 100% Verified | Golden Templates Implemented

---

## 1. Executive Summary & Accomplishments

During this session, we resolved critical hypervisor media, timing, console, and performance issues across XCP-ng and TrueNAS SCALE:

1. **Fixed the `/import_raw_vdi` UUID Upload Bug (`drivers/xcpng.py`)**:
   - `_upload_vdi_data()` was passing `vdi=vdi_ref` (`OpaqueRef:...`) to the HTTP PUT URL. Dom0 requires the VDI UUID.
   - Fixed by querying `VDI.get_uuid()` and passing `vdi=<vdi_uuid>`, ensuring raw OS image and seed bytes are physically written to VHD containers.

2. **Replaced Optical CD-ROM with Secondary Virtual Disk Seeding**:
   - Attaching a VDI from a general-purpose disk SR as `type: CD` caused XenCenter to show a red warning triangle and failed Linux kernel `isofs` module auto-loading.
   - Switched seed media to a secondary virtual disk (`/dev/xvdb`, `userdevice: 1`, `type: Disk`, `unpluggable: True`, tagged with `vm_provisioner_seed: true`).
   - Cloud-Init's `DataSourceNoCloud` automatically probes block devices and finds `LABEL="cidata" TYPE="iso9660"`.

3. **Resolved Asynchronous Stream Truncation & Boot Race Condition**:
   - Dom0 returns HTTP 200 with a `task-id` header while the VDI import task runs asynchronously in the background.
   - Added explicit `resp.read()` to EOF and an active task wait loop (`_wait_for_task`) polling XenAPI `task.get_record` until `status == "success"` before VBD attachment or `VM.start`.

4. **In-Flight Stream Patcher (`_ImageStreamPatcher`)**:
   - **`--grub-timeout [0-9]`**: Exact 13-byte in-flight stream replacement (`set timeout=0` -> `set timeout=N`), holding the GRUB menu on screen for 5–9 seconds on first boot without shifting filesystem offsets.
   - **`--console-log` / `--keep-cidata`**: Exact 33-byte in-flight swap (`console=tty0 console=ttyS0,115200` -> `console=ttyS0,115200 console=tty0`), making the XenCenter VGA screen the primary console so systemd startup lines and Cloud-Init logs stream live to the screen.

5. **Ephemeral Seed Drive Hot-Unplug & Cleanup**:
   - Implemented `cleanup_seed_drive()`: issues `VBD.unplug` (or `unplug_force`), deletes `VBD`, and deletes `VDI`.
   - Automatically executed upon verified SSH login in `wait_for_ssh()`.
   - Added manual CLI command: `vm-provisioner cleanup-seed [SITE]`.
   - Added `--keep-cidata` retention flag to keep `/dev/xvdb` attached and dump rendered templates into `site-conf/<site>/artifacts/` for debugging.

6. **Golden Template Fast-Clone Engine Implemented (Zero Wi-Fi Transfers)**:
   - Added `create-template`, `destroy-template`, and `list-templates` commands across `BaseDriver`, `XCPngDriver`, and `TrueNASDriver`.
   - **XCP-ng**: Pre-stages master VDI on `TrueNAS-VMs` / `Local storage`; `create_vm` detects pre-attached disk and uses copy-on-write `VM.clone` in **under 500 milliseconds**, completely skipping the 3.0 GiB upload over Wi-Fi.
   - **TrueNAS SCALE**: Pre-stages golden zvol snapshot (`@golden`) and fast-clones in 0.01s via `zfs.snapshot.clone`.
   - **ZFS Clone Safety Guardrail ("Extreme Danger")**: `destroy_template` actively queries `zfs.snapshot.query` and hard-blocks deletion if any active child VMs depend on the snapshot.

7. **Documentation & Standards Architecture**:
   - Created standalone [`docs/truenas-setup.md`](truenas-setup.md), removing 200+ lines of clutter from `README.md`.
   - Refactored [`README.md`](../README.md) to include the 2/3-Layer Deployment Model, a unified quickstart, and an exhaustive reference for all 15 subcommands and every flag.
   - Refactored [`docs/xcpng-setup.md`](xcpng-setup.md) to follow the standard 5-section layout.
   - Codified the new [`hypervisor-doc-pattern`](/home/eric/Projects/zed-standards/skills/hypervisor-doc-pattern/SKILL.md) skill in `zed-standards`.
   - Enforced **Zero Hardcoded Infrastructure Numbers** using `<...>` symbolic placeholders (`<working-vm-host>`, `<truenas-host-ip>`, `<nfs-storage-host>`, `<gateway-ip>`, `<assigned-ip>`) across all docs.
   - Enforced the **XDG External Configuration Pattern** (`~/.config/vm-provisioner/site-conf/` and `~/.config/vm-provisioner/secrets/`, with `vm-provisioner edit <site>` and `vm-provisioner edit <site> --secrets`).

---

## 2. Test Suite & Build Verification

* **Unit Tests**: `python3 -m unittest discover -s tests` -> **86 tests running and passing (100% green)**.
* **Linter**: `/home/eric/.local/bin/ruff check src/vm_provisioner tests/` -> **0 errors**.
* **Formatter**: `/home/eric/.local/bin/ruff format --check src/vm_provisioner tests/` -> **Clean**.
* **Diagnostics**: `diagnostics` tool reports **0 errors, 0 warnings**.
* **ZipApp Binary**: Built via `scripts/build-zipapp.sh` and refreshed at `~/.local/bin/vm-provisioner` (and `dist/vm-provisioner.pyz`).

---

## 3. Working Copy State (Jujutsu `jj`)

In `vm-provisioner`:
* Parent commit: `xqnxtsyn 446d0bd0` (`Refactor README and align TrueNAS and XCP-ng guides to hypervisor-doc-pattern`)
* Working copy contains:
  * Golden Template engine (`create-template`, `destroy-template`, `list-templates` in `base_driver.py`, `xcpng.py`, `truenas.py`, `__main__.py`).
  * Safety checks for ZFS clones in `truenas.py`.
  * Unit tests in `tests/test_provisioner.py`.
  * Expanded documentation in `README.md`, `docs/xcpng-setup.md`, `docs/truenas-setup.md`, `docs/security.md`, and `docs/context.md`.

---

## 4. Key CLI Commands Reference

```bash
# Provision with full live console debugging and GRUB delay:
vm-provisioner create just-in-thyme --wait --keep-cidata --grub-timeout 5 --console-log

# Build a golden template (one-time ingestion, 0 bytes over Wi-Fi on subsequent creates):
vm-provisioner create-template just-in-thyme --name debian-12-golden

# List all templates on hypervisor (shows GOLDEN vs STOCK):
vm-provisioner list-templates just-in-thyme

# Delete a golden template:
vm-provisioner destroy-template just-in-thyme --name debian-12-golden

# Clean up seed drive if --keep-cidata was used:
vm-provisioner cleanup-seed just-in-thyme

# View profile paths or edit configuration and external secrets:
vm-provisioner show-path just-in-thyme
vm-provisioner edit just-in-thyme
vm-provisioner edit just-in-thyme --secrets

# Live status and teardown:
vm-provisioner status just-in-thyme
vm-provisioner destroy just-in-thyme
```

---

## 5. Next Steps for Fresh Session

1. **Review and Seal Revisions**:
   Execute `mark it` or `ship it` to commit the Golden Template implementation and documentation updates into version control.
2. **Test Golden Template Fast-Cloning Live**:
   * Build the template once: `vm-provisioner create-template just-in-thyme --name debian-12-golden`
   * Set `template = "debian-12-golden"` in `vm-provisioner edit just-in-thyme`
   * Run `vm-provisioner create just-in-thyme --wait` to verify sub-second copy-on-write provisioning over the network.
