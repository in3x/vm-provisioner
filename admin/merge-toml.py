#!/usr/bin/env python3
"""Template-driven TOML merge utility.

Preserves upstream canonical comments, section ordering, and new keys from conf/,
while preserving all concrete site values from site-conf/<site>/.
Works with Python stdlib (tomllib on 3.11+); uses tomlkit if available.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path
from typing import Any


def fmt_value(v: Any) -> str:
    """Format Python scalar/list/dict into valid TOML literal."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        cleaned = v.strip().replace("\\", "\\\\").replace('"', '\\"').replace("\n", "")
        return f'"{cleaned}"'
    if isinstance(v, list):
        if not v:
            return "[]"
        if all(isinstance(x, str) for x in v):
            escaped_items = [
                f'"{x.strip().replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34)).replace(chr(10), "")}"'
                for x in v
                if x.strip()
            ]
            return f"[{', '.join(escaped_items)}]"
        return "[" + ", ".join(fmt_value(x) for x in v) + "]"
    if isinstance(v, dict):
        pairs = ", ".join(f"{k} = {fmt_value(val)}" for k, val in v.items())
        return f"{{{pairs}}}"
    return str(v)


def merge_toml(template_path: Path, site_path: Path) -> tuple[str, list[str]]:
    """Merge template_path into site_path.

    Returns (merged_content, list_of_added_keys).
    """
    try:
        import tomlkit  # type: ignore[import-untyped]

        has_tomlkit = True
    except ImportError:
        has_tomlkit = False

    if has_tomlkit:
        doc_template = tomlkit.parse(template_path.read_text(encoding="utf-8"))
        doc_site = tomlkit.parse(site_path.read_text(encoding="utf-8"))
        added: list[str] = []

        def get_existing_keys(doc: Any) -> list[str]:
            keys: list[str] = []
            if "ssh" in doc and "authorized_keys" in doc["ssh"]:
                keys = [
                    str(k).strip()
                    for k in doc["ssh"]["authorized_keys"]
                    if str(k).strip()
                ]
            if (
                not keys
                and "identity" in doc
                and "breakglass_user" in doc["identity"]
                and "ssh_authorized_keys" in doc["identity"]["breakglass_user"]
            ):
                keys = [
                    str(k).strip()
                    for k in doc["identity"]["breakglass_user"]["ssh_authorized_keys"]
                    if str(k).strip()
                ]
            return keys

        existing_keys = get_existing_keys(doc_site)

        def merge_tables(t_tbl: Any, s_tbl: Any, prefix: str = "") -> None:
            for k, val in t_tbl.items():
                if k not in s_tbl:
                    # Never insert an empty authorized_keys if site already has keys configured
                    if (
                        k in ("ssh_authorized_keys", "authorized_keys")
                        and existing_keys
                    ):
                        s_tbl.append(k, existing_keys)
                        added.append(f"{prefix}{k}")
                        continue
                    s_tbl.append(k, val)
                    added.append(f"{prefix}{k}")
                elif hasattr(val, "items") and hasattr(s_tbl[k], "items"):
                    merge_tables(val, s_tbl[k], f"{prefix}{k}.")
                elif (
                    k in ("ssh_authorized_keys", "authorized_keys")
                    and existing_keys
                    and not s_tbl[k]
                ):
                    # Never overwrite non-empty user keys with empty template keys
                    s_tbl[k] = existing_keys

        merge_tables(doc_template, doc_site)
        return tomlkit.dumps(doc_site), added

    # Standard-library template-driven merge
    with open(site_path, "rb") as f:
        site_data = tomllib.load(f)

    with open(template_path, "rb") as f:
        tomllib.load(f)

    tpl_lines = template_path.read_text(encoding="utf-8").splitlines()
    out_lines: list[str] = []
    cur_section = ""
    emitted: set[tuple[str, str]] = set()
    added_keys: list[str] = []

    def get_site_val(sec: str, key: str) -> tuple[bool, Any]:
        if (sec == "identity.breakglass_user" and key == "ssh_authorized_keys") or (
            sec == "ssh" and key == "authorized_keys"
        ):
            existing = (
                site_data.get("identity", {})
                .get("breakglass_user", {})
                .get("ssh_authorized_keys")
                or site_data.get("ssh", {}).get("authorized_keys")
                or []
            )
            if existing:
                return True, existing

        if not sec:
            return (key in site_data), site_data.get(key)
        parts = sec.split(".")
        cur: Any = site_data
        for p in parts:
            if not isinstance(cur, dict) or p not in cur:
                return False, None
            cur = cur[p]
        if isinstance(cur, dict) and key in cur:
            return True, cur[key]
        return False, None

    def emit_leftover_keys(sec: str) -> None:
        parts = sec.split(".") if sec else []
        cur: Any = site_data
        for p in parts:
            if not isinstance(cur, dict) or p not in cur:
                return
            cur = cur[p]
        if isinstance(cur, dict):
            for k, v in cur.items():
                if not isinstance(v, dict) and (sec, k) not in emitted:
                    out_lines.append(f"{k} = {fmt_value(v)}")
                    emitted.add((sec, k))

    for line in tpl_lines:
        stripped = line.strip()

        # Section Header [section]
        if (
            stripped.startswith("[")
            and stripped.endswith("]")
            and not stripped.startswith("[[")
        ):
            emit_leftover_keys(cur_section)
            cur_section = stripped[1:-1].strip()
            out_lines.append(line)
            continue

        # Key = Value line
        m = re.match(r"^([a-zA-Z0-9_-]+)\s*=\s*(.*)$", line)
        if m and not stripped.startswith("#"):
            key = m.group(1)
            found, site_val = get_site_val(cur_section, key)
            if found:
                out_lines.append(f"{key} = {fmt_value(site_val)}")
            else:
                out_lines.append(line)
                added_keys.append(f"{cur_section}.{key}" if cur_section else key)
            emitted.add((cur_section, key))
            continue

        # Comments, blank lines, or multiline tokens pass through directly
        out_lines.append(line)

    emit_leftover_keys(cur_section)
    merged_text = "\n".join(out_lines).rstrip() + "\n"

    # Validate that the merged text is valid TOML
    tomllib.loads(merged_text)
    return merged_text, added_keys


def main() -> None:
    if len(sys.argv) < 3:
        print("Usage: merge_toml.py <template.toml> <site.toml>", file=sys.stderr)
        sys.exit(1)

    tpl_path = Path(sys.argv[1])
    site_path = Path(sys.argv[2])

    merged_text, added = merge_toml(tpl_path, site_path)
    site_path.write_text(merged_text, encoding="utf-8")

    if added:
        for k in added:
            print(f"[+] Added new upstream key: {k}")
        print(f"[+] Merged upstream defaults into {site_path} ({len(added)} new keys).")
    else:
        print(f"[+] Preserved site configuration and updated layout in {site_path}.")


if __name__ == "__main__":
    main()
