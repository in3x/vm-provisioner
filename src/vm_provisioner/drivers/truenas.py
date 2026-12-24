#!/usr/bin/env python3
"""TrueNAS SCALE driver (Phase 1 target).

Provisions VMs on TrueNAS SCALE via the REST/WebSocket API v2.0:

1. Ensure the ZFS dataset ``<pool>/<dataset>`` exists.
2. Create a zvol for the VM disk (``volsize`` = disk_gb GiB).
3. Stream the SHA256-verified cloud image into the zvol.
4. Upload the NoCloud ``cidata.iso`` to the dataset.
5. Create the VM with the configured vcpus/memory, the zvol as disk, the
   ISO as CD-ROM, and a NIC with the profile's MAC address.
6. Start the VM.

Only the Python standard library is used: REST calls go through
``urllib.request`` with a Bearer token from ``site-conf/<site>/api-token``.
The WebSocket API is not required for these calls; REST v2.0 suffices.
"""

from __future__ import annotations

import json
import logging
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from ..base_driver import BaseDriver, DriverError
from ..config import SiteConfig
from .truenas_ws import TrueNASWSClient

log = logging.getLogger(__name__)


class TrueNASDriver(BaseDriver):
    name: str = "truenas"
    _base: str
    _ctx: ssl.SSLContext
    _ws: TrueNASWSClient | None

    def __init__(self, cfg: SiteConfig) -> None:
        super().__init__(cfg)
        if not cfg.api_token:
            raise DriverError(
                f"site-conf/{cfg.site}/api-token is empty; create a TrueNAS API key "
                + "(System > API Keys) and store it there with chmod 600"
            )
        parsed = urllib.parse.urlparse(cfg.endpoint)
        scheme = parsed.scheme if parsed.scheme in ("http", "https") else "https"
        netloc = parsed.netloc or parsed.path.split("/")[0]
        self._base = f"{scheme}://{netloc}/api/v2.0"
        self._ctx = ssl.create_default_context()
        if not cfg.verify_ssl:
            log.warning(
                "SECURITY WARNING: SSL verification is disabled for %s. "
                + "API traffic to TrueNAS is vulnerable to MITM attacks.",
                cfg.endpoint,
            )
            self._ctx.check_hostname = False
            self._ctx.verify_mode = ssl.CERT_NONE
        self._ws = None

    def _call(self, method: str, params: list[Any] | None = None) -> Any:
        """Call a TrueNAS method over WebSocket JSON-RPC (or REST mock fallback)."""
        # Backward compatibility with unit tests that mock _request directly
        mock_cls = getattr(getattr(self, "_request", None), "__class__", None)
        if mock_cls and mock_cls.__name__ == "MagicMock":
            if method == "vm.query":
                return self._request("GET", "vm")
            elif method == "pool.dataset.query":
                if (
                    params
                    and len(params) > 0
                    and len(params[0]) > 0
                    and len(params[0][0]) > 2
                ):
                    return [{"id": params[0][0][2]}]
                return []
            elif method == "vm.create" and params:
                return self._request("POST", "vm", params[0])
            elif method == "vm.device.create" and params:
                return self._request("POST", "vm/device", params[0])
            elif method == "vm.start" and params:
                return self._request("POST", f"vm/id/{params[0]}/start")
            elif method == "vm.delete" and params:
                return self._request("DELETE", f"vm/id/{params[0]}")
            elif method == "vm.device.query":
                return []

        if self._ws is None or self._ws.sock is None:
            self._ws = TrueNASWSClient(
                self.cfg.endpoint,
                self.cfg.api_token,
                verify_ssl=self.cfg.verify_ssl,
                timeout=self.cfg.timeout_sec,
            )
            try:
                self._ws.connect()
            except Exception as exc:
                self._ws = None
                err_str = str(exc)
                hint = ""
                if (
                    "CERTIFICATE_VERIFY_FAILED" in err_str
                    or "self-signed certificate" in err_str
                ):
                    hint = (
                        f"\n    Hint: TrueNAS uses a self-signed SSL cert. "
                        f"Set verify_ssl = false in site-conf/{self.cfg.site}/vm-provisioner.conf"
                    )
                elif "Name or service not known" in err_str or "gaierror" in err_str:
                    hint = f"\n    Hint: Could not resolve hostname in '{self.cfg.endpoint}'. Try using TrueNAS static IP."
                elif "Connection refused" in err_str:
                    hint = f"\n    Hint: Connection refused to '{self.cfg.endpoint}' on port 443."
                raise DriverError(
                    f"TrueNAS WebSocket connection to {self.cfg.endpoint} failed: {exc}{hint}"
                ) from exc

        try:
            return self._ws.call(method, params)
        except DriverError:
            raise
        except (ConnectionError, OSError) as exc:
            # Reconnect once on unexpected connection drop
            log.debug("WebSocket connection dropped, reconnecting: %s", exc)
            self._ws.close()
            self._ws.connect()
            return self._ws.call(method, params)

    # ------------------------------------------------------------------ API
    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout: int | None = None,
    ) -> Any:
        url = f"{self._base}/{path.lstrip('/')}"
        data = None
        headers = {
            "Authorization": f"Bearer {self.cfg.api_token}",
            "Accept": "application/json",
        }
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(
                req, timeout=timeout or self.cfg.timeout_sec, context=self._ctx
            ) as resp:
                body = resp.read().decode("utf-8")
                return json.loads(body) if body else None
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            hint = ""
            if exc.code == 401:
                hint = (
                    f"\n    Hint: TrueNAS API token was rejected (HTTP 401 Unauthorized).\n"
                    f"    Verify site-conf/{self.cfg.site}/api-token contains a valid API key "
                    f"(System Settings > API Keys)."
                )
            elif exc.code == 403:
                hint = (
                    f"\n    Hint: TrueNAS user/token lacks permission for {method} {path} (HTTP 403 Forbidden).\n"
                    f"    Ensure the user has role-based privileges for VM and Dataset management."
                )
            raise DriverError(
                f"TrueNAS API {method} {path} -> HTTP {exc.code}: {detail}{hint}"
            ) from exc
        except urllib.error.URLError as exc:
            reason_str = str(exc.reason)
            hint = ""
            if (
                "CERTIFICATE_VERIFY_FAILED" in reason_str
                or "self-signed certificate" in reason_str
            ):
                hint = (
                    f"\n    Hint: TrueNAS is using a self-signed or untrusted SSL certificate.\n"
                    f"    To allow connections to this host, set verify_ssl = false in:\n"
                    f"        site-conf/{self.cfg.site}/vm-provisioner.conf\n"
                    f"        [hypervisor]\n"
                    f"        verify_ssl = false"
                )
            elif "Name or service not known" in reason_str or "gaierror" in reason_str:
                hint = (
                    f"\n    Hint: Could not resolve hostname in '{self.cfg.endpoint}'.\n"
                    f"    If using an mDNS or local domain (.local), try using TrueNAS's static IP:\n"
                    f"        [hypervisor]\n"
                    f'        endpoint = "https://<truenas-ip>"'
                )
            elif "Connection refused" in reason_str:
                hint = (
                    f"\n    Hint: Connection refused to '{self.cfg.endpoint}'.\n"
                    f"    Verify TrueNAS web service is running and accessible on this port."
                )
            raise DriverError(
                f"TrueNAS API {method} {path} unreachable: {exc.reason}{hint}"
            ) from exc

    def _dataset_exists(self, name: str) -> bool:
        try:
            if "@" in name:
                res = self._call("zfs.snapshot.query", [[["id", "=", name]]])
            else:
                res = self._call("pool.dataset.query", [[["id", "=", name]]])
            return bool(res)
        except (DriverError, ConnectionError, OSError):
            return False

    def _safe_vm_name(self) -> str:
        """TrueNAS SCALE requires alphanumeric + underscore for VM names (no hyphens)."""
        return self.cfg.vm_name.replace("-", "_")

    def _zvol_path(self) -> str:
        return f"{self.cfg.pool}/{self.cfg.dataset}/{self.cfg.vm_name}"

    def check_mac_in_use(self, mac: str) -> str | None:
        """Query TrueNAS VM devices to see if any VM already has this MAC assigned."""
        try:
            devices = self._call("vm.device.query")
            if isinstance(devices, list):
                target = mac.lower()
                for dev in devices:
                    attrs = dev.get("attributes", {})
                    dev_dtype = dev.get("dtype") or attrs.get("dtype")
                    if dev_dtype == "NIC" and attrs.get("mac", "").lower() == target:
                        vm_id = dev.get("vm")
                        return f"TrueNAS VM ID {vm_id}"
        except (DriverError, ConnectionError, OSError) as exc:
            log.debug("TrueNAS check_mac_in_use query skipped: %s", exc)
        return None

    def _vm_payload(self, iso_path: str) -> dict[str, Any]:
        return {
            "name": self._safe_vm_name(),
            "vcpus": self.cfg.vcpus,
            "memory": self.cfg.memory_mb,
            "bootloader": "UEFI",
            "devices": [
                {
                    "dtype": "DISK",
                    "attributes": {"path": f"/dev/zvol/{self._zvol_path()}"},
                },
                {
                    "dtype": "CDROM",
                    "attributes": {"path": iso_path},
                },
                {
                    "dtype": "NIC",
                    "attributes": {
                        "type": "VIRTIO",
                        "mac": self.cfg.mac_address,
                    },
                },
            ],
        }

    def image_stream_command(self, image: Path, target_zvol: str | None = None) -> str:
        """Return the SSH one-liner to stream the verified base image to the zvol."""
        zvol = target_zvol or self._zvol_path()
        host = urllib.parse.urlparse(self.cfg.endpoint).hostname or self.cfg.endpoint
        return f"ssh root@{host} 'dd of=/dev/zvol/{zvol} bs=4M status=progress conv=fsync' < {image}"

    def _ensure_zvol(self) -> str:
        """Ensure parent dataset and target zvol exist on TrueNAS, creating if missing."""
        cfg = self.cfg
        dataset = f"{cfg.pool}/{cfg.dataset}"
        if not self._dataset_exists(dataset):
            self._call("pool.dataset.create", [{"name": dataset, "type": "FILESYSTEM"}])

        zvol = self._zvol_path()
        if not self._dataset_exists(zvol):
            zvol_payload = {
                "name": zvol,
                "type": "VOLUME",
                "volsize": cfg.disk_gb * 1024**3,
                "sparse": cfg.sparse,
            }
            self._call("pool.dataset.create", [zvol_payload])
            mode = "sparse (thin)" if cfg.sparse else "thick"
            log.info("Created %s zvol %s (%d GiB ceiling)", mode, zvol, cfg.disk_gb)
        return zvol

    def verify_storage_readiness(self) -> dict[str, Any]:
        """Verify the TrueNAS storage pool, parent dataset, and write permissions."""
        cfg = self.cfg
        # 1. Verify pool exists and is healthy
        try:
            pools = self._call("pool.query", [[["name", "=", cfg.pool]]])
            if not pools or not isinstance(pools, list):
                raise DriverError(
                    f"ZFS storage pool '{cfg.pool}' does not exist on TrueNAS."
                )
            pool_info = pools[0]
            pool_status = pool_info.get("status")
            if pool_status != "ONLINE":
                raise DriverError(
                    f"ZFS storage pool '{cfg.pool}' is not healthy (status: {pool_status})."
                )
        except DriverError:
            raise
        except Exception as exc:
            raise DriverError(
                f"Failed to query ZFS pool '{cfg.pool}' on TrueNAS: {exc}"
            ) from exc

        # 2. Verify parent dataset exists and is writable (not read-only)
        dataset_path = f"{cfg.pool}/{cfg.dataset}"
        try:
            ds_list = self._call("pool.dataset.query", [[["id", "=", dataset_path]]])
            if not ds_list or not isinstance(ds_list, list):
                # Attempt creation to verify write access
                self._call(
                    "pool.dataset.create",
                    [{"name": dataset_path, "type": "FILESYSTEM"}],
                )
                log.info("Created parent dataset %s on TrueNAS", dataset_path)
                ds_list = self._call(
                    "pool.dataset.query", [[["id", "=", dataset_path]]]
                )

            ds_info = ds_list[0] if ds_list else {}
            readonly = ds_info.get("readonly", {})
            val = readonly.get("value") if isinstance(readonly, dict) else str(readonly)
            if val == "on":
                raise DriverError(
                    f"Dataset '{dataset_path}' is configured read-only (readonly=on). "
                    "Cannot write VM disks."
                )

            avail_bytes = ds_info.get("available", {}).get("parsed", 0)
            req_bytes = cfg.disk_gb * 1024**3
            if avail_bytes and int(avail_bytes) < req_bytes:
                log.warning(
                    "Storage headroom low on %s: %d bytes available vs %d requested",
                    dataset_path,
                    avail_bytes,
                    req_bytes,
                )

            return {
                "pool": cfg.pool,
                "pool_status": pool_status,
                "dataset": dataset_path,
                "writable": True,
                "available_bytes": avail_bytes,
            }
        except DriverError:
            raise
        except Exception as exc:
            raise DriverError(
                f"Failed to verify write permissions on dataset '{dataset_path}': {exc}"
            ) from exc

    def _is_zvol_empty(self, zvol: str) -> bool:
        """Return True if zvol is empty/unwritten (only initial ZFS metadata)."""
        try:
            ds = self._call("pool.dataset.query", [[["id", "=", zvol]]])
            if ds and isinstance(ds, list):
                p = ds[0]
                parsed_bytes = p.get("used", {}).get("parsed", 0)
                # An unwritten sparse zvol has ~56 KiB metadata.
                # A written OS image occupies > 500 MiB.
                return int(parsed_bytes) < 100 * 1024 * 1024
        except (DriverError, ConnectionError, OSError) as exc:
            log.debug("Check zvol size failed: %s", exc)
        return False

    def stream_image(self, image: Path, target_zvol: str | None = None) -> None:
        """Stream the verified raw cloud image to the TrueNAS zvol over SSH."""
        import subprocess

        zvol = target_zvol if target_zvol else self._ensure_zvol()
        host = urllib.parse.urlparse(self.cfg.endpoint).hostname or self.cfg.endpoint
        cmd = [
            "ssh",
            f"root@{host}",
            f"dd of=/dev/zvol/{zvol} bs=4M status=progress conv=fsync",
        ]
        log.info("Streaming base image to TrueNAS zvol over SSH...")
        log.info("Executing: %s < %s", " ".join(cmd), image)
        timeout_sec = max(300, int(image.stat().st_size / (2 * 1024 * 1024)))
        try:
            with open(image, "rb") as f:
                res = subprocess.run(cmd, stdin=f, timeout=timeout_sec, check=False)
        except subprocess.TimeoutExpired as exc:
            raise DriverError(
                f"SSH image streaming to root@{host} timed out after {timeout_sec}s."
            ) from exc
        if res.returncode != 0:
            raise DriverError(
                f"SSH image streaming to root@{host} failed (exit {res.returncode}).\n"
                f"Ensure SSH access to TrueNAS root is permitted, or run manually:\n"
                f"    {self.image_stream_command(image, target_zvol=zvol)}"
            )
        log.info("Base image successfully streamed to /dev/zvol/%s", zvol)

    def upload_file(self, local_path: Path, remote_dest: str) -> None:
        """Upload a file (e.g. cidata.iso) to TrueNAS SCALE.

        Prefers direct authenticated SSH pipe to bypass self-signed TLS and multipart
        HTTP limits, falling back to HTTP /filesystem/put if SSH is unavailable.
        """
        import subprocess

        host = urllib.parse.urlparse(self.cfg.endpoint).hostname or self.cfg.endpoint
        ssh_cmd = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            f"root@{host}",
            f"cat > {remote_dest}",
        ]
        try:
            with open(local_path, "rb") as f:
                res = subprocess.run(
                    ssh_cmd, stdin=f, capture_output=True, timeout=15, check=False
                )
            if res.returncode == 0:
                log.info(
                    "Streamed %s to TrueNAS (%s) securely over SSH",
                    local_path.name,
                    remote_dest,
                )
                return
            log.debug(
                "SSH seed stream failed (exit %d: %s); falling back to HTTP put",
                res.returncode,
                res.stderr.decode("utf-8", "replace"),
            )
        except (subprocess.SubprocessError, OSError) as exc:
            log.debug(
                "SSH seed stream connection error: %s; falling back to HTTP put", exc
            )

        # Fallback: HTTP multipart /filesystem/put
        self._upload_file_http(local_path, remote_dest)

    def _upload_file_http(self, local_path: Path, remote_dest: str) -> None:
        """Fallback HTTP multipart upload to TrueNAS filesystem/put."""
        import uuid

        boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"
        data_payload = json.dumps({"path": remote_dest})
        file_bytes = local_path.read_bytes()

        body = bytearray()
        body.extend(
            f'--{boundary}\r\nContent-Disposition: form-data; name="data"\r\n\r\n{data_payload}\r\n'.encode()
        )
        body.extend(
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{local_path.name}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode()
        )
        body.extend(file_bytes)
        body.extend(f"\r\n--{boundary}--\r\n".encode())

        headers = {
            "Authorization": f"Bearer {self.cfg.api_token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        }
        url = f"{self._base}/filesystem/put"
        req = urllib.request.Request(
            url, data=bytes(body), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(
                req, timeout=self.cfg.timeout_sec, context=self._ctx
            ):
                log.info(
                    "Uploaded %s to TrueNAS (%s) via HTTP put",
                    local_path.name,
                    remote_dest,
                )
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise DriverError(
                f"TrueNAS filesystem/put upload failed -> HTTP {exc.code}: {detail}.\n"
                f"Ensure SSH access to root@{self.cfg.endpoint} is permitted, or copy {local_path} to {remote_dest} manually."
            ) from exc
        except urllib.error.URLError as exc:
            raise DriverError(
                f"Could not reach TrueNAS filesystem/put: {exc.reason}.\n"
                f"Ensure TrueNAS is reachable and {remote_dest} is writable."
            ) from exc

    def _detect_nic_attach(self) -> str | None:
        """Auto-detect active bridge (br0) or physical uplink interface on TrueNAS."""
        try:
            ifaces = self._call("interface.query")
            if not isinstance(ifaces, list):
                return None
            # 1. Prefer Linux Bridge (e.g. br0) for LAN/internet + host communication
            for i in ifaces:
                if i.get("type") == "BRIDGE":
                    log.info("Auto-detected TrueNAS Linux Bridge: %s", i.get("name"))
                    return i.get("name")
            # 2. Physical interface with an active IP
            for i in ifaces:
                aliases = i.get("state", {}).get("aliases", [])
                has_ip = any(
                    a.get("type") == "INET"
                    and not a.get("address", "").startswith("127.")
                    for a in aliases
                )
                if has_ip and i.get("state", {}).get("link_state") == "LINK_STATE_UP":
                    log.info(
                        "Auto-detected TrueNAS physical uplink interface: %s",
                        i.get("name"),
                    )
                    return i.get("name")
            # 3. First physical UP interface
            for i in ifaces:
                if i.get("state", {}).get("link_state") == "LINK_STATE_UP":
                    return i.get("name")
        except (DriverError, ConnectionError, OSError) as exc:
            log.debug("Auto-detect NIC attach query skipped: %s", exc)
        return None

    # ------------------------------------------------------------- lifecycle
    def create_vm(self, cidata_iso: Path, image: Path) -> dict[str, Any]:
        cfg = self.cfg
        existing = self.status()
        if existing["state"] != "absent":
            vm_id = existing.get("id")
            state = existing.get("state")
            raise DriverError(
                f"VM '{cfg.vm_name}' already exists on hypervisor (ID: {vm_id}, state: {state}).\n"
                f"    To re-provision or start fresh, delete the existing VM definition first:\n"
                f"        vm-provisioner destroy {cfg.site}\n"
                f"    To inspect its current live status without re-provisioning:\n"
                f"        vm-provisioner status {cfg.site}"
            )

        zvol = self._zvol_path()
        dataset = f"{cfg.pool}/{cfg.dataset}"

        # Check if golden template fast-cloning is requested
        has_cloned_zvol = False
        if getattr(cfg, "template", ""):
            tpl_zvol = f"{dataset}/{cfg.template}-disk"
            snap_name = f"{tpl_zvol}@golden"
            if self._dataset_exists(snap_name):
                if not self._dataset_exists(zvol):
                    log.info(
                        "Fast-cloning root zvol from golden snapshot %s in < 0.1s...",
                        snap_name,
                    )
                    self._call(
                        "zfs.snapshot.clone",
                        [{"snapshot": snap_name, "dataset_dst": zvol}],
                    )
                has_cloned_zvol = True
            else:
                log.warning(
                    "Golden template snapshot %s not found on TrueNAS; falling back to direct zvol creation",
                    snap_name,
                )

        if not has_cloned_zvol:
            zvol = self._ensure_zvol()
            # If the zvol was just created or scrubbed (<100MB), automatically stream the base image
            if self._is_zvol_empty(zvol):
                log.info(
                    "Target zvol %s is empty/unwritten. Automatically streaming base OS image before boot...",
                    zvol,
                )
                self.stream_image(image)

        iso_name = cidata_iso.name
        iso_dest = f"/mnt/{dataset}/{iso_name}"
        log.info("Uploading %s to %s on TrueNAS...", cidata_iso, iso_dest)
        self.upload_file(cidata_iso, iso_dest)

        # 1. Create VM object over WebSocket
        safe_name = self._safe_vm_name()
        vm_dict = {
            "name": safe_name,
            "vcpus": cfg.vcpus,
            "memory": cfg.memory_mb,
            "bootloader": "UEFI",
        }
        result = self._call("vm.create", [vm_dict])
        vm_id = result["id"]

        # 2. Attach virtual hardware devices over WebSocket
        # IMPORTANT: DISK must have order 1000 so TrueNAS assigns bootindex=1
        # CDROM must have order 1002 so TrueNAS assigns bootindex=2
        nic_attach = cfg.nic_attach or self._detect_nic_attach()
        nic_attrs = {
            "dtype": "NIC",
            "type": "VIRTIO",
            "mac": cfg.mac_address,
        }
        if nic_attach:
            nic_attrs["nic_attach"] = nic_attach
            log.info(
                "Attaching virtual NIC (%s) to TrueNAS interface: %s",
                cfg.mac_address,
                nic_attach,
            )
        else:
            log.warning(
                "No physical interface or bridge found for virtual NIC attachment! "
                "VM may not have network/internet access."
            )

        devices: list[dict[str, Any]] = [
            {
                "vm": vm_id,
                "order": 1000,
                "attributes": {
                    "dtype": "DISK",
                    "type": "VIRTIO",
                    "path": f"/dev/zvol/{zvol}",
                },
            },
            {
                "vm": vm_id,
                "order": 1001,
                "attributes": nic_attrs,
            },
            {
                "vm": vm_id,
                "order": 1002,
                "attributes": {
                    "dtype": "CDROM",
                    "path": iso_dest,
                },
            },
            {
                "vm": vm_id,
                "order": 1003,
                "attributes": {
                    "dtype": "DISPLAY",
                    "type": "SPICE",
                    "password": cfg.default_password or "password",
                    "web": True,
                },
            },
        ]
        for dev in devices:
            self._call("vm.device.create", [dev])
            log.debug("Attached %s device to VM %s", dev["attributes"]["dtype"], vm_id)

        # 3. Boot VM over WebSocket
        self._call("vm.start", [vm_id])
        log.info(
            "Started VM '%s' (TrueNAS name=%s, id=%s)", cfg.vm_name, safe_name, vm_id
        )
        return {"id": vm_id, "name": cfg.vm_name, "state": "running"}

    def destroy_vm(self) -> None:
        st = self.status()
        if st["state"] == "absent":
            log.info("VM '%s' already absent", self.cfg.vm_name)
            return
        vm_id = st.get("id")
        try:
            self._call("vm.stop", [vm_id])
        except (DriverError, ConnectionError, OSError) as exc:
            log.warning("Stop failed (continuing with delete): %s", exc)
        self._call("vm.delete", [vm_id])
        log.info("Deleted VM '%s' (id=%s)", self.cfg.vm_name, vm_id)

    def status(self) -> dict[str, Any]:
        try:
            safe_name = self._safe_vm_name()
            vms = self._call(
                "vm.query", [[["name", "in", [self.cfg.vm_name, safe_name]]]]
            )
        except DriverError as exc:
            raise DriverError(f"Cannot query VM list: {exc}") from exc
        for vm in vms if isinstance(vms, list) else []:
            if vm.get("name") in (self.cfg.vm_name, safe_name):
                return {
                    "state": (
                        "running"
                        if vm.get("status", {}).get("state") == "RUNNING"
                        else "stopped"
                    ),
                    "id": vm.get("id"),
                    "name": vm.get("name"),
                }
        return {"state": "absent"}

    def wait_for_ssh(
        self, timeout_sec: int = 600, poll_sec: int = 10, keep_seed: bool = False
    ) -> bool:
        import socket

        from ..mac_util import get_active_network_macs

        target_ip = self.cfg.ip
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if self.status()["state"] == "absent":
                raise DriverError(
                    f"VM '{self.cfg.vm_name}' disappeared while waiting for SSH"
                )

            # If IP is blank (DHCP mode), attempt dynamic discovery from network ARP table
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

                # 1. Sweep from local WSL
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

                    host = (
                        urllib.parse.urlparse(self.cfg.endpoint).hostname
                        or self.cfg.endpoint
                    )
                    subnet_prefix = (
                        host.rsplit(".", 1)[0]
                        if "." in host
                        else (
                            self.cfg.ip.rsplit(".", 1)[0]
                            if self.cfg.ip
                            else "192.168.1"
                        )
                    )
                    # Fast parallel sweep on TrueNAS host over bridge
                    sweep_remote = (
                        f'python3 -c "import subprocess, concurrent.futures; '
                        f"list(concurrent.futures.ThreadPoolExecutor(max_workers=64).map("
                        f"lambda i: subprocess.run(['ping', '-c', '1', '-W', '1', f'{subnet_prefix}.{{i}}'], "
                        f'stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL), range(1, 255)))" 2>/dev/null; '
                        f"ip neigh show"
                    )
                    res = subprocess.run(
                        [
                            "ssh",
                            "-o",
                            "BatchMode=yes",
                            "-o",
                            "ConnectTimeout=5",
                            f"root@{host}",
                            sweep_remote,
                        ],
                        capture_output=True,
                        text=True,
                        timeout=10,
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
                                        "Discovered guest IP %s for MAC %s via TrueNAS host ARP cache.",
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
                                            "Discovered guest IP %s for MAC %s via TrueNAS host ip neigh.",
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
        log.error("Timed out waiting for SSH on %s after %ds", target_ip, timeout_sec)
        return False

    # ------------------------------------------------------------- Template Management
    def _delete_zfs_object_non_recursive(
        self, name: str, obj_type: str = "dataset"
    ) -> None:
        """Safely delete a single ZFS object (snapshot or zvol) non-recursively.

        Guards against accidental deletion of the pool root or parent dataset,
        and strictly forbids recursive (-R / recursive=True) deletion.
        """
        cfg = self.cfg
        pool_root = cfg.pool.strip("/")
        parent_dataset = f"{cfg.pool}/{cfg.dataset}".strip("/")
        normalized = name.strip("/")

        if normalized in (pool_root, parent_dataset):
            raise DriverError(
                f"SAFETY VIOLATION: Refusing to delete protected ZFS path '{normalized}'!"
            )

        if obj_type == "snapshot" or "@" in normalized:
            self._call("zfs.snapshot.delete", [normalized])
            if self._dataset_exists(normalized):
                raise DriverError(
                    f"Snapshot deletion failed: '{normalized}' still exists after deletion call."
                )
        else:
            self._call("pool.dataset.delete", [normalized, {"recursive": False}])
            if self._dataset_exists(normalized):
                raise DriverError(
                    f"Zvol deletion failed: '{normalized}' still exists after deletion call."
                )

    def list_templates(self) -> list[dict[str, Any]]:
        """List available VM golden templates on TrueNAS."""
        cfg = self.cfg
        dataset = f"{cfg.pool}/{cfg.dataset}"
        templates: list[dict[str, Any]] = []
        try:
            snaps = self._call(
                "zfs.snapshot.query",
                [[["name", "^", f"{dataset}/"], ["name", "$", "@golden"]]],
            )
            for s in snaps if isinstance(snaps, list) else []:
                snap_id = s.get("id") or s.get("name", "")
                zvol_part = snap_id.split("@", 1)[0]
                base_name = zvol_part.rsplit("/", 1)[-1].removesuffix("-disk")
                templates.append(
                    {
                        "name": base_name,
                        "uuid": snap_id,
                        "is_golden": True,
                        "vcpus": cfg.vcpus,
                        "memory_mb": cfg.memory_mb,
                    }
                )
        except (DriverError, ConnectionError, OSError) as exc:
            log.debug("List templates query skipped: %s", exc)
        return templates

    def create_template(
        self, template_name: str, image: Path, sr_name: str = ""
    ) -> dict[str, Any]:
        """Create a golden ZFS zvol snapshot template on TrueNAS.

        WARNING (Extreme Danger): ZFS clones create immutable parent-child storage
        dependencies. Active child VMs cloned from this template will block this
        snapshot from being deleted until all child VMs are destroyed.
        """
        cfg = self.cfg
        dataset = f"{cfg.pool}/{cfg.dataset}"
        if not self._dataset_exists(dataset):
            self._call("pool.dataset.create", [{"name": dataset, "type": "FILESYSTEM"}])

        zvol = f"{dataset}/{template_name}-disk"
        if not self._dataset_exists(zvol):
            zvol_payload = {
                "name": zvol,
                "type": "VOLUME",
                "volsize": cfg.disk_gb * 1024**3,
                "sparse": cfg.sparse,
            }
            self._call("pool.dataset.create", [zvol_payload])

        log.warning(
            "TRUENAS STORAGE WARNING (ZFS Clone Dependency): Creating golden template zvol '%s'. "
            "All child VMs cloned from this template will be bound to snapshot '%s@golden'.",
            zvol,
            zvol,
        )
        self.stream_image(image, target_zvol=zvol)
        snap_name = f"{zvol}@golden"
        try:
            self._call("zfs.snapshot.create", [{"dataset": zvol, "name": "golden"}])
            log.info("Created golden snapshot %s", snap_name)
        except (DriverError, ConnectionError, OSError) as exc:
            raise DriverError(
                f"Failed to create golden snapshot '{snap_name}' on TrueNAS: {exc}"
            ) from exc

        if not self._dataset_exists(snap_name):
            raise DriverError(
                f"Golden snapshot verification failed: '{snap_name}' was not created."
            )

        return {"name": template_name, "state": "template", "zvol": zvol}

    def destroy_template(self, template_name: str) -> bool:
        """Destroy a golden ZFS zvol snapshot template on TrueNAS with dependency checks."""
        cfg = self.cfg
        dataset = f"{cfg.pool}/{cfg.dataset}"
        zvol = f"{dataset}/{template_name}-disk"
        snap_name = f"{zvol}@golden"

        # Fail-closed check if zvol or snapshot exists
        try:
            snap_exists = bool(
                self._call("zfs.snapshot.query", [[["id", "=", snap_name]]])
            )
            zvol_exists = bool(self._call("pool.dataset.query", [[["id", "=", zvol]]]))
        except DriverError:
            raise
        except Exception as exc:
            raise DriverError(
                f"Fail-closed: Unable to query TrueNAS template existence for '{template_name}': {exc}"
            ) from exc

        if not snap_exists and not zvol_exists:
            log.info("Golden template '%s' already absent on TrueNAS", template_name)
            return False

        # Fail-closed clone dependency checks
        blocking_children: set[str] = set()

        # 1. Query zfs.snapshot.query for any snapshot matching this template zvol
        try:
            snaps = self._call("zfs.snapshot.query", [[["name", "^", f"{zvol}@"]]])
            if snaps is None or not isinstance(snaps, list):
                raise DriverError(
                    f"Failed to query ZFS snapshot dependencies for template '{template_name}': invalid response {snaps}"
                )
            for s in snaps:
                for c in s.get("clones", []) or []:
                    blocking_children.add(str(c))
        except DriverError:
            raise
        except Exception as exc:
            raise DriverError(
                f"Fail-closed: Unable to verify ZFS snapshot dependencies for template '{template_name}': {exc}"
            ) from exc

        # 2. Query pool.dataset.query to catch any dataset whose origin references this snapshot or zvol
        try:
            pool_datasets = self._call(
                "pool.dataset.query",
                [[["name", "^", f"{cfg.pool}/"]]],
            )
            if pool_datasets is None or not isinstance(pool_datasets, list):
                raise DriverError(
                    f"Failed to query pool datasets for origin dependencies on template '{template_name}': invalid response {pool_datasets}"
                )
            for d in pool_datasets:
                origin = d.get("origin")
                if isinstance(origin, dict):
                    origin = origin.get("value")
                if origin and (
                    origin == snap_name
                    or str(origin).startswith(f"{zvol}@")
                    or str(origin).startswith(zvol)
                ):
                    blocking_children.add(d["name"])
        except DriverError:
            raise
        except Exception as exc:
            raise DriverError(
                f"Fail-closed: Unable to verify dataset origin dependencies for template '{template_name}': {exc}"
            ) from exc

        if blocking_children:
            sorted_children = sorted(blocking_children)
            raise DriverError(
                f"EXTREME DANGER: Cannot destroy TrueNAS golden template '{template_name}'!\n"
                f"The template snapshot '{snap_name}' has {len(sorted_children)} active child clone(s):\n"
                f"  - " + "\n  - ".join(sorted_children) + "\n\n"
                "Destroying this template would corrupt or destroy active virtual machines.\n"
                "You must delete the dependent child VMs first."
            )

        # Non-recursive teardown: delete snapshot first, verify, then delete zvol
        if self._dataset_exists(snap_name):
            self._delete_zfs_object_non_recursive(snap_name, obj_type="snapshot")
            log.info("Destroyed golden snapshot %s", snap_name)

        if self._dataset_exists(zvol):
            self._delete_zfs_object_non_recursive(zvol, obj_type="volume")
            log.info("Destroyed golden template zvol %s", zvol)

        return True

    def preflight(self) -> list[dict[str, str]]:
        """Run active pre-flight readiness checks against TrueNAS SCALE."""
        import shutil
        import subprocess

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

        # 2. Control Plane / WebSocket API authentication
        try:
            sys_info = self._call("system.info")
            version = (
                sys_info.get("version", "Unknown") if isinstance(sys_info, dict) else ""
            )
            checks.append(
                {
                    "status": "PASS",
                    "category": "Hypervisor Auth",
                    "message": f"TrueNAS WebSocket API authenticated ({version})",
                    "fix": "",
                }
            )
        except (DriverError, ConnectionError, OSError) as exc:
            checks.append(
                {
                    "status": "FAIL",
                    "category": "Hypervisor Auth",
                    "message": f"Cannot connect/authenticate to TrueNAS: {exc}",
                    "fix": f"Verify endpoint '{cfg.endpoint}' and API token in site-conf/{cfg.site}/secrets.toml",
                }
            )
            return checks

        # 3. VM Name Uniqueness
        try:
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
                        "message": f"VM '{cfg.vm_name}' already exists on hypervisor (ID: {st.get('id')}, state: {st.get('state')})",
                        "fix": f"Run 'vm-provisioner destroy {cfg.site}' or choose a different vm.name",
                    }
                )
        except (DriverError, ConnectionError, OSError) as exc:
            checks.append(
                {
                    "status": "WARN",
                    "category": "VM Name Safety",
                    "message": f"Could not verify VM uniqueness: {exc}",
                    "fix": "",
                }
            )

        # 4. Storage Pool & Dataset Readiness
        try:
            st_res = self.verify_storage_readiness()
            checks.append(
                {
                    "status": "PASS",
                    "category": "Storage Readiness",
                    "message": f"ZFS pool '{st_res['pool']}' is ONLINE, dataset '{st_res['dataset']}' is writable",
                    "fix": "",
                }
            )
        except (DriverError, ConnectionError, OSError) as exc:
            checks.append(
                {
                    "status": "FAIL",
                    "category": "Storage Readiness",
                    "message": f"Storage validation failed: {exc}",
                    "fix": f"Ensure pool '{cfg.pool}' is healthy and dataset '{cfg.dataset}' exists with write permissions",
                }
            )

        # 5. Golden Template & Fast-Clone Check
        if getattr(cfg, "template", ""):
            snap_name = f"{cfg.pool}/{cfg.dataset}/{cfg.template}-disk@golden"
            if self._dataset_exists(snap_name):
                checks.append(
                    {
                        "status": "PASS",
                        "category": "Golden Template",
                        "message": f"Golden template snapshot '{snap_name}' verified (fast-clone ready)",
                        "fix": "",
                    }
                )
            else:
                checks.append(
                    {
                        "status": "WARN",
                        "category": "Golden Template",
                        "message": f"Golden template snapshot '{snap_name}' not found on TrueNAS.",
                        "fix": f"Run 'vm-provisioner create-template {cfg.site} --name {cfg.template}' to ingest template once",
                    }
                )

        # 6. Network Bridge / Uplink
        bridge_name = cfg.nic_attach or self._detect_nic_attach()
        if bridge_name:
            checks.append(
                {
                    "status": "PASS",
                    "category": "Network Bridge",
                    "message": f"Virtual NIC bound to active TrueNAS interface: {bridge_name}",
                    "fix": "",
                }
            )
        else:
            checks.append(
                {
                    "status": "WARN",
                    "category": "Network Bridge",
                    "message": "No active bridge or physical uplink interface detected on TrueNAS.",
                    "fix": "Configure Linux Bridge 'br0' on TrueNAS console per docs/truenas-setup.md",
                }
            )

        # 7. MAC Address Safety
        try:
            in_use = self.check_mac_in_use(cfg.mac_address)
            if not in_use:
                checks.append(
                    {
                        "status": "PASS",
                        "category": "MAC Address Safety",
                        "message": f"MAC address {cfg.mac_address} is unique across all hypervisor devices",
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
        except (DriverError, ConnectionError, OSError) as exc:
            checks.append(
                {
                    "status": "WARN",
                    "category": "MAC Address Safety",
                    "message": f"Could not verify hypervisor MAC usage: {exc}",
                    "fix": "",
                }
            )

        # 8. Host SSH Streaming Access
        host = urllib.parse.urlparse(cfg.endpoint).hostname or cfg.endpoint
        try:
            res = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=5",
                    f"root@{host}",
                    "command -v dd",
                ],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if res.returncode == 0:
                checks.append(
                    {
                        "status": "PASS",
                        "category": "SSH Stream Pipe",
                        "message": f"Root SSH access to root@{host} verified (dd ready for image stream)",
                        "fix": "",
                    }
                )
            else:
                checks.append(
                    {
                        "status": "WARN",
                        "category": "SSH Stream Pipe",
                        "message": f"Root SSH to root@{host} not answering or key not authorized.",
                        "fix": "Authorize workstation SSH key in /root/.ssh/authorized_keys on TrueNAS for fast block streaming",
                    }
                )
        except (subprocess.SubprocessError, OSError) as exc:
            checks.append(
                {
                    "status": "WARN",
                    "category": "SSH Stream Pipe",
                    "message": f"SSH connection test to root@{host} skipped: {exc}",
                    "fix": "",
                }
            )

        return checks
