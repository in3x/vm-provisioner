# Complete Agent Specification: Modular VM Provisioning & Identity Architecture

## Role & Strict Constraints
You are refactoring and implementing our automated VM provisioning utility. **Follow this specification strictly.** Do not invent alternative UID ranges, do not couple JumpCloud into core VM creation, and do not copy `/etc/skel` files onto shared NFS home directories.

---

## 1. Canonical UID / GID Model (Immutable Across All Stages)
Every Linux VM provisioned by this tool must enforce the following exact numeric boundaries:
- **`1 – 999`**: Standard OS and package system daemons (leave distro `SYS_UID_MIN` / `SYS_UID_MAX` untouched).
- **`1000`**: Cloud-Init break-glass administrative account. **CRITICAL:** Its home directory MUST be `/usr/local/home/<breakglass_user>` (never `/home/<breakglass_user>`) so mounting `/home` via `autofs` never hides or shadows the break-glass account. Ensure `/usr/local/home` is created via `bootcmd` before user creation runs.
- **`1001 – 1999`**: Non-system package and local utility accounts. Enforced via `/etc/login.defs` (`UID_MIN 1001`, `UID_MAX 1999`, `GID_MIN 1001`, `GID_MAX 1999`) and `/etc/adduser.conf` (`FIRST_UID=1001`, `LAST_UID=1999`, `FIRST_GID=1001`, `LAST_GID=1999`).
- **`2000+`**: All human/directory user accounts (whether created locally in `none` mode, enforced via JumpCloud in `jumpcloud` mode, or mapped via future `sssd` mode).

---

## 2. Standardized Configuration Schema (`vm-spec.yaml`)
All VM definitions and test fixtures must conform to this structure so feature flags remain independent and predictable:

```yaml
vm:
  name: "app-node-01"
  template: "ubuntu-24.04-cloudinit"
  vcpus: 2
  memory_mb: 4096
  disk_gb: 40

storage:
  truenas_host: "truenas.internal.lan"
  parent_dataset: "tank/vms"
  nfs_version: "4"
  nfs_sec: "sys"
  encrypt: false # Stage 1: always false (plaintext). Future: true -> AES-256-GCM + KMIP.

identity:
  provider: "none" # Allowed values: "none" | "jumpcloud" | "sssd" (stub)
  breakglass_user:
    username: "sysbreak"
    uid: 1000
    gid: 1000
    homedir: "/usr/local/home/sysbreak"
    ssh_authorized_keys:
      - "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI... admin@ops"

  # Used ONLY when identity.provider == "none"
  local_users:
    - username: "eric"
      uid: 2000
      gid: 2000
      sudo: true
      ssh_authorized_keys:
        - "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI... eric@workstation"

  # Used ONLY when identity.provider == "jumpcloud"
  jumpcloud:
    connect_key: "${JC_CONNECT_KEY}"

home_storage:
  use_autofs: false # Independent boolean toggle (true = NFSv4 /home, false = local /home)
  nfs_home_export: "truenas.internal.lan:/mnt/tank/home"
  autofs_timeout: 300
```

---

## 3. Execution Stages & Acceptance Criteria

### STAGE 1: Core XCP-ng + TrueNAS Provisioning & Standalone (`provider: "none"`)
Implement and verify Stage 1 completely before touching Stage 2:
1. **TrueNAS SCALE Storage Module (`storage/truenas.py`):**
   - Create a dedicated ZFS dataset (`<parent_dataset>/<vm.name>`) via `POST /api/v2.0/pool/dataset`.
   - Pass `"inherit_encryption": false` and `"encryption": config.storage.encrypt` (default `False` for plaintext). Keep encryption options encapsulated in this module so KMIP (`AES-256-GCM`) can be added later without modifying XCP-ng or Cloud-Init modules.
   - Create/ensure the NFSv4 (`sec=sys`) export (`POST /api/v2.0/sharing/nfs`) for the VM dataset.
2. **XCP-ng / Xen Orchestra Compute Module (`compute/xcpng.py`):**
   - Attach the TrueNAS NFSv4 Storage Repository (SR), clone/instantiate the VM from `vm.template`, attach the generated `NoCloud` (`cidata`) Cloud-Init ISO, and boot the VM.
3. **Base Cloud-Init Generator (`cloudinit/base.py`):**
   - Inject `bootcmd: ["mkdir -p /usr/local/home"]` so the parent directory exists prior to user provisioning.
   - Always configure the UID `1000` break-glass user with `homedir: /usr/local/home/<username>` and `no_create_home: false`.
   - Always inject `runcmd` steps to set `1001–1999` bounds in `/etc/login.defs` and `/etc/adduser.conf` (if present).
   - When `identity.provider == "none"`, render `identity.local_users` into the Cloud-Init `users:` list with explicit `uid` and `gid` values (`>= 2000`). Validate that no local user has a UID `< 2000` (except break-glass `1000`).

### STAGE 2: Pluggable Identity Providers & Conditional Autofs
Implement as clean plugin modules dispatched by `identity.provider` and `home_storage.use_autofs`:
1. **JumpCloud Provider (`cloudinit/providers/jumpcloud.py`):**
   - Triggered when `identity.provider == "jumpcloud"`.
   - Injects Cloud-Init commands to install and register the JumpCloud Linux agent using `jumpcloud.connect_key`.
   - **Constraint:** Do NOT write any UID-assignment or UID-rewriting scripts into the VM provisioning tool. JumpCloud Workflows + our external onboarding webhook handle `enable_managed_uid: true` (`2000+`) and `tank/home/<username>` ZFS dataset creation centrally.
2. **SSSD Provider Stub (`cloudinit/providers/sssd.py`):**
   - Triggered when `identity.provider == "sssd"`.
   - Raise `NotImplementedError("SSSD provider is planned for a future milestone")` while maintaining the exact same provider interface (`render_cloudinit_fragment(config) -> dict`).
3. **Conditional Autofs Module (`cloudinit/autofs.py`):**
   - Triggered **only** when `home_storage.use_autofs == True` (works across `"jumpcloud"`, `"none"`, or future `"sssd"`).
   - Install `autofs` and NFS client package (`nfs-common` on Debian/Ubuntu, `nfs-utils` on RHEL-family).
   - Write `/etc/auto.master.d/home.autofs` (`/home /etc/auto.home --timeout=<autofs_timeout>`) and `/etc/auto.home` (`* -fstype=nfs4,rw,sec=sys <nfs_home_export>/&`).
   - Enable and start `autofs.service`.
   - When `home_storage.use_autofs == False`, emit zero `autofs` packages or config files so standard local `/home/<username>` directories are used.

---

## 4. Immediate Next Steps for the Agent
1. **Refactor & Clean:** Remove any legacy code that mixes JumpCloud logic into core VM creation, modifies `1–999` system UIDs, or places the `1000` user's home directory inside `/home`.
2. **Implement Stage 1:** Build the config validator (`pydantic` or `dataclasses`), TrueNAS dataset client, XCP-ng provisioner, and Stage 1 Cloud-Init generator (`provider: "none"`, `use_autofs: false`).
3. **Add Unit Tests:** Verify generated Cloud-Init YAML output across three test matrix cases:
   - Case A: `provider="none"`, `use_autofs=False` (standalone non-JumpCloud VM)
   - Case B: `provider="jumpcloud"`, `use_autofs=False` (JumpCloud VM with local `/home`)
   - Case C: `provider="jumpcloud"`, `use_autofs=True` (JumpCloud VM with NFSv4 `autofs` `/home`)
