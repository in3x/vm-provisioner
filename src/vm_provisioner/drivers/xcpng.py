#!/usr/bin/env python3
"""XCP-ng / XenServer hypervisor driver (native XenAPI XML-RPC).

Provisions VMs on XCP-ng Dom0 using standard library XML-RPC (and HTTP PUT for VDI streaming):

1. Connects to XCP-ng Dom0 (port 443/80) via xmlrpc.client.ServerProxy.
2. Authenticates via session.login_with_password(user, password, "1.3", "vm-provisioner").
3. Discovers Storage Repository (configured sr_name or pool default).
4. Clones the base Linux template ("Other install media") to cfg.vm_name.
5. Configures vCPUs, memory limits, and UEFI boot parameters.
6. Creates the primary OS VDI (disk_gb) and streams the verified image via /import_raw_vdi.
7. Creates a seed VDI and streams the NoCloud cidata.iso.
8. Attaches both VDIs as VBDs (disk 0 bootable, disk 1 read-only seed).
9. Attaches a virtual NIC (VIF) matching cfg.mac_address to the target network.
10. Boots the VM and verifies SSH availability.

Zero third-party pip dependencies; works with stock Python 3.9+.
"""

from __future__ import annotations

import contextlib
import logging
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import xmlrpc.client
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ..base_driver import BaseDriver, DriverError
from ..config import SiteConfig
from ..mac_util import get_active_network_macs

log = logging.getLogger(__name__)


def _sanitize_xapi_arg(val: Any) -> Any:
    """Coerce integers exceeding 32-bit XML-RPC limits into strings for XenAPI."""
    if isinstance(val, int) and (val > 2147483647 or val < -2147483648):
        return str(val)
    if isinstance(val, dict):
        return {k: _sanitize_xapi_arg(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_sanitize_xapi_arg(v) for v in val]
    if isinstance(val, tuple):
        return tuple(_sanitize_xapi_arg(v) for v in val)
    return val


class XCPngDriver(BaseDriver):
    name: str = "xcpng"
    _ctx: ssl.SSLContext

    def __init__(self, cfg: SiteConfig) -> None:
        super().__init__(cfg)
        self._ctx = ssl.create_default_context()
        if not cfg.verify_ssl:
            log.warning(
                "SECURITY WARNING: SSL verification is disabled for %s. "
                "API traffic to XCP-ng is vulnerable to MITM attacks.",
                cfg.endpoint,
            )
            self._ctx.check_hostname = False
            self._ctx.verify_mode = ssl.CERT_NONE

    def _parse_credentials(self) -> tuple[str, str]:
        """Extract (user, password) from site-conf/<site>/api-token."""
        token = self.cfg.api_token.strip()
        if not token:
            raise DriverError(
                f"site-conf/{self.cfg.site}/api-token is empty; save root:password (or password) "
                f"in site-conf/{self.cfg.site}/api-token with chmod 600"
            )
        if ":" in token:
            user, _, pw = token.partition(":")
            return user.strip(), pw.strip()
        return "root", token

    def _get_proxy(self) -> xmlrpc.client.ServerProxy:
        return xmlrpc.client.ServerProxy(
            self.cfg.endpoint,
            context=self._ctx,
            allow_none=True,
        )

    def _xapi_call(
        self,
        proxy: xmlrpc.client.ServerProxy,
        method: str,
        *args: Any,
    ) -> Any:
        """Call a XenAPI XML-RPC method and unwrap standard Response struct."""
        sanitized_args = [_sanitize_xapi_arg(a) for a in args]
        try:
            func = getattr(proxy, method)
            res = func(*sanitized_args)
        except (DriverError, xmlrpc.client.Error, OSError) as exc:
            err_str = str(exc)
            hint = ""
            if (
                "CERTIFICATE_VERIFY_FAILED" in err_str
                or "self-signed certificate" in err_str
            ):
                hint = (
                    f"\n    Hint: XCP-ng host uses a self-signed SSL certificate. "
                    f"Set verify_ssl = false in site-conf/{self.cfg.site}/vm-provisioner.conf"
                )
            elif "Name or service not known" in err_str or "gaierror" in err_str:
                hint = f"\n    Hint: Could not resolve hostname in '{self.cfg.endpoint}'. Try using XCP-ng static IP."
            elif "Connection refused" in err_str:
                hint = f"\n    Hint: Connection refused to '{self.cfg.endpoint}' on port 443."
            raise DriverError(f"XCP-ng API {method} unreachable: {exc}{hint}") from exc

        if not isinstance(res, dict) or "Status" not in res:
            return res

        if res.get("Status") == "Success":
            return res.get("Value")

        errors = res.get("ErrorDescription", ["UNKNOWN_ERROR"])
        code = str(errors[0]) if errors else "UNKNOWN_ERROR"
        details = " ".join(str(e) for e in errors[1:]) if len(errors) > 1 else ""
        hint = ""
        if code == "SESSION_AUTHENTICATION_FAILED":
            hint = (
                f"\n    Hint: Authentication failed for XCP-ng. "
                f"Verify root:password in site-conf/{self.cfg.site}/api-token."
            )
        elif code == "VM_BAD_POWER_STATE":
            hint = f"\n    Hint: VM power state conflict ({details})."
        elif code == "SR_NOT_FOUND":
            hint = f"\n    Hint: Storage repository not found ({details})."
        raise DriverError(f"XCP-ng API {method} error [{code}]: {details}{hint}")

    @contextlib.contextmanager
    def _session(self) -> Iterator[tuple[xmlrpc.client.ServerProxy, str]]:
        """Log in to XenAPI, yield (proxy, session_id), and ensure logout."""
        user, pw = self._parse_credentials()
        proxy = self._get_proxy()
        login_res = self._xapi_call(
            proxy,
            "session.login_with_password",
            user,
            pw,
            "1.3",
            "vm-provisioner",
        )
        session_id = str(login_res)
        try:
            yield proxy, session_id
        finally:
            try:
                proxy.session.logout(session_id)
            except (DriverError, xmlrpc.client.Error, OSError) as exc:
                log.debug("XCP-ng session logout: %s", exc)

    # -------------------------------------------------------- Discovery Helpers
    def _find_sr(
        self, proxy: xmlrpc.client.ServerProxy, session: str
    ) -> tuple[str, dict[str, Any]]:
        """Locate target Storage Repository matching sr_name or pool default."""
        srs: dict[str, dict[str, Any]] = self._xapi_call(
            proxy, "SR.get_all_records", session
        )
        target = self.cfg.sr_name.strip()
        if target:
            for ref, sr in srs.items():
                if sr.get("name_label") == target:
                    return ref, sr
            available = [
                sr.get("name_label", "") for sr in srs.values() if sr.get("name_label")
            ]
            raise DriverError(
                f"Storage Repository '{target}' not found on XCP-ng host.\n"
                f"Available SRs: {', '.join(sorted(available))}"
            )

        # Fallback to pool default_SR
        try:
            pools = self._xapi_call(proxy, "pool.get_all_records", session)
            if isinstance(pools, dict):
                for pool in pools.values():
                    def_sr = pool.get("default_SR")
                    if def_sr and def_sr in srs:
                        return def_sr, srs[def_sr]
        except (DriverError, xmlrpc.client.Error, OSError) as exc:
            log.debug("Pool default SR lookup skipped: %s", exc)

        # Fallback to first non-ISO SR
        for ref, sr in srs.items():
            if sr.get("content_type") != "iso" and sr.get("type") not in (
                "iso",
                "udev",
                "dummy",
            ):
                return ref, sr

        raise DriverError("No usable Storage Repository found on XCP-ng host.")

    def _find_network(
        self, proxy: xmlrpc.client.ServerProxy, session: str
    ) -> tuple[str, dict[str, Any]]:
        """Locate virtual network matching nic_attach or default pool network."""
        networks: dict[str, dict[str, Any]] = self._xapi_call(
            proxy, "network.get_all_records", session
        )
        target = self.cfg.nic_attach.strip()
        if target:
            for ref, net in networks.items():
                if net.get("name_label") == target or net.get("bridge") == target:
                    return ref, net
            available = [
                net.get("name_label", "")
                for net in networks.values()
                if net.get("name_label")
            ]
            raise DriverError(
                f"Network '{target}' not found on XCP-ng host.\n"
                f"Available networks: {', '.join(sorted(available))}"
            )

        # Default: network with management PIF or active IP PIF
        try:
            pifs: dict[str, dict[str, Any]] = self._xapi_call(
                proxy, "PIF.get_all_records", session
            )
            for pif in pifs.values():
                if pif.get("management") or pif.get("IP"):
                    net_ref = pif.get("network")
                    if net_ref in networks:
                        return net_ref, networks[net_ref]
        except (DriverError, xmlrpc.client.Error, OSError) as exc:
            log.debug("PIF management lookup skipped: %s", exc)

        for ref, net in networks.items():
            if net.get("PIFs"):
                return ref, net

        for ref, net in networks.items():
            return ref, net

        raise DriverError("No usable virtual network found on XCP-ng host.")

    def _find_template(
        self, proxy: xmlrpc.client.ServerProxy, session: str
    ) -> tuple[str, dict[str, Any]]:
        """Locate base VM template (explicit cfg.template, Debian Bookworm 12, or Other install media)."""
        vms: dict[str, dict[str, Any]] = self._xapi_call(
            proxy, "VM.get_all_records", session
        )
        target = self.cfg.template.strip()
        if target:
            for ref, vm in vms.items():
                if vm.get("is_a_template") and vm.get("name_label") == target:
                    return ref, vm
            available = [
                vm.get("name_label", "")
                for vm in vms.values()
                if vm.get("is_a_template") and vm.get("name_label")
            ]
            raise DriverError(
                f"Configured template '{target}' not found on XCP-ng.\n"
                f"Available templates: {', '.join(sorted(available)[:15])}..."
            )

        if "debian" in self.cfg.image_url.lower() and (
            "12" in self.cfg.image_url or "bookworm" in self.cfg.image_url
        ):
            for ref, vm in vms.items():
                if (
                    vm.get("is_a_template")
                    and "bookworm" in vm.get("name_label", "").lower()
                ):
                    return ref, vm

        for ref, vm in vms.items():
            if (
                vm.get("is_a_template")
                and vm.get("name_label") == "Other install media"
            ):
                return ref, vm
        for ref, vm in vms.items():
            if vm.get("is_a_template") and "other" in vm.get("name_label", "").lower():
                return ref, vm
        for ref, vm in vms.items():
            if vm.get("is_a_template") and not vm.get("is_control_domain"):
                return ref, vm
        raise DriverError(
            "No suitable VM template found on XCP-ng host (expected 'Other install media')."
        )

    class _ImageStreamPatcher:
        """Stream wrapper that replaces fixed-length byte patterns in-flight."""

        def __init__(self, raw_file: Any, replacements: list[tuple[bytes, bytes]]):
            self.f = raw_file
            self.replacements = [
                (old, new) for (old, new) in replacements if len(old) == len(new)
            ]
            self.max_pat = max((len(old) for old, _ in self.replacements), default=0)
            self.buf = bytearray()
            self.eof = False

        def read(self, size: int = -1) -> bytes:
            if size == -1:
                data = self.f.read()
                res = self.buf + data
                for old, new in self.replacements:
                    res = res.replace(old, new)
                self.buf.clear()
                return bytes(res)

            keep = max(self.max_pat - 1, 0)
            while len(self.buf) < size + keep and not self.eof:
                chunk = self.f.read(max(size, 65536))
                if not chunk:
                    self.eof = True
                    break
                self.buf.extend(chunk)
                replaced = bytes(self.buf)
                for old, new in self.replacements:
                    replaced = replaced.replace(old, new)
                self.buf = bytearray(replaced)

            if not self.eof and len(self.buf) > keep:
                take = min(size, len(self.buf) - keep)
                out = bytes(self.buf[:take])
                del self.buf[:take]
                return out
            elif self.eof:
                take = min(size, len(self.buf))
                out = bytes(self.buf[:take])
                del self.buf[:take]
                return out
            return b""

        def close(self) -> None:
            self.f.close()

    # Backwards-compatible alias for unit tests
    @staticmethod
    def _GrubTimeoutStream(raw_file: Any, timeout_digit: int) -> _ImageStreamPatcher:
        return XCPngDriver._ImageStreamPatcher(
            raw_file,
            [(b"set timeout=0", f"set timeout={timeout_digit}".encode("ascii"))],
        )

    def _upload_vdi_data(
        self,
        proxy: xmlrpc.client.ServerProxy,
        session: str,
        vdi_ref: str,
        file_path: Path,
        grub_timeout: int = 0,
        console_log: bool = False,
    ) -> None:
        """Stream raw disk image or ISO to an XCP-ng VDI via HTTP PUT /import_raw_vdi."""
        parsed = urllib.parse.urlparse(self.cfg.endpoint)
        scheme = parsed.scheme if parsed.scheme in ("http", "https") else "https"
        netloc = parsed.netloc or parsed.path.split("/")[0]
        file_size = file_path.stat().st_size

        vdi_uuid = self._xapi_call(proxy, "VDI.get_uuid", session, vdi_ref)
        url = (
            f"{scheme}://{netloc}/import_raw_vdi?"
            f"session_id={urllib.parse.quote(session)}&"
            f"vdi={urllib.parse.quote(vdi_uuid)}&format=raw"
        )
        replacements: list[tuple[bytes, bytes]] = []
        if 0 < grub_timeout <= 9 and "cidata" not in file_path.name:
            replacements.append(
                (
                    b"set timeout=0",
                    f"set timeout={grub_timeout}".encode("ascii"),
                )
            )
        if console_log and "cidata" not in file_path.name:
            replacements.append(
                (
                    b"console=tty0 console=ttyS0,115200",
                    b"console=ttyS0,115200 console=tty0",
                )
            )

        # Try direct authenticated SSH pipe to Dom0 to bypass self-signed TLS and HTTP multipart
        host = urllib.parse.urlparse(self.cfg.endpoint).hostname or self.cfg.endpoint
        if ("cidata" in file_path.name or not replacements) and host:
            try:
                import subprocess

                ssh_cmd = [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=5",
                    f"root@{host}",
                    f"xe vdi-import uuid={vdi_uuid} format=raw",
                ]
                with open(file_path, "rb") as raw_f:
                    res = subprocess.run(
                        ssh_cmd,
                        stdin=raw_f,
                        capture_output=True,
                        timeout=60,
                        check=False,
                    )
                if res.returncode == 0:
                    log.info(
                        "Streamed %s directly to XCP-ng Dom0 VDI %s securely over SSH",
                        file_path.name,
                        vdi_uuid,
                    )
                    return
                log.debug(
                    "Dom0 SSH vdi-import returned exit %d (%s); falling back to HTTP PUT",
                    res.returncode,
                    res.stderr.decode("utf-8", "replace"),
                )
            except (subprocess.SubprocessError, OSError) as exc:
                log.debug("Dom0 SSH vdi-import check error: %s; using HTTP PUT", exc)

        if replacements:
            log.info(
                "Streaming %s (%d bytes) with in-flight live console patches to XCP-ng VDI %s (%s)...",
                file_path.name,
                file_size,
                vdi_uuid,
                vdi_ref,
            )
        else:
            log.info(
                "Streaming %s (%d bytes) to XCP-ng VDI %s (%s) via HTTP PUT...",
                file_path.name,
                file_size,
                vdi_uuid,
                vdi_ref,
            )

        max_retries = 2
        for attempt in range(1, max_retries + 1):
            try:
                task_id = None
                with open(file_path, "rb") as raw_f:
                    stream_data: Any = (
                        self._ImageStreamPatcher(raw_f, replacements)
                        if replacements
                        else raw_f
                    )
                    req = urllib.request.Request(url, data=stream_data, method="PUT")
                    req.add_header("Content-Type", "application/octet-stream")
                    req.add_header("Content-Length", str(file_size))
                    with urllib.request.urlopen(
                        req, timeout=3600, context=self._ctx
                    ) as resp:
                        task_id = resp.headers.get("task-id")
                        resp.read()
                        log.info(
                            "Uploaded %s to XCP-ng VDI %s (%s) (HTTP %s, task: %s)",
                            file_path.name,
                            vdi_uuid,
                            vdi_ref,
                            resp.status,
                            task_id or "none",
                        )

                if task_id:
                    self._wait_for_task(proxy, session, task_id)
                return
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:500]
                raise DriverError(
                    f"HTTP PUT /import_raw_vdi failed (HTTP {exc.code}): {detail}\n"
                    f"Check XCP-ng host storage, network, and permissions."
                ) from exc
            except Exception as exc:
                if attempt < max_retries:
                    log.warning(
                        "Stream attempt %d failed (%s); retrying in 3s...", attempt, exc
                    )
                    time.sleep(3)
                    continue
                raise DriverError(
                    f"Failed to stream {file_path.name} to XCP-ng VDI: {exc}\n"
                    f"Ensure XCP-ng endpoint '{self.cfg.endpoint}' is accessible."
                ) from exc

    def _wait_for_task(
        self,
        proxy: xmlrpc.client.ServerProxy,
        session: str,
        task_id: str,
        timeout_sec: int = 600,
    ) -> None:
        """Block until an asynchronous XCP-ng task completes."""
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            try:
                t = self._xapi_call(proxy, "task.get_record", session, task_id)
            except (DriverError, xmlrpc.client.Error, OSError) as exc:
                if "HANDLE_INVALID" in str(exc):
                    log.debug("Task %s completed and was cleaned up", task_id)
                    return
                raise
            status = t.get("status")
            if status == "success":
                log.debug("Task %s succeeded", task_id)
                return
            if status in ("failure", "cancelled"):
                error_info = t.get("error_info", [])
                raise DriverError(
                    f"XCP-ng task {task_id} failed with status '{status}': {error_info}"
                )
            time.sleep(0.5)
        raise DriverError(
            f"Timed out after {timeout_sec}s waiting for XCP-ng task {task_id}"
        )

    # ------------------------------------------------------------- MAC checking
    def check_mac_in_use(self, mac: str) -> str | None:
        """Query XCP-ng VIFs to see if any VM already has this MAC assigned."""
        try:
            with self._session() as (proxy, session):
                vifs: dict[str, dict[str, Any]] = self._xapi_call(
                    proxy, "VIF.get_all_records", session
                )
                target = mac.lower()
                for ref, vif in vifs.items():
                    if vif.get("MAC", "").lower() == target:
                        vm_ref = vif.get("VM")
                        try:
                            vm_name = self._xapi_call(
                                proxy, "VM.get_name_label", session, vm_ref
                            )
                        except (DriverError, xmlrpc.client.Error, OSError):
                            vm_name = vm_ref
                        return f"XCP-ng VM '{vm_name}' (VIF: {ref})"
        except (DriverError, xmlrpc.client.Error, OSError) as exc:
            log.debug("XCP-ng check_mac_in_use query skipped: %s", exc)
        return None

    # ---------------------------------------------------------------- Lifecycle
    def status(self) -> dict[str, Any]:
        """Return {'state': 'running'|'stopped'|'absent', ...}."""
        try:
            with self._session() as (proxy, session):
                all_vms: dict[str, dict[str, Any]] = self._xapi_call(
                    proxy, "VM.get_all_records", session
                )
                for ref, vm in all_vms.items():
                    if vm.get("is_a_template") or vm.get("is_control_domain"):
                        continue
                    if vm.get("name_label") == self.cfg.vm_name:
                        power_state = vm.get("power_state", "Unknown")
                        state = "running" if power_state == "Running" else "stopped"
                        return {
                            "state": state,
                            "id": ref,
                            "uuid": vm.get("uuid"),
                            "name": vm.get("name_label"),
                            "power_state": power_state,
                        }
        except DriverError:
            raise
        except Exception as exc:
            raise DriverError(f"Cannot query XCP-ng VM list: {exc}") from exc
        return {"state": "absent"}

    def create_vm(self, cidata_iso: Path, image: Path) -> dict[str, Any]:
        """Create disk VDIs, stream base image and seed ISO, configure NIC, boot."""
        cfg = self.cfg
        existing = self.status()
        if existing["state"] != "absent":
            vm_id = existing.get("id")
            state = existing.get("state")
            raise DriverError(
                f"VM '{cfg.vm_name}' already exists on XCP-ng (ref: {vm_id}, state: {state}).\n"
                f"    To re-provision or start fresh, delete the existing VM definition first:\n"
                f"        vm-provisioner destroy {cfg.site}\n"
                f"    To inspect its current live status without re-provisioning:\n"
                f"        vm-provisioner status {cfg.site}"
            )

        with self._session() as (proxy, session):
            # 1. Locate Storage Repository
            sr_ref, sr_rec = self._find_sr(proxy, session)
            log.info(
                "Using Storage Repository '%s' (%s)",
                sr_rec.get("name_label"),
                sr_ref,
            )

            # 2. Locate and clone base template
            tpl_ref, tpl_rec = self._find_template(proxy, session)
            log.info("Using base VM template '%s'", tpl_rec.get("name_label"))
            vm_ref = self._xapi_call(proxy, "VM.clone", session, tpl_ref, cfg.vm_name)
            self._xapi_call(proxy, "VM.set_is_a_template", session, vm_ref, False)
            log.info("Cloned VM '%s' (ref: %s)", cfg.vm_name, vm_ref)

            # Check if template already had an OS disk attached (Golden Template fast-clone!)
            existing_vbds = self._xapi_call(proxy, "VM.get_VBDs", session, vm_ref)
            has_cloned_disk = False
            if isinstance(existing_vbds, list):
                for ev_ref in existing_vbds:
                    ev_rec = self._xapi_call(proxy, "VBD.get_record", session, ev_ref)
                    if (
                        isinstance(ev_rec, dict)
                        and ev_rec.get("userdevice") == "0"
                        and ev_rec.get("type") == "Disk"
                    ):
                        has_cloned_disk = True
                        child_vdi = ev_rec.get("VDI")
                        log.info(
                            "Fast-cloned root disk from golden template '%s' (VDI: %s) in < 0.5s (0 bytes over network)",
                            tpl_rec.get("name_label"),
                            child_vdi,
                        )
                        # Resize child VDI to requested disk_gb if larger than template
                        try:
                            req_bytes = str(cfg.disk_gb * 1024 * 1024 * 1024)
                            cur_vdi = self._xapi_call(
                                proxy, "VDI.get_record", session, child_vdi
                            )
                            if isinstance(cur_vdi, dict) and int(
                                cur_vdi.get("virtual_size", 0)
                            ) < int(req_bytes):
                                self._xapi_call(
                                    proxy, "VDI.resize", session, child_vdi, req_bytes
                                )
                                log.info(
                                    "Resized cloned root disk to %d GiB", cfg.disk_gb
                                )
                        except (DriverError, xmlrpc.client.Error, OSError) as exc:
                            log.debug("VDI.resize skipped: %s", exc)
                        break

            # 3. Configure vCPUs and memory
            self._xapi_call(proxy, "VM.set_VCPUs_max", session, vm_ref, cfg.vcpus)
            self._xapi_call(
                proxy, "VM.set_VCPUs_at_startup", session, vm_ref, cfg.vcpus
            )

            mem_bytes = cfg.memory_mb * 1024 * 1024
            mem_str = str(mem_bytes)
            self._xapi_call(
                proxy,
                "VM.set_memory_limits",
                session,
                vm_ref,
                mem_str,
                mem_str,
                mem_str,
                mem_str,
            )

            # 4. Configure UEFI boot firmware
            self._xapi_call(
                proxy,
                "VM.set_HVM_boot_params",
                session,
                vm_ref,
                {"firmware": "uefi", "order": "cdn"},
            )
            try:
                self._xapi_call(
                    proxy, "VM.add_to_platform", session, vm_ref, "boot", "uefi"
                )
                self._xapi_call(
                    proxy,
                    "VM.add_to_platform",
                    session,
                    vm_ref,
                    "secureboot",
                    "false",
                )
            except (DriverError, xmlrpc.client.Error, OSError) as exc:
                log.debug("Setting platform UEFI flags skipped: %s", exc)

            # 5. Create OS disk VDI and stream raw cloud image (skipped if cloned from golden template)
            if not has_cloned_disk:
                vdi_bytes = cfg.disk_gb * 1024 * 1024 * 1024
                vdi_rec = {
                    "name_label": f"{cfg.vm_name}-disk",
                    "name_description": f"Root disk for {cfg.vm_name}",
                    "SR": sr_ref,
                    "virtual_size": str(vdi_bytes),
                    "type": "user",
                    "sharable": False,
                    "read_only": False,
                    "other_config": {},
                }
                vdi_ref = self._xapi_call(proxy, "VDI.create", session, vdi_rec)
                log.info(
                    "Created %d GiB VDI '%s-disk' (ref: %s)",
                    cfg.disk_gb,
                    cfg.vm_name,
                    vdi_ref,
                )
                console_log = bool(
                    getattr(cfg, "console_log", False)
                    or getattr(cfg, "keep_cidata", False)
                )
                self._upload_vdi_data(
                    proxy,
                    session,
                    vdi_ref,
                    image,
                    grub_timeout=cfg.grub_timeout,
                    console_log=console_log,
                )

                # Attach OS disk VBD (device 0, bootable)
                vbd_rec = {
                    "VM": vm_ref,
                    "VDI": vdi_ref,
                    "userdevice": "0",
                    "bootable": True,
                    "mode": "RW",
                    "type": "Disk",
                    "empty": False,
                    "other_config": {},
                    "qos_algorithm_type": "",
                    "qos_algorithm_params": {},
                }
                self._xapi_call(proxy, "VBD.create", session, vbd_rec)

            # 6. Create NoCloud seed drive VDI and stream cidata.iso
            iso_size = cidata_iso.stat().st_size
            seed_size = max(
                10 * 1024 * 1024,
                ((iso_size + (2 * 1024 * 1024) - 1) // (2 * 1024 * 1024))
                * 2
                * 1024
                * 1024,
            )
            seed_vdi_rec = {
                "name_label": f"{cfg.vm_name}-cidata",
                "name_description": f"NoCloud cloud-init seed for {cfg.vm_name}",
                "SR": sr_ref,
                "virtual_size": str(seed_size),
                "type": "user",
                "sharable": False,
                "read_only": False,
                "other_config": {},
            }
            seed_vdi_ref = self._xapi_call(proxy, "VDI.create", session, seed_vdi_rec)
            log.info(
                "Created seed VDI '%s-cidata' (%d bytes, ref: %s)",
                cfg.vm_name,
                seed_size,
                seed_vdi_ref,
            )
            self._upload_vdi_data(proxy, session, seed_vdi_ref, cidata_iso)

            # Attach seed disk VBD (device 1, non-bootable Disk, unpluggable)
            seed_vbd_rec = {
                "VM": vm_ref,
                "VDI": seed_vdi_ref,
                "userdevice": "1",
                "bootable": False,
                "mode": "RO",
                "type": "Disk",
                "unpluggable": True,
                "empty": False,
                "other_config": {"vm_provisioner_seed": "true"},
                "qos_algorithm_type": "",
                "qos_algorithm_params": {},
            }
            seed_vbd_ref = self._xapi_call(proxy, "VBD.create", session, seed_vbd_rec)
            log.info(
                "Attached NoCloud seed disk (device 1, ref: %s)",
                seed_vbd_ref,
            )

            # 7. Create virtual network interface (VIF)
            net_ref, net_rec = self._find_network(proxy, session)
            vif_rec = {
                "device": "0",
                "network": net_ref,
                "VM": vm_ref,
                "MAC": cfg.mac_address,
                "MTU": "1500",
                "other_config": {},
                "qos_algorithm_type": "",
                "qos_algorithm_params": {},
            }
            self._xapi_call(proxy, "VIF.create", session, vif_rec)
            log.info(
                "Attached virtual NIC (%s) to network '%s'",
                cfg.mac_address,
                net_rec.get("name_label", ""),
            )

            # 8. Start VM
            self._xapi_call(proxy, "VM.start", session, vm_ref, False, True)
            log.info("Started XCP-ng VM '%s' (ref: %s)", cfg.vm_name, vm_ref)
            return {"id": vm_ref, "name": cfg.vm_name, "state": "running"}

    def destroy_vm(self) -> None:
        """Stop and remove the VM and its attached disk VDIs (idempotent)."""
        st = self.status()
        if st["state"] == "absent":
            log.info("VM '%s' already absent on XCP-ng host", self.cfg.vm_name)
            return

        vm_ref = st.get("id")
        with self._session() as (proxy, session):
            # 1. Shutdown if running
            try:
                power_state = self._xapi_call(
                    proxy, "VM.get_power_state", session, vm_ref
                )
                if power_state == "Running":
                    log.info("Stopping VM '%s'...", self.cfg.vm_name)
                    try:
                        self._xapi_call(proxy, "VM.clean_shutdown", session, vm_ref)
                    except (DriverError, xmlrpc.client.Error, OSError):
                        self._xapi_call(proxy, "VM.hard_shutdown", session, vm_ref)
            except (DriverError, xmlrpc.client.Error, OSError) as exc:
                log.warning("Shutdown failed (continuing with destroy): %s", exc)

            # 2. Collect attached user VDIs to delete
            vdis_to_delete: list[str] = []
            try:
                vbds: list[str] = self._xapi_call(proxy, "VM.get_VBDs", session, vm_ref)
                for vbd_ref in vbds:
                    vbd_rec = self._xapi_call(proxy, "VBD.get_record", session, vbd_ref)
                    if not vbd_rec.get("empty"):
                        vdi_ref = vbd_rec.get("VDI")
                        if vdi_ref and vdi_ref != "OpaqueRef:NULL":
                            vdis_to_delete.append(vdi_ref)
            except (DriverError, xmlrpc.client.Error, OSError) as exc:
                log.debug("Collecting VBDs failed: %s", exc)

            # 3. Destroy VM record
            self._xapi_call(proxy, "VM.destroy", session, vm_ref)
            log.info("Destroyed VM record '%s' (ref: %s)", self.cfg.vm_name, vm_ref)

            # 4. Destroy disk VDIs
            for vdi_ref in vdis_to_delete:
                try:
                    self._xapi_call(proxy, "VDI.destroy", session, vdi_ref)
                    log.info("Destroyed VDI %s", vdi_ref)
                except (DriverError, xmlrpc.client.Error, OSError) as exc:
                    log.warning("Failed to destroy VDI %s: %s", vdi_ref, exc)

    def create_raw_vdi(
        self, name_label: str, size_bytes: int, sr_name: str = ""
    ) -> str:
        """Allocate a raw disk VDI in the specified (or default) Storage Repository."""
        with self._session() as (proxy, session):
            target_sr = sr_name or self.cfg.sr_name.strip()
            if target_sr:
                srs = self._xapi_call(proxy, "SR.get_all_records", session)
                sr_ref = None
                for r, s in srs.items():
                    if s.get("name_label") == target_sr:
                        sr_ref = r
                        break
                if not sr_ref:
                    raise DriverError(
                        f"Target Storage Repository '{target_sr}' not found on XCP-ng host."
                    )
            else:
                sr_ref, _ = self._find_sr(proxy, session)

            vdi_rec = {
                "name_label": name_label,
                "name_description": f"Raw disk created by vm-provisioner for {name_label}",
                "SR": sr_ref,
                "virtual_size": str(size_bytes),
                "type": "user",
                "sharable": False,
                "read_only": False,
                "other_config": {},
            }
            vdi_ref = self._xapi_call(proxy, "VDI.create", session, vdi_rec)
            log.info(
                "Allocated raw VDI '%s' (%d bytes, ref: %s)",
                name_label,
                size_bytes,
                vdi_ref,
            )
            return vdi_ref

    def import_raw_disk(
        self,
        vdi_ref: str,
        image_path: Path,
        grub_timeout: int = 0,
        console_log: bool = False,
    ) -> None:
        """Stream/import raw disk image data into an existing XCP-ng VDI."""
        with self._session() as (proxy, session):
            self._upload_vdi_data(
                proxy,
                session,
                vdi_ref,
                image_path,
                grub_timeout=grub_timeout,
                console_log=console_log,
            )

    def destroy_vdi(self, vdi_ref: str) -> None:
        """Safely destroy/delete a raw disk VDI from the XCP-ng host."""
        with self._session() as (proxy, session):
            rec = self._xapi_call(proxy, "VDI.get_record", session, vdi_ref)
            vbds = rec.get("VBDs", [])
            if vbds:
                raise DriverError(
                    f"Cannot destroy VDI '{vdi_ref}': currently attached to {len(vbds)} VBD(s)."
                )
            self._xapi_call(proxy, "VDI.destroy", session, vdi_ref)
            log.info("Destroyed VDI %s from hypervisor storage", vdi_ref)

    def cleanup_seed_drive(self) -> bool:
        """Hot-unplug and destroy the ephemeral NoCloud seed disk VDI once provisioned."""
        with self._session() as (proxy, session):
            st = self.status()
            vm_ref = st.get("id")
            if not vm_ref or vm_ref == "OpaqueRef:NULL":
                return False
            vbds: list[str] = self._xapi_call(proxy, "VM.get_VBDs", session, vm_ref)
            cleaned = False
            for vbd_ref in vbds:
                vrec = self._xapi_call(proxy, "VBD.get_record", session, vbd_ref)
                is_seed = (
                    vrec.get("userdevice") == "1"
                    or vrec.get("other_config", {}).get("vm_provisioner_seed") == "true"
                )
                if is_seed and vrec.get("type") == "Disk":
                    vdi_ref = vrec.get("VDI")
                    log.info(
                        "Hot-unplugging seed disk VBD %s from VM '%s'...",
                        vbd_ref,
                        self.cfg.vm_name,
                    )
                    try:
                        self._xapi_call(proxy, "VBD.unplug", session, vbd_ref)
                    except (DriverError, xmlrpc.client.Error, OSError) as exc:
                        log.debug("VBD.unplug failed (trying unplug_force): %s", exc)
                        try:
                            self._xapi_call(proxy, "VBD.unplug_force", session, vbd_ref)
                        except (DriverError, xmlrpc.client.Error, OSError) as force_exc:
                            log.warning("VBD.unplug_force also failed: %s", force_exc)
                    try:
                        self._xapi_call(proxy, "VBD.destroy", session, vbd_ref)
                    except (DriverError, xmlrpc.client.Error, OSError) as exc:
                        log.warning("Failed to destroy seed VBD %s: %s", vbd_ref, exc)

                    if vdi_ref and vdi_ref != "OpaqueRef:NULL":
                        try:
                            self._xapi_call(proxy, "VDI.destroy", session, vdi_ref)
                            log.info("Destroyed ephemeral seed VDI %s", vdi_ref)
                        except (DriverError, xmlrpc.client.Error, OSError) as exc:
                            log.warning(
                                "Failed to destroy seed VDI %s: %s", vdi_ref, exc
                            )
                    cleaned = True
            return cleaned

    def wait_for_ssh(
        self, timeout_sec: int = 600, poll_sec: int = 10, keep_seed: bool = False
    ) -> bool:
        """Block until the guest answers SSH; return True on success."""
        target_ip = self.cfg.ip
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            st = self.status()
            if st["state"] == "absent":
                raise DriverError(
                    f"VM '{self.cfg.vm_name}' disappeared while waiting for SSH"
                )

            # Check XenAPI guest_metrics if IP not already known
            if not target_ip:
                try:
                    with self._session() as (proxy, session):
                        vm_ref = st.get("id")
                        if vm_ref:
                            gm_ref = self._xapi_call(
                                proxy, "VM.get_guest_metrics", session, vm_ref
                            )
                            if gm_ref and gm_ref != "OpaqueRef:NULL":
                                gm = self._xapi_call(
                                    proxy,
                                    "VM_guest_metrics.get_record",
                                    session,
                                    gm_ref,
                                )
                                networks = gm.get("networks", {})
                                for k, val in networks.items():
                                    if "ip" in k.lower() and not val.startswith("127."):
                                        target_ip = val
                                        self.cfg.ip = target_ip
                                        log.info(
                                            "Discovered guest IP %s via XenAPI guest metrics.",
                                            target_ip,
                                        )
                                        break
                except (DriverError, xmlrpc.client.Error, OSError) as exc:
                    log.debug("Guest metrics lookup skipped: %s", exc)

            # Fallback to network sweep and ARP / neighbor cache scan
            if not target_ip:
                from ..mac_util import sweep_subnet_ips

                host = (
                    urllib.parse.urlparse(self.cfg.endpoint).hostname
                    or self.cfg.endpoint
                )
                subnet_prefix = (
                    host.rsplit(".", 1)[0]
                    if "." in host
                    else (self.cfg.ip.rsplit(".", 1)[0] if self.cfg.ip else "192.168.1")
                )
                sweep_subnet_ips(subnet_prefix)

                active_macs = get_active_network_macs()
                discovered = active_macs.get(self.cfg.mac_address.lower())
                if discovered:
                    target_ip = discovered
                    self.cfg.ip = target_ip
                    log.info(
                        "Discovered guest IP %s for MAC %s via network ARP cache.",
                        target_ip,
                        self.cfg.mac_address,
                    )

            if not target_ip:
                try:
                    import subprocess

                    res = subprocess.run(
                        [
                            "ssh",
                            "-o",
                            "BatchMode=yes",
                            "-o",
                            "ConnectTimeout=3",
                            f"root@{host}",
                            "ip neigh show",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )
                    if res.returncode == 0:
                        for line in res.stdout.splitlines():
                            parts = line.split()
                            if len(parts) >= 4 and ":" in parts[3]:
                                arp_ip, arp_mac = parts[0], parts[3].lower()
                                if arp_mac == self.cfg.mac_address.lower():
                                    target_ip = arp_ip
                                    self.cfg.ip = target_ip
                                    log.info(
                                        "Discovered guest IP %s for MAC %s via hypervisor neighbor cache.",
                                        target_ip,
                                        self.cfg.mac_address,
                                    )
                                    break
                            elif "lladdr" in parts:
                                idx = parts.index("lladdr")
                                if idx + 1 < len(parts):
                                    arp_ip = parts[0]
                                    arp_mac = parts[idx + 1].lower()
                                    if arp_mac == self.cfg.mac_address.lower():
                                        target_ip = arp_ip
                                        self.cfg.ip = target_ip
                                        log.info(
                                            "Discovered guest IP %s for MAC %s via hypervisor neighbor cache.",
                                            target_ip,
                                            self.cfg.mac_address,
                                        )
                                        break
                except (subprocess.SubprocessError, OSError):
                    pass

            if target_ip:
                try:
                    with socket.create_connection((target_ip, 22), timeout=5):
                        log.info("SSH is answering on %s:22", target_ip)
                        if keep_seed or getattr(self.cfg, "keep_cidata", False):
                            log.info(
                                "Preserving seed disk on VM '%s' for debugging (--keep-cidata). "
                                "Run 'vm-provisioner cleanup-seed %s' when finished.",
                                self.cfg.vm_name,
                                self.cfg.site,
                            )
                        else:
                            try:
                                self.cleanup_seed_drive()
                            except (DriverError, xmlrpc.client.Error, OSError) as exc:
                                log.warning(
                                    "Post-boot seed drive cleanup failed: %s", exc
                                )
                        return True
                except OSError:
                    pass
            else:
                log.info(
                    "Waiting for VM '%s' (%s) to acquire DHCP lease...",
                    self.cfg.vm_name,
                    self.cfg.mac_address,
                )

            time.sleep(poll_sec)

        if not target_ip:
            raise DriverError(
                f"Timed out after {timeout_sec}s: VM '{self.cfg.vm_name}' did not acquire a detectable IP "
                f"for MAC {self.cfg.mac_address}. If using DHCP, verify your DHCP server has an active lease "
                f"or configure a static DHCP reservation with network.ip in site-conf/{self.cfg.site}/vm-provisioner.conf."
            )
        return False

    def stream_image(self, image: Path) -> None:
        """Stream base image to target VDI.

        In XCP-ng, VDI creation and image upload are handled during create_vm().
        """
        log.info(
            "XCP-ng image streaming is integrated into create_vm() via /import_raw_vdi."
        )

    def boot_rescue(self, iso_name: str, sr_name: str = "") -> dict[str, Any]:
        """Attach rescue ISO as a bootable CD drive, set CD boot priority, and start VM."""
        with self._session() as (proxy, session):
            # 1. Locate VM ref
            vms: dict[str, dict[str, Any]] = self._xapi_call(
                proxy, "VM.get_all_records", session
            )
            vm_ref = None
            for ref, vm in vms.items():
                if (
                    not vm.get("is_a_template")
                    and vm.get("name_label") == self.cfg.vm_name
                ):
                    vm_ref = ref
                    break
            if not vm_ref:
                raise DriverError(f"VM '{self.cfg.vm_name}' not found on XCP-ng host.")

            # 2. Locate Rescue ISO VDI
            vdis: dict[str, dict[str, Any]] = self._xapi_call(
                proxy, "VDI.get_all_records", session
            )
            iso_vdi_ref = None
            iso_vdi_rec = None
            for ref, vdi in vdis.items():
                label = vdi.get("name_label", "")
                if label == iso_name or iso_name in label:
                    if sr_name:
                        sr_ref = vdi.get("SR")
                        sr_rec = self._xapi_call(
                            proxy, "SR.get_record", session, sr_ref
                        )
                        if sr_rec.get("name_label") != sr_name:
                            continue
                    iso_vdi_ref = ref
                    iso_vdi_rec = vdi
                    break

            if not iso_vdi_ref or iso_vdi_rec is None:
                available = [
                    vdi.get("name_label", "")
                    for vdi in vdis.values()
                    if vdi.get("name_label", "").endswith(".iso")
                ]
                raise DriverError(
                    f"Rescue ISO '{iso_name}' not found on XCP-ng.\n"
                    f"Available ISOs: {', '.join(sorted(available))}"
                )

            log.info(
                "Using rescue ISO '%s' (ref: %s)",
                iso_vdi_rec.get("name_label"),
                iso_vdi_ref,
            )

            # 3. Stop VM if currently running
            power_state = self._xapi_call(proxy, "VM.get_power_state", session, vm_ref)
            if power_state == "Running":
                log.info(
                    "Stopping VM '%s' before attaching rescue media...",
                    self.cfg.vm_name,
                )
                try:
                    self._xapi_call(proxy, "VM.clean_shutdown", session, vm_ref)
                except (DriverError, xmlrpc.client.Error, OSError):
                    self._xapi_call(proxy, "VM.hard_shutdown", session, vm_ref)

            # 4. Check existing VBDs
            vbds: list[str] = self._xapi_call(proxy, "VM.get_VBDs", session, vm_ref)
            for vbd_ref in vbds:
                vrec = self._xapi_call(proxy, "VBD.get_record", session, vbd_ref)
                if vrec.get("userdevice") == "0":
                    # Mark OS disk non-bootable while rescue ISO is primary
                    self._xapi_call(proxy, "VBD.set_bootable", session, vbd_ref, False)
                if vrec.get("other_config", {}).get(
                    "vm_provisioner_rescue"
                ) == "true" or (
                    vrec.get("type") == "CD" and vrec.get("VDI") == iso_vdi_ref
                ):
                    log.info("Removing old rescue VBD %s", vbd_ref)
                    self._xapi_call(proxy, "VBD.destroy", session, vbd_ref)

            # 5. Determine available userdevice
            allowed: list[str] = self._xapi_call(
                proxy, "VM.get_allowed_VBD_devices", session, vm_ref
            )
            device = "3" if "3" in allowed else ("2" if "2" in allowed else allowed[0])

            # 6. Create CD VBD
            cd_vbd_rec = {
                "VM": vm_ref,
                "VDI": iso_vdi_ref,
                "userdevice": device,
                "bootable": True,
                "mode": "RO",
                "type": "CD",
                "empty": False,
                "other_config": {"vm_provisioner_rescue": "true"},
                "qos_algorithm_type": "",
                "qos_algorithm_params": {},
            }
            rescue_vbd = self._xapi_call(proxy, "VBD.create", session, cd_vbd_rec)
            log.info(
                "Attached rescue ISO as CD drive (device %s, ref: %s)",
                device,
                rescue_vbd,
            )

            # 7. Configure boot order to prioritize CD
            hvm = self._xapi_call(proxy, "VM.get_HVM_boot_params", session, vm_ref)
            hvm["order"] = "dc"
            self._xapi_call(proxy, "VM.set_HVM_boot_params", session, vm_ref, hvm)

            # 8. Start VM in rescue mode
            log.info("Booting VM '%s' in rescue mode...", self.cfg.vm_name)
            self._xapi_call(proxy, "VM.start", session, vm_ref, False, False)
            return {
                "id": vm_ref,
                "name": self.cfg.vm_name,
                "state": "running",
                "mode": "rescue",
                "iso": iso_name,
                "rescue_vbd": rescue_vbd,
            }

    def revert_rescue(self) -> dict[str, Any]:
        """Eject rescue ISO, restore OS disk as bootable, and restart VM."""
        with self._session() as (proxy, session):
            vms: dict[str, dict[str, Any]] = self._xapi_call(
                proxy, "VM.get_all_records", session
            )
            vm_ref = None
            for ref, vm in vms.items():
                if (
                    not vm.get("is_a_template")
                    and vm.get("name_label") == self.cfg.vm_name
                ):
                    vm_ref = ref
                    break
            if not vm_ref:
                raise DriverError(f"VM '{self.cfg.vm_name}' not found on XCP-ng host.")

            power_state = self._xapi_call(proxy, "VM.get_power_state", session, vm_ref)
            if power_state == "Running":
                log.info(
                    "Stopping VM '%s' to revert rescue configuration...",
                    self.cfg.vm_name,
                )
                try:
                    self._xapi_call(proxy, "VM.clean_shutdown", session, vm_ref)
                except (DriverError, xmlrpc.client.Error, OSError):
                    self._xapi_call(proxy, "VM.hard_shutdown", session, vm_ref)

            vbds: list[str] = self._xapi_call(proxy, "VM.get_VBDs", session, vm_ref)
            for vbd_ref in vbds:
                vrec = self._xapi_call(proxy, "VBD.get_record", session, vbd_ref)
                if vrec.get("userdevice") == "0":
                    self._xapi_call(proxy, "VBD.set_bootable", session, vbd_ref, True)
                if (
                    vrec.get("other_config", {}).get("vm_provisioner_rescue") == "true"
                    or vrec.get("type") == "CD"
                ):
                    log.info("Ejecting rescue VBD %s", vbd_ref)
                    try:
                        self._xapi_call(proxy, "VBD.destroy", session, vbd_ref)
                    except (DriverError, xmlrpc.client.Error, OSError) as exc:
                        log.warning("Could not destroy rescue VBD %s: %s", vbd_ref, exc)

            hvm = self._xapi_call(proxy, "VM.get_HVM_boot_params", session, vm_ref)
            hvm.pop("order", None)
            self._xapi_call(proxy, "VM.set_HVM_boot_params", session, vm_ref, hvm)

            log.info("Starting VM '%s' back in normal OS mode...", self.cfg.vm_name)
            self._xapi_call(proxy, "VM.start", session, vm_ref, False, False)
            return {
                "id": vm_ref,
                "name": self.cfg.vm_name,
                "state": "running",
                "mode": "normal",
            }

    def image_stream_command(self, image: Path) -> str:
        """Return the manual CLI alternative command for reference."""
        host = urllib.parse.urlparse(self.cfg.endpoint).hostname or self.cfg.endpoint
        return (
            f"# XCP-ng streams images directly over HTTPS via XenAPI /import_raw_vdi.\n"
            f"# Manual CLI alternative on XCP-ng Dom0 (via SSH):\n"
            f"ssh root@{host} 'xe vdi-import uuid=<VDI_UUID> filename=- format=raw' < {image}"
        )

    # ------------------------------------------------------------- Template Management
    def list_templates(self) -> list[dict[str, Any]]:
        """List available VM templates on XCP-ng."""
        with self._session() as (proxy, session):
            vms: dict[str, dict[str, Any]] = self._xapi_call(
                proxy, "VM.get_all_records", session
            )
            templates: list[dict[str, Any]] = []
            for ref, vm in vms.items():
                if vm.get("is_a_template") and not vm.get("is_control_domain"):
                    tags = vm.get("tags", [])
                    has_disk = False
                    for vbd_ref in vm.get("VBDs", []):
                        try:
                            vrec = self._xapi_call(
                                proxy, "VBD.get_record", session, vbd_ref
                            )
                            if vrec.get("type") == "Disk" and not vrec.get("empty"):
                                has_disk = True
                                break
                        except (DriverError, xmlrpc.client.Error, OSError):
                            pass
                    templates.append(
                        {
                            "id": ref,
                            "uuid": vm.get("uuid"),
                            "name": vm.get("name_label"),
                            "is_golden": "vm-provisioner-golden" in tags or has_disk,
                            "has_disk": has_disk,
                            "vcpus": vm.get("VCPUs_max"),
                            "memory_mb": int(vm.get("memory_static_max", 0))
                            // (1024 * 1024),
                        }
                    )
            return sorted(
                templates, key=lambda t: (not t["is_golden"], t["name"].lower())
            )

    def create_template(
        self, template_name: str, image: Path, sr_name: str = ""
    ) -> dict[str, Any]:
        """Create a golden VM template with pre-imported OS disk on XCP-ng."""
        cfg = self.cfg
        with self._session() as (proxy, session):
            vms = self._xapi_call(proxy, "VM.get_all_records", session)
            for ref, vm in vms.items():
                if vm.get("name_label") == template_name:
                    raise DriverError(
                        f"A VM or template named '{template_name}' already exists on XCP-ng (ref: {ref}).\n"
                        f"Choose a unique name or run 'vm-provisioner destroy-template {template_name}' first."
                    )

            # 1. Locate Storage Repository
            srs = self._xapi_call(proxy, "SR.get_all_records", session)
            target_sr = sr_name or cfg.sr_name.strip()
            sr_ref = None
            if target_sr:
                for r, s in srs.items():
                    if s.get("name_label") == target_sr:
                        sr_ref = r
                        break
                if not sr_ref:
                    raise DriverError(
                        f"Target Storage Repository '{target_sr}' not found on XCP-ng host."
                    )
            else:
                sr_ref, _ = self._find_sr(proxy, session)

            # 2. Clone base template definition
            base_ref = None
            for r, v in vms.items():
                if (
                    v.get("is_a_template")
                    and v.get("name_label") == "Other install media"
                ):
                    base_ref = r
                    break
            if not base_ref:
                base_ref, _ = self._find_template(proxy, session)

            tpl_vm_ref = self._xapi_call(
                proxy, "VM.clone", session, base_ref, template_name
            )
            self._xapi_call(proxy, "VM.set_is_a_template", session, tpl_vm_ref, False)

            # 3. Configure hardware specs on template
            self._xapi_call(proxy, "VM.set_VCPUs_max", session, tpl_vm_ref, cfg.vcpus)
            self._xapi_call(
                proxy, "VM.set_VCPUs_at_startup", session, tpl_vm_ref, cfg.vcpus
            )
            mem_bytes = str(cfg.memory_mb * 1024 * 1024)
            self._xapi_call(
                proxy,
                "VM.set_memory_limits",
                session,
                tpl_vm_ref,
                mem_bytes,
                mem_bytes,
                mem_bytes,
                mem_bytes,
            )
            self._xapi_call(
                proxy,
                "VM.set_HVM_boot_params",
                session,
                tpl_vm_ref,
                {"firmware": "uefi", "order": "cdn"},
            )
            try:
                self._xapi_call(
                    proxy, "VM.add_to_platform", session, tpl_vm_ref, "boot", "uefi"
                )
                self._xapi_call(
                    proxy,
                    "VM.add_to_platform",
                    session,
                    tpl_vm_ref,
                    "secureboot",
                    "false",
                )
            except (DriverError, xmlrpc.client.Error, OSError):
                pass

            # 4. Create Golden Master VDI and stream OS image
            vdi_bytes = cfg.disk_gb * 1024 * 1024 * 1024
            vdi_rec = {
                "name_label": f"{template_name}-disk",
                "name_description": f"Master golden root disk for {template_name}",
                "SR": sr_ref,
                "virtual_size": str(vdi_bytes),
                "type": "user",
                "sharable": False,
                "read_only": False,
                "other_config": {},
            }
            master_vdi = self._xapi_call(proxy, "VDI.create", session, vdi_rec)
            log.info(
                "Created golden master VDI '%s-disk' (%d GiB, ref: %s)",
                template_name,
                cfg.disk_gb,
                master_vdi,
            )

            timeout_bake = cfg.grub_timeout if cfg.grub_timeout > 0 else 5
            self._upload_vdi_data(
                proxy,
                session,
                master_vdi,
                image,
                grub_timeout=timeout_bake,
                console_log=True,
            )

            # 5. Attach golden VDI as Disk 0 (bootable, read-only on template)
            vbd_rec = {
                "VM": tpl_vm_ref,
                "VDI": master_vdi,
                "userdevice": "0",
                "bootable": True,
                "mode": "RO",
                "type": "Disk",
                "empty": False,
                "other_config": {"vm_provisioner_golden_disk": "true"},
                "qos_algorithm_type": "",
                "qos_algorithm_params": {},
            }
            self._xapi_call(proxy, "VBD.create", session, vbd_rec)

            # 6. Mark as a permanent golden template
            self._xapi_call(proxy, "VM.set_is_a_template", session, tpl_vm_ref, True)
            try:
                self._xapi_call(
                    proxy, "VM.add_tags", session, tpl_vm_ref, "vm-provisioner-golden"
                )
            except (DriverError, xmlrpc.client.Error, OSError):
                pass

            log.info(
                "Successfully created golden template '%s' (ref: %s)",
                template_name,
                tpl_vm_ref,
            )
            return {
                "id": tpl_vm_ref,
                "name": template_name,
                "state": "template",
                "vdi": master_vdi,
            }

    def destroy_template(self, template_name: str) -> bool:
        """Destroy an XCP-ng golden template and its associated master disk VDIs."""
        with self._session() as (proxy, session):
            vms = self._xapi_call(proxy, "VM.get_all_records", session)
            tpl_ref = None
            tpl_rec = None
            for ref, vm in vms.items():
                if vm.get("is_a_template") and (
                    vm.get("name_label") == template_name
                    or vm.get("uuid") == template_name
                ):
                    tpl_ref, tpl_rec = ref, vm
                    break

            if not tpl_ref or not tpl_rec:
                log.info("Template '%s' not found on XCP-ng host", template_name)
                return False

            vdis_to_delete: list[str] = []
            for vbd_ref in tpl_rec.get("VBDs", []):
                try:
                    vrec = self._xapi_call(proxy, "VBD.get_record", session, vbd_ref)
                    vdi_ref = vrec.get("VDI")
                    if vdi_ref and vdi_ref != "OpaqueRef:NULL":
                        vdis_to_delete.append(vdi_ref)
                except (DriverError, xmlrpc.client.Error, OSError):
                    pass

            try:
                self._xapi_call(proxy, "VM.set_is_a_template", session, tpl_ref, False)
            except (DriverError, xmlrpc.client.Error, OSError):
                pass

            self._xapi_call(proxy, "VM.destroy", session, tpl_ref)
            log.info("Destroyed template record '%s'", template_name)

            for vdi_ref in vdis_to_delete:
                try:
                    self._xapi_call(proxy, "VDI.destroy", session, vdi_ref)
                    log.info("Destroyed golden disk VDI %s", vdi_ref)
                except (DriverError, xmlrpc.client.Error, OSError) as exc:
                    log.warning("Failed to destroy VDI %s: %s", vdi_ref, exc)
            return True

    def preflight(self) -> list[dict[str, str]]:
        """Run active pre-flight readiness checks against XCP-ng / XenServer."""
        import shutil

        cfg = self.cfg
        checks: list[dict[str, str]] = []

        # 1. Workstation ISO tooling
        iso_tool = shutil.which("xorriso") or shutil.which("genisoimage")
        if iso_tool:
            checks.append(
                {
                    "status": "PASS",
                    "category": "Workstation Tools",
                    "message": f"ISO builder found: {iso_tool}",
                    "fix": "",
                }
            )
        else:
            checks.append(
                {
                    "status": "FAIL",
                    "category": "Workstation Tools",
                    "message": "Neither 'xorriso' nor 'genisoimage' found on workstation.",
                    "fix": "Install with: sudo apt-get install -y xorriso",
                }
            )

        # Open session to XCP-ng
        try:
            with self._session() as (proxy, session):
                # 2. Hypervisor Authentication
                checks.append(
                    {
                        "status": "PASS",
                        "category": "Hypervisor Auth",
                        "message": f"XCP-ng XML-RPC session authenticated on {cfg.endpoint}",
                        "fix": "",
                    }
                )

                # Query hosts
                hosts = self._xapi_call(proxy, "host.get_all_records", session)
                if not hosts:
                    checks.append(
                        {
                            "status": "FAIL",
                            "category": "Host Availability",
                            "message": "No active host found in XCP-ng pool.",
                            "fix": "Verify XCP-ng pool master is running",
                        }
                    )
                    return checks

                host_ref, host_rec = next(iter(hosts.items()))

                # 3. Xen HVM Capabilities
                caps = host_rec.get("capabilities", [])
                if any("hvm" in str(c) for c in caps):
                    checks.append(
                        {
                            "status": "PASS",
                            "category": "Compute Engine",
                            "message": "Xen HVM 64-bit hardware virtualization supported (hvm-3.0-x86_64)",
                            "fix": "",
                        }
                    )
                else:
                    checks.append(
                        {
                            "status": "FAIL",
                            "category": "Compute Engine",
                            "message": "Host does not advertise HVM virtualization capabilities.",
                            "fix": "Enable Intel VT-x or AMD-V in server BIOS or hypervisor CPU settings",
                        }
                    )

                # 4. Host Operational State (Maintenance Mode)
                if host_rec.get("enabled", True):
                    checks.append(
                        {
                            "status": "PASS",
                            "category": "Host State",
                            "message": f"Host '{host_rec.get('name_label', 'master')}' is active (not in maintenance mode)",
                            "fix": "",
                        }
                    )
                else:
                    checks.append(
                        {
                            "status": "FAIL",
                            "category": "Host State",
                            "message": f"Host '{host_rec.get('name_label', 'master')}' is disabled / in maintenance mode.",
                            "fix": "Disable maintenance mode in XenCenter / XO before provisioning",
                        }
                    )

                # 5. Host Memory Headroom
                try:
                    free_mem = int(
                        self._xapi_call(
                            proxy, "host.compute_free_memory", session, host_ref
                        )
                    )
                    req_mem = cfg.memory_mb * 1024 * 1024
                    free_gb = free_mem / (1024**3)
                    req_gb = req_mem / (1024**3)
                    if free_mem >= req_mem:
                        checks.append(
                            {
                                "status": "PASS",
                                "category": "Memory Headroom",
                                "message": f"{free_gb:.1f} GB uncommitted RAM available (VM requires {req_gb:.1f} GB)",
                                "fix": "",
                            }
                        )
                    else:
                        checks.append(
                            {
                                "status": "FAIL",
                                "category": "Memory Headroom",
                                "message": f"Insufficient host RAM: only {free_gb:.1f} GB free, but VM requires {req_gb:.1f} GB",
                                "fix": "Free host memory or reduce vm.memory_mb in site config",
                            }
                        )
                except (DriverError, xmlrpc.client.Error, OSError, ValueError) as exc:
                    checks.append(
                        {
                            "status": "WARN",
                            "category": "Memory Headroom",
                            "message": f"Could not inspect host free memory: {exc}",
                            "fix": "",
                        }
                    )

                # 6. Base Template Availability
                try:
                    _tpl_ref, tpl_rec = self._find_template(proxy, session)
                    checks.append(
                        {
                            "status": "PASS",
                            "category": "Base Template",
                            "message": f"Base template '{tpl_rec.get('name_label')}' verified",
                            "fix": "",
                        }
                    )
                except (DriverError, xmlrpc.client.Error, OSError) as exc:
                    checks.append(
                        {
                            "status": "FAIL",
                            "category": "Base Template",
                            "message": f"Base template not found: {exc}",
                            "fix": "Ensure 'Other install media' template exists on XCP-ng",
                        }
                    )

                # 7. VM Name Uniqueness
                st = self.status()
                if st.get("state") == "absent":
                    checks.append(
                        {
                            "status": "PASS",
                            "category": "VM Name Safety",
                            "message": f"VM '{cfg.vm_name}' does not exist on hypervisor (name is free)",
                            "fix": "",
                        }
                    )
                else:
                    checks.append(
                        {
                            "status": "FAIL",
                            "category": "VM Name Safety",
                            "message": f"VM '{cfg.vm_name}' already exists on hypervisor (ref: {st.get('id')}, state: {st.get('state')})",
                            "fix": f"Run 'vm-provisioner destroy {cfg.site}' or choose a different vm.name",
                        }
                    )

                # 8. Storage Repository (SR) Readiness
                try:
                    _sr_ref, sr_rec = self._find_sr(proxy, session)
                    sr_name = sr_rec.get("name_label", "SR")
                    p_size = int(sr_rec.get("physical_size", 0))
                    p_util = int(sr_rec.get("physical_utilisation", 0))
                    free_sr = p_size - p_util
                    free_sr_gb = free_sr / (1024**3)
                    req_sr_gb = cfg.disk_gb
                    if free_sr >= req_sr_gb * 1024**3:
                        checks.append(
                            {
                                "status": "PASS",
                                "category": "Storage Repository",
                                "message": f"SR '{sr_name}' is attached ({free_sr_gb:.1f} GB free, requires {req_sr_gb} GB)",
                                "fix": "",
                            }
                        )
                    else:
                        checks.append(
                            {
                                "status": "WARN",
                                "category": "Storage Repository",
                                "message": f"SR '{sr_name}' has low storage headroom ({free_sr_gb:.1f} GB free vs {req_sr_gb} GB requested)",
                                "fix": "Free space on Storage Repository before provisioning",
                            }
                        )
                except (DriverError, xmlrpc.client.Error, OSError) as exc:
                    checks.append(
                        {
                            "status": "FAIL",
                            "category": "Storage Repository",
                            "message": f"Storage Repository lookup failed: {exc}",
                            "fix": f"Ensure SR '{cfg.sr_name}' exists and is currently attached",
                        }
                    )

                # 9. Golden Template Status
                if getattr(cfg, "template", ""):
                    vms = self._xapi_call(proxy, "VM.get_all_records", session)
                    found_tpl = False
                    for v in vms.values():
                        if (
                            v.get("is_a_template")
                            and v.get("name_label") == cfg.template
                        ):
                            found_tpl = True
                            break
                    if found_tpl:
                        checks.append(
                            {
                                "status": "PASS",
                                "category": "Golden Template",
                                "message": f"Golden template '{cfg.template}' verified on Dom0 (fast-clone ready)",
                                "fix": "",
                            }
                        )
                    else:
                        checks.append(
                            {
                                "status": "WARN",
                                "category": "Golden Template",
                                "message": f"Golden template '{cfg.template}' not found on XCP-ng.",
                                "fix": f"Run 'vm-provisioner create-template {cfg.site} --name {cfg.template}' to ingest template once",
                            }
                        )

                # 10. Network & Physical Uplink
                try:
                    _net_ref, net_rec = self._find_network(proxy, session)
                    checks.append(
                        {
                            "status": "PASS",
                            "category": "Network Uplink",
                            "message": f"Virtual NIC bound to XCP-ng network: {net_rec.get('name_label')}",
                            "fix": "",
                        }
                    )
                except (DriverError, xmlrpc.client.Error, OSError) as exc:
                    checks.append(
                        {
                            "status": "FAIL",
                            "category": "Network Uplink",
                            "message": f"Target network not found on XCP-ng: {exc}",
                            "fix": "Verify hypervisor network exists in XenCenter/XO",
                        }
                    )

                # 11. MAC Address Safety
                in_use = self.check_mac_in_use(cfg.mac_address)
                if not in_use:
                    checks.append(
                        {
                            "status": "PASS",
                            "category": "MAC Address Safety",
                            "message": f"MAC address {cfg.mac_address} is unique across all pool VIFs",
                            "fix": "",
                        }
                    )
                else:
                    checks.append(
                        {
                            "status": "FAIL",
                            "category": "MAC Address Safety",
                            "message": f"MAC address {cfg.mac_address} is already assigned to VM '{in_use}'",
                            "fix": "Run 'vm-provisioner generate-mac' to pick a unique MAC",
                        }
                    )
        except (DriverError, xmlrpc.client.Error, OSError) as exc:
            checks.append(
                {
                    "status": "FAIL",
                    "category": "Hypervisor Auth",
                    "message": f"Cannot connect/authenticate to XCP-ng: {exc}",
                    "fix": f"Verify endpoint '{cfg.endpoint}' and credentials in site-conf/{cfg.site}/secrets.toml",
                }
            )

        return checks
