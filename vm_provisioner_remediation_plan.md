# Remediation Plan: `vm-provisioner`

This document consolidates every verified defect, ZFS clone-safety gap, and security hardening item identified during code and documentation review. Work through the sections in priority order and verify each item against the unit test suite (`python3 -m unittest discover -s tests -v`).

---

## P0 — Runtime Bugs & Dead Code

### 1. Remove Unreachable `return 0` in `src/vm_provisioner/__main__.py`
- **Location:** `cmd_validate_site()`
- **Issue:** The function returns `0` immediately after printing the Cloud-Init Users Access Audit, making the subsequent `check_mac_collisions(...)` block unreachable dead code.
- **Fix:**
  - Remove the premature `return 0` before `conflicts = check_mac_collisions(...)`.
  - Also clean up `sec_source` display so it does not falsely fall back to `"site-conf/<site>/api-token"` when external secrets are used or missing.
  - In `cmd_create()`, guard the post-wait message so it handles DHCP mode cleanly if `cfg.ip` is not populated (e.g., print the discovered IP or a clear message).

### 2. Import `urllib.error` in `src/vm_provisioner/image_cache.py`
- **Location:** `lookup_upstream_hash()`
- **Issue:** The `except` clause catches `urllib.error.URLError`, but only `urllib.request` is imported. Any failed checksum lookup raises `NameError`.
- **Fix:** Add `import urllib.error` at module top level.

### 3. Fix `tomllib` Fallback in `src/vm_provisioner/config.py`
- **Location:** Module imports and `load_toml()`
- **Issue:** `import tomllib` is unconditional, so `if tomllib is not None:` is redundant on Python 3.11+ and raises `ModuleNotFoundError` on Python 3.9/3.10 instead of falling back to `_parse_toml_subset`.
- **Fix:**
  ```python
  try:
      import tomllib  # Python 3.11+
  except ModuleNotFoundError:
      tomllib = None
  ```
  Apply the same safe import pattern in `src/vm_provisioner/secrets.py` if Python 3.9/3.10 compatibility is still required.

---

## P1 — TrueNAS ZFS Clone Safety & Fail-Closed Guardrails (`src/vm_provisioner/drivers/truenas.py`)

### 4. Make `destroy_template()` Fail-Closed
- **Location:** `TrueNASDriver.destroy_template()`
- **Issues:**
  - `except (ConnectionError, OSError)` only logs at `debug` and falls through into deletion. A transient RPC failure must **abort**, not proceed.
  - Only checks `snaps[0].get("clones")` on `<zvol>@golden`, ignoring sibling snapshots on `zvol` or `origin` pointers from promoted clones.
  - Returns `False` on deletion failure instead of raising `DriverError`, hiding partial teardown states.
- **Fix:**
  - Query `zfs.snapshot.query` for `snap_name` (and any snapshots matching `f"{zvol}@"`).
  - Treat `None`, malformed responses, or any `(DriverError, ConnectionError, OSError)` as **blocked** and raise `DriverError` immediately.
  - Check `pool.dataset.query` under `f"{cfg.pool}/{cfg.dataset}"` for any dataset whose `origin` references `snap_name` or `zvol`.
  - On any non-empty clone list, raise `DriverError` with the `EXTREME DANGER` message listing every blocking child path.

### 5. Centralize Non-Recursive Deletion
- **Location:** `src/vm_provisioner/drivers/truenas.py`
- **Fix:**
  - Route snapshot and zvol deletion in `destroy_template()` through a single internal helper (e.g., `_delete_zfs_object_non_recursive`).
  - Explicitly forbid `recursive=True` / `-R` semantics.
  - Guard against accidental deletion of the pool root (`cfg.pool`) or parent dataset (`f"{cfg.pool}/{cfg.dataset}"`).
  - Delete `snap_name` first, verify removal, then delete `zvol`. Raise `DriverError` on any mutation failure instead of silently returning `False`.

### 6. Enforce `create_template()` Post-Condition
- **Location:** `TrueNASDriver.create_template()`
- **Issue:** `zfs.snapshot.create` swallows `(DriverError, ConnectionError, OSError)` and logs at `debug`, allowing `create_template()` to return `{"state": "template", ...}` even when `@golden` was never created.
- **Fix:** Let snapshot creation errors raise `DriverError` (or explicitly verify `<zvol>@golden` exists before returning success).

### 7. Update `_call()` Mock Seam for Unit Tests
- **Location:** `TrueNASDriver._call()`
- **Fix:** Ensure tests can cleanly mock `zfs.snapshot.query`, `zfs.snapshot.clone`, `zfs.snapshot.delete`, and `pool.dataset.delete`, and add unit tests covering:
  1. `clones: ["tank/vms/app-01-disk"]` → raises `DriverError`, **zero** delete calls.
  2. Snapshot query timeout / `ConnectionError` / `DriverError` → raises `DriverError`, **zero** delete calls.
  3. `clones: []` → calls non-recursive snapshot delete then zvol delete, returns `True`.

---

## P2 — Protocol, Rendering & Security Hardening

### 8. WebSocket Framing & Handshake (`src/vm_provisioner/drivers/truenas_ws.py`)
- **Host Header:** Include `:{port}` when connecting to a non-default port.
- **Continuation Frames:** Handle multi-frame messages (`opcode == 0x00`) in `_recv_msg()` so large RPC payloads (e.g., `zfs.snapshot.query` or `pool.dataset.query` on busy pools) cannot desynchronize or drop.

### 9. Template Rendering & YAML Safety (`src/vm_provisioner/cloud_init.py`, `diceware_payload.py`)
- **Brace Escaping:** Replace raw `str.format()` calls with a safer substitution approach (e.g., `string.Template` or explicit placeholder replacement) or document/escape literal `{` and `}` in site-override `.tpl` files so JSON/YAML/shell blocks do not trigger `KeyError` or `ValueError`.
- **Duplicate `write_files:` Key:** Verify that `get_diceware_write_files()` does not collide with an existing `write_files:` top-level key in `user-data.tpl`.

### 10. Secrets & Audit Consistency (`src/vm_provisioner/secrets.py`)
- **Homedir Path:** `audit_user_access()` currently reports `homedir: f"/home/{u.username}"` for `local_users`. Align this with the documented `/usr/local/home/` rule (or clearly distinguish break-glass vs. local user homedir rules in both `config.py` and `docs/security.md`).

### 11. Staging & Transport Integrity (WSL → Wi-Fi → TrueNAS)
- Keep `verify_ssl = true` in production profiles and avoid disabling SSL verification unless explicitly opted into for isolated lab hosts.
- When staging `cidata.iso` and OS images locally, ensure artifact directories remain restricted (`0700` / `0600`) and tear down temporary/ephemeral seed artifacts once `wait_for_ssh()` succeeds (unless `--keep-cidata` is explicitly requested).

---

## P3 — Documentation Alignment
- Align `README.md`, `docs/architecture.md`, `docs/truenas-setup.md`, and `docs/security.md` so the distinction between **XCP-ng (`VM.clone` + `cidata` secondary disk)** and **TrueNAS SCALE (`zfs.snapshot.clone` + SATA CD-ROM)** is unambiguous.
- Document the `zfs send` / `zfs receive` detachment workflow for operators who need to sever a long-lived VM zvol from its `@golden` origin snapshot.