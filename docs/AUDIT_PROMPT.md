Audit this repository (<TARGET_REPO_NAME>) for defects, dead code, and contract mismatches.
Do NOT modify files in this pass; output findings, a patch plan, and exact tests only.
Assume Z-standards invariants are already checked—focus on repo-specific runtime, protocol, and config boundaries.

Check every file for:
1. Runtime & control flow: missing imports (e.g., urllib.error), unreachable returns/dead branches, broken version fallbacks, unguarded None/key lookups.
2. Subprocess & I/O durability: shell=True/quoting bugs, missing timeouts, non-atomic writes (missing temp+fsync+replace), permission drift, retry/idempotency gaps.
3. Protocols & TLS: non-default Host ports, continuation/fragmented frame handling, asymmetric SSL/verify_ssl toggles, partial reads/writes.
4. Config, templates & secrets: unescaped braces in format/template strings, duplicate YAML/TOML/JSON keys, secret/token leaks in logs or CLI status output, path/default drift.
5. Repo-specific contracts (for vm_provisioner): CLI DHCP/IP reporting, secret-source provenance, ZFS clone/snapshot safety, and cloud-init/NoCloud merge integrity.

Required output:
- Prioritized findings table (Severity, File:Line, Category, Root Cause, Concrete Fix).
- Safe jj change grouping (cli/imports, protocol/TLS, templates/merges, tests).
- Exact unit/integration tests and regression fixtures required before closing each item.