---
name: xdg-site-conf-pattern
description: Standards and techniques for managing external site configurations and secrets under ~/.config/<project>/, deprecating repo-local site-conf/ and enforcing the zero-secret repository standard.
---

# XDG Site-Conf Pattern Standard (External State & Secret Decoupling)

The `xdg-site-conf-pattern` supersedes legacy repo-local `site-conf/` architectures by permanently migrating concrete infrastructure profiles and credentials to the user's XDG configuration directory (`~/.config/<project>/`).

---

## 1. Why Repo-Local `site-conf/` is an Anti-Pattern

In the legacy model, concrete profiles lived inside the git repository worktree at `project-root/site-conf/<site>/` (with `.gitignore` masking them).

In production practice, this introduces critical operational vulnerabilities:
1. **Accidental VCS Ingestion**: A stray `git add -f .`, automated git rebase, or IDE staging operation can accidentally commit production IPs, MAC addresses, and tokens.
2. **Archive & Backup Leakage**: Standard commands (`tar -czf repo.tar.gz .`, `rsync`, or workspace zip transfers) routinely bundle ignored files unless explicitly instructed otherwise.
3. **Symlink Trap**: Attempting to solve this with a symlink inside the repository (`site-conf -> ~/.config/...`) fails because archiving tools (`tar -h`, `rsync -L`) dereference symlinks and package the secret contents anyway.
4. **Ephemeral Code Worktrees**: Developers and operators frequently blow away, branch, or re-clone repositories. Storing production instance data in the working tree couples code lifecycle to infrastructure state.

---

## 2. The Approved XDG Architecture

The repository becomes **100% stateless code and templates**:

```text
Repository (Git/JJ - 100% Stateless):
/home/user/Projects/vm-provisioner/
├── conf/
│   ├── vm-provisioner.conf       # Canonical non-secret upstream template
│   └── secrets.toml              # Upstream secret template with placeholders
├── admin/                        # Optional repo-specific administrative tools
└── src/                          # Pure engine code

User State (XDG Config - Outside Repository):
~/.config/vm-provisioner/
├── site-conf/                    # Concrete machine specs (permissions 0755 / 0644)
│   ├── in3x-xcp-backup/
│   │   └── vm-provisioner.conf   # Non-secret hardware specs (IP, MAC, disk, mounts)
│   └── just-in-thyme/
│       └── vm-provisioner.conf
└── secrets/                      # Real credentials (permissions strictly 0700 / 0600)
    ├── in3x-xcp-backup.toml      # Hypervisor token, console passwords, connect keys
    └── just-in-thyme.toml
```

### Core Invariants
1. **Zero Secrets in Repository**: No API keys, passwords, or tokens ever touch the repository directory.
2. **Zero Symlinks in Repository**: No symlinks pointing to external secrets or configs exist inside the git worktree.
3. **Deterministic Resolution**: The tool looks directly in `~/.config/<project>/` based on site name. No hostname guessing or environment variables.

---

## 3. Resolution & Precedence Hierarchy

The runtime engine resolves files in the following order:

```text
Site Profiles:
1. Explicit CLI argument (--site-conf-dir <path>)
2. Primary XDG location: ~/.config/<project>/site-conf/<site>/
3. Local test fallback: repo-root/site-conf/<site>/ (isolated unit tests only)

Secrets:
1. Explicit CLI argument (--secrets <path>)
2. Primary XDG location: ~/.config/<project>/secrets/<site>.toml (chmod 0600)
3. Local fallback: site-conf/<site>/secrets.toml or site-conf/<site>/api-token
```

---

## 4. Operational Lifecycle (`site-profile`)

The universal `site-profile` command (globally accessible via `~/.local/bin/site-profile`) manages the complete profile lifecycle across all projects:

| Command | Action |
| :--- | :--- |
| `site-profile <site>` | Initializes `~/.config/<project>/site-conf/<site>/` and `~/.config/<project>/secrets/<site>.toml` (chmod 0600) from upstream templates. |
| `site-profile --validate <site>` | Audits both profile and external secrets; strictly verifies `0600` permissions and asserts no Cloud-Init user is locked out. |
| `site-profile --secrets <site>` | Opens external secrets file in `$EDITOR` / `nano` and enforces `chmod 600` upon save. |
| `site-profile --migrate <site>` | Automatically migrates legacy in-repo `api-token` files and passwords to `~/.config/<project>/secrets/<site>.toml`. |
| `site-profile --backup [OUT_DIR]` | Packages `~/.config/<project>/` (`site-conf/` and `secrets/`) into a secure `chmod 0600` tarball. |
| `site-profile --restore <FILE>` | Restores site profiles and secrets on any workstation, strictly enforcing `0700` directory and `0600` file permissions. |

---

## 5. Disaster Recovery & Workstation Migration Protocol

With this pattern, moving to a new workstation or recovering from disaster is trivial:

```bash
# On old workstation:
site-profile --backup /safe/usb/backups/

# On new workstation:
git clone <repo> ~/Projects/vm-provisioner
site-profile --restore /safe/usb/backups/vm-provisioner-sites-YYYYMMDD.tar.gz

# Verify:
site-profile --validate <site>
vm-provisioner status <site>
```
All machine specifications, IP reservations, MAC addresses, and hypervisor tokens are restored instantly.
