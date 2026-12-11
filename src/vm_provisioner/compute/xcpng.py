#!/usr/bin/env python3
"""XCP-ng / Xen Orchestra compute client.

Manages VM lifecycle on XCP-ng Dom0 via standard library XML-RPC XenAPI:
- Attaches or resolves TrueNAS NFSv4 Storage Repository (SR) or local SR
- Clones / instantiates VM from template
- Attaches the NoCloud cidata.iso seed drive
- Configures compute resources (vCPUs, memory limits) and boots the VM
"""

from __future__ import annotations

import contextlib
import logging
import ssl
import urllib.error
import urllib.parse
import urllib.request
import xmlrpc.client
from collections.abc import Iterator
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


class XCPngComputeError(RuntimeError):
    """Raised when XCP-ng compute operations fail."""


class XCPngComputeClient:
    """Manages XCP-ng compute resources via XenAPI XML-RPC."""

    def __init__(
        self,
        endpoint: str,
        user: str = "root",
        password: str = "",
        verify_ssl: bool = True,
        timeout: int = 30,
    ) -> None:
        self.endpoint = endpoint
        self.user = user
        self.password = password
        self.timeout = timeout
        self.ctx = ssl.create_default_context()
        if not verify_ssl:
            self.ctx.check_hostname = False
            self.ctx.verify_mode = ssl.CERT_NONE

    def _get_proxy(self) -> xmlrpc.client.ServerProxy:
        return xmlrpc.client.ServerProxy(
            self.endpoint,
            context=self.ctx,
            allow_none=True,
        )

    def _call(
        self,
        proxy: Any,
        method: str,
        *args: Any,
    ) -> Any:
        try:
            target = proxy
            for part in method.split("."):
                target = getattr(target, part)
            res = target(*args)
        except (xmlrpc.client.Error, OSError) as exc:
            raise XCPngComputeError(
                f"XCP-ng XML-RPC error calling {method}: {exc}"
            ) from exc

        if isinstance(res, dict) and "Status" in res:
            if res.get("Status") == "Success":
                return res.get("Value")
            err_details = res.get("ErrorDescription", ["Unknown XenAPI error"])
            raise XCPngComputeError(
                f"XenAPI error in {method}: {': '.join(err_details)}"
            )
        return res

    @contextlib.contextmanager
    def session(self) -> Iterator[tuple[xmlrpc.client.ServerProxy, str]]:
        proxy = self._get_proxy()
        session_id = self._call(
            proxy,
            "session.login_with_password",
            self.user,
            self.password,
            "1.3",
            "vm-provisioner",
        )
        try:
            yield proxy, session_id
        finally:
            with contextlib.suppress(Exception):
                self._call(proxy, "session.logout", session_id)

    def find_sr(
        self, proxy: xmlrpc.client.ServerProxy, session_id: str, name_label: str
    ) -> str:
        srs = self._call(proxy, "SR.get_by_name_label", session_id, name_label)
        if not srs:
            raise XCPngComputeError(
                f"Storage Repository '{name_label}' not found on XCP-ng."
            )
        return srs[0]

    def ensure_nfs_sr(
        self,
        proxy: xmlrpc.client.ServerProxy,
        session_id: str,
        server: str,
        server_path: str,
        sr_name: str,
    ) -> str:
        """Find existing NFS SR by name or attach a new NFS Storage Repository."""
        srs = self._call(proxy, "SR.get_by_name_label", session_id, sr_name)
        if srs:
            log.info(
                "Found existing Storage Repository '%s' (ref: %s)", sr_name, srs[0]
            )
            return srs[0]

        hosts = self._call(proxy, "host.get_all", session_id)
        if not hosts:
            raise XCPngComputeError("No XCP-ng hosts found in pool to attach NFS SR.")
        host_ref = hosts[0]

        device_config = {
            "server": server,
            "serverpath": server_path,
        }
        log.info(
            "Creating NFS Storage Repository '%s' pointing to %s:%s",
            sr_name,
            server,
            server_path,
        )
        return self._call(
            proxy,
            "SR.create",
            session_id,
            host_ref,
            device_config,
            "0",
            sr_name,
            f"vm-provisioner NFS SR for {server}:{server_path}",
            "nfs",
            "user",
            True,
            {},
        )

    def find_template(
        self, proxy: xmlrpc.client.ServerProxy, session_id: str, template_name: str
    ) -> str:
        all_vms = self._call(proxy, "VM.get_all_records", session_id)
        for ref, rec in all_vms.items():
            if rec.get("is_a_template") and rec.get("name_label") == template_name:
                return ref

        # Fallback to standard base template if specific named template not found
        for ref, rec in all_vms.items():
            if rec.get("is_a_template") and "Other install media" in rec.get(
                "name_label", ""
            ):
                log.info("Using fallback template 'Other install media' (ref: %s)", ref)
                return ref

        raise XCPngComputeError(f"Template '{template_name}' not found on XCP-ng host.")

    def clone_vm(
        self,
        proxy: xmlrpc.client.ServerProxy,
        session_id: str,
        template_ref: str,
        vm_name: str,
    ) -> str:
        existing = self._call(proxy, "VM.get_by_name_label", session_id, vm_name)
        if existing:
            raise XCPngComputeError(
                f"VM '{vm_name}' already exists on XCP-ng (ref: {existing[0]})."
            )

        vm_ref = self._call(proxy, "VM.clone", session_id, template_ref, vm_name)
        # Mark as provisioned VM rather than template
        self._call(proxy, "VM.set_is_a_template", session_id, vm_ref, False)
        return vm_ref

    def configure_hardware(
        self,
        proxy: xmlrpc.client.ServerProxy,
        session_id: str,
        vm_ref: str,
        vcpus: int,
        memory_mb: int,
    ) -> None:
        mem_bytes = str(memory_mb * 1024 * 1024)
        vcpu_str = str(max(1, vcpus))

        self._call(proxy, "VM.set_VCPUs_max", session_id, vm_ref, vcpu_str)
        self._call(proxy, "VM.set_VCPUs_at_startup", session_id, vm_ref, vcpu_str)

        self._call(proxy, "VM.set_memory_static_max", session_id, vm_ref, mem_bytes)
        self._call(proxy, "VM.set_memory_dynamic_max", session_id, vm_ref, mem_bytes)
        self._call(proxy, "VM.set_memory_dynamic_min", session_id, vm_ref, mem_bytes)
        self._call(proxy, "VM.set_memory_static_min", session_id, vm_ref, mem_bytes)

    def attach_cidata_iso(
        self,
        proxy: xmlrpc.client.ServerProxy,
        session_id: str,
        vm_ref: str,
        sr_ref: str,
        iso_path: Path,
    ) -> str:
        """Create seed VDI on SR, stream ISO bytes, and attach as read-only disk."""
        iso_size = iso_path.stat().st_size
        vdi_args = {
            "name_label": f"cidata-{iso_path.name}",
            "name_description": "Cloud-Init NoCloud cidata ISO seed",
            "SR": sr_ref,
            "virtual_size": str(max(iso_size, 10 * 1024 * 1024)),
            "type": "user",
            "sharable": False,
            "read_only": True,
            "other_config": {},
            "xenstore_data": {},
            "sm_config": {},
            "tags": ["vm-provisioner", "cidata"],
        }
        vdi_ref = self._call(proxy, "VDI.create", session_id, vdi_args)
        vdi_uuid = self._call(proxy, "VDI.get_uuid", session_id, vdi_ref)

        # Upload cidata.iso bytes via Dom0 HTTP PUT /import_raw_vdi
        parsed = urllib.parse.urlparse(self.endpoint)
        scheme = parsed.scheme if parsed.scheme in ("http", "https") else "https"
        netloc = parsed.netloc or parsed.path.split("/")[0]
        put_url = (
            f"{scheme}://{netloc}/import_raw_vdi?session_id={session_id}&vdi={vdi_uuid}"
        )

        with open(iso_path, "rb") as f:
            req = urllib.request.Request(
                put_url,
                data=f,
                headers={"Content-Length": str(iso_size)},
                method="PUT",
            )
            try:
                with urllib.request.urlopen(
                    req, context=self.ctx, timeout=self.timeout
                ) as resp:
                    resp.read()
            except Exception as exc:
                self._call(proxy, "VDI.destroy", session_id, vdi_ref)
                raise XCPngComputeError(
                    f"Failed to upload cidata ISO to VDI {vdi_uuid}: {exc}"
                ) from exc

        # Attach VDI as VBD
        vbd_args = {
            "VM": vm_ref,
            "VDI": vdi_ref,
            "userdevice": "1",
            "bootable": False,
            "mode": "RO",
            "type": "Disk",
            "unpluggable": True,
            "empty": False,
            "other_config": {},
            "qos_algorithm_type": "",
            "qos_algorithm_params": {},
        }
        vbd_ref = self._call(proxy, "VBD.create", session_id, vbd_args)
        return vbd_ref

    def boot_vm(
        self, proxy: xmlrpc.client.ServerProxy, session_id: str, vm_ref: str
    ) -> None:
        log.info("Booting VM ref %s on XCP-ng", vm_ref)
        self._call(proxy, "VM.start", session_id, vm_ref, False, False)
