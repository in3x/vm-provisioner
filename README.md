# vm-provisioner

Hypervisor-modular VM provisioning and Cloud-Init bootstrapper. It turns a
declarative **site profile** (`site-conf/<site>/`) into a running, SSH-accessible
Linux VM ready to host services such as an `xcp-ng-borg-backup` orchestrator.

Runs from the operator's local **WSL** workstation and provisions remote VMs
over the network. Core engine is **Python 3.9+ standard library only**, packaged
as a zipapp (`dist/vm-provisioner.pyz`); thin hardened Bash wrappers handle
lifecycle and profile management.

## Architecture

```text
site-conf/<site>/vm-provisioner.conf ──► config.py (validate) ──► cloud_init.py ──► cidata.iso (NoCloud)
                                          │                                    │
                                          │                            drivers/<hypervisor>.py
                                          ▼                                    ▼
                                   CLI (__main__.py): create / destroy / status / render-iso / validate-site
```

- **90% guest-portable layer — `cloud-init/` templates.** OS packages
  (`borgbackup`, `python3`, `openssh-server`, `nfs-common`), users, SSH
  authorized keys, mounts (e.g. `/var/backups/borg-repo`), and firewall/sysctl
  hardening live in `user-data.tpl`, `meta-data.tpl`, `network-config.tpl`.
  They are identical for every hypervisor.
- **10% pluggable driver layer — `src/vm_provisioner/drivers/`.**
  `base_driver.py` defines the lifecycle contract (`create_vm`, `destroy_vm`,
  `status`, `wait_for_ssh`). `truenas.py` implements TrueNAS SCALE via the
  REST API v2.0 (zvol + VM + ISO + NIC/MAC + boot). `xcpng.py` is a clean
  stub showing how an XCP-ng `xe`-based driver plugs in later without touching
  templates or CLI flags.

### Cross-hypervisor networking rule

`cloud-init/network-config.tpl` matches NICs by **MAC address**
(`match: { macaddress: "..." }`) in Netplan v2 — never by kernel interface name
(`enp0s3` vs `eth0`), which differs across TrueNAS SCALE, XCP-ng, and
libvirt/KVM. The MAC comes from `vm.mac_address` in the site profile and is
also set on the hypervisor NIC, so guest and host agree.

## Repository layout

```text
vm-provisioner/
├── conf/vm-provisioner.conf        # canonical upstream TOML template
├── site-conf/<site>/               # concrete profiles (jj-ignored; may hold api-token, 0600)
├── admin/site-profile.sh           # two-stage profile creator & upstream merge
├── cloud-init/*.tpl                # NoCloud user-data / meta-data / network-config
├── src/vm_provisioner/             # stdlib-only engine + drivers/
├── scripts/                        # build-zipapp.sh, install.sh, uninstall.sh, self-backup.sh
└── tests/test_provisioner.py       # stdlib unittest suite
```

## WSL setup

```bash
# 1. ISO builder for NoCloud cidata.iso (one of the two is required)
sudo apt-get install -y xorriso        # or: genisoimage

# 2. Build the zipapp and run the tests
./scripts/build-zipapp.sh
python3 -m unittest discover -s tests -v

# 3. (Optional) install into ~/.local/bin
./scripts/install.sh
```

`cloud_init.py` fails with the `sudo apt-get install -y xorriso` hint if no ISO
tool is present.

## Site-profile lifecycle (`admin/site-profile.sh`)

Follows the `site-conf-pattern` standard: `conf/` owns upstream templates,
`site-conf/<site>/` holds concrete per-site configs (jj-ignored).

```bash
admin/site-profile.sh my-vm        # Run 1: copy conf/ templates into site-conf/my-vm/
admin/site-profile.sh my-vm        # Run N: merge new upstream keys, keep site values
admin/site-profile.sh --list       # list profiles
admin/site-profile.sh --diff my-vm # show template vs site diff
admin/site-profile.sh              # interactive numbered menu (no arg)
```

Site resolution is **deterministic**: pass `<site>` on the CLI, or pick from the
interactive menu. There is no hostname guessing, no environment-variable
fallback, no hidden state file. The same rule is implemented in Python as
`site_resolver.resolve_site()` for the CLI commands.

Then edit `site-conf/<site>/vm-provisioner.conf` (endpoint, image URL+SHA256,
MAC, network, sizing) and put the TrueNAS API token in
`site-conf/<site>/api-token` (`chmod 600`, created as a placeholder on run 1).

## TrueNAS SCALE API token setup

1. On TrueNAS SCALE: **System Settings → API Keys → Add**.
2. Give it a role permitted to manage `pool/dataset` and `vm` (e.g. **Full Admin**
   or a custom role with `VM` + `DATASET` write).
3. Copy the token into `site-conf/<site>/api-token`:
   ```bash
   printf '%s\n' 'truenas-api-key-...' > site-conf/<site>/api-token
   chmod 600 site-conf/<site>/api-token
   ```
4. Point `hypervisor.endpoint` at your NAS, e.g. `https://truenas.lan`.
   Set `verify_ssl = false` only for self-signed certs during testing.

The driver uses REST v2.0 (`/api/v2.0/pool/dataset`, `/api/v2.0/vm`) with
`Authorization: Bearer <token>` via stdlib `urllib`. It creates the dataset and
a zvol (`disk_gb` GiB), records the SHA256-verified base image to stream into
the zvol, uploads the NoCloud ISO, creates the VM (disk + CD-ROM + virtio NIC
with the profile MAC), and starts it.

## Command / CLI reference

All commands take `[SITE]` as a positional argument (menu if omitted in a TTY):

```text
vm-provisioner create SITE [--output-dir DIR] [--wait] [--ssh-timeout N]
    Build cidata.iso, download+SHA256-verify the base image, create & boot the VM.
vm-provisioner destroy SITE
    Stop and delete the VM (idempotent).
vm-provisioner status SITE
    Print VM state; exit 0 if running, 2 otherwise.
vm-provisioner render-iso SITE [-o OUT.iso] [--render-only]
    Render cloud-init templates; --render-only prints them without building the ISO.
vm-provisioner validate-site SITE
    Load and validate the profile (endpoint, sha256, MAC, static network, token).
```

Scripts:

| Script | Purpose | Privileges |
| :--- | :--- | :--- |
| [`scripts/build-zipapp.sh`](#scriptsbuild-zipappsh) | Build `dist/vm-provisioner.pyz` (stdlib-only check included) | user |
| [`scripts/install.sh`](#scriptsinstallsh) | Install zipapp to `~/.local/bin`, offer `~/.bashrc.d` drop-in | user |
| [`scripts/uninstall.sh`](#scriptsuninstallsh) | Remove installed artifacts (`--purge-data` also drops the image cache) | user |
| [`scripts/self-backup.sh`](#scriptsself-backupsh) | Timestamped tarball incl. `site-conf/` secrets (output chmod 600) | user |
| [`admin/site-profile.sh`](#adminsite-profilesh) | Two-stage site profile lifecycle | user |

Examples:

```bash
admin/site-profile.sh truenas-backup-vm
$EDITOR site-conf/truenas-backup-vm/vm-provisioner.conf
vm-provisioner validate-site truenas-backup-vm
vm-provisioner render-iso truenas-backup-vm --render-only   # inspect before boot
vm-provisioner create truenas-backup-vm --wait               # boot + wait for SSH
vm-provisioner status truenas-backup-vm
vm-provisioner destroy truenas-backup-vm
```

## Security notes

- **Never commit secrets.** `site-conf/*/` is in `.gitignore`; `api-token` is
  created `chmod 600`. `scripts/self-backup.sh` output is `chmod 600` because it
  intentionally includes `site-conf/`.
- The API token is read only from `site-conf/<site>/api-token` — never from the
  TOML config, environment, or CLI.
- Base images are **SHA256-verified** (`image_cache.fetch_image`) before use;
  a mismatch aborts provisioning.
- Guest hardening defaults: `PasswordAuthentication no`, SSH keys only, `ufw`
  enabled allowing OpenSSH.

## Anti-patterns (do not do these)

- **No hardcoded secrets** in code, templates, or committed configs.
- **No interface-name matching** in Netplan (`enp0s3`/`eth0`) — always match on
  `macaddress`.
- **No hostname/env-var guessing** for site resolution — CLI arg or menu only.
- **No third-party Python dependencies** in the engine — stdlib only; the build
  script fails if a non-stdlib import appears.
- **No intermediate `.env` files** — concrete TOML config files directly.

## Version control

Jujutsu (`jj`) only — never raw `git`:

```bash
jj --no-pager status
jj --no-pager diff
jj --no-pager describe -m "<imperative message>"
jj --no-pager new
```
