#!/usr/bin/env python3
"""TrueNAS SCALE storage backend client.

Manages dedicated ZFS datasets and NFSv4 exports via TrueNAS REST API v2.0:
- Creates dedicated per-VM dataset (<parent_dataset>/<vm.name>) via POST /api/v2.0/pool/dataset
- Sets inherit_encryption=False and encryption=config.storage.encrypt (plaintext by default)
- Creates/ensures NFSv4 (sec=sys) export via POST /api/v2.0/sharing/nfs
"""

from __future__ import annotations

import json
import logging
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

log = logging.getLogger(__name__)


class TrueNASStorageError(RuntimeError):
    """Raised when TrueNAS storage operations fail."""


class TrueNASStorageClient:
    """Manages TrueNAS SCALE ZFS datasets and NFS sharing."""

    def __init__(
        self,
        endpoint: str,
        api_token: str,
        verify_ssl: bool = True,
        timeout: int = 30,
    ) -> None:
        if not api_token:
            raise TrueNASStorageError("TrueNAS API token is required.")
        parsed = urllib.parse.urlparse(endpoint)
        scheme = parsed.scheme if parsed.scheme in ("http", "https") else "https"
        netloc = parsed.netloc or parsed.path.split("/")[0]
        self.base_url = f"{scheme}://{netloc}/api/v2.0"
        self.api_token = api_token.strip()
        self.timeout = timeout
        self.ctx = ssl.create_default_context()
        if not verify_ssl:
            self.ctx.check_hostname = False
            self.ctx.verify_mode = ssl.CERT_NONE

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {self.api_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(
                req, context=self.ctx, timeout=self.timeout
            ) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", "replace")
            raise TrueNASStorageError(
                f"TrueNAS API error: {method} {path} returned HTTP {exc.code}: {err_body}"
            ) from exc
        except urllib.error.URLError as exc:
            raise TrueNASStorageError(
                f"Failed to connect to TrueNAS at {url}: {exc.reason}"
            ) from exc

    def dataset_path(self, parent_dataset: str, vm_name: str) -> str:
        return f"{parent_dataset.strip('/')}/{vm_name.strip('/')}"

    def dataset_exists(self, dataset: str) -> bool:
        quoted = urllib.parse.quote(dataset.strip("/"), safe="")
        try:
            res = self._request("GET", f"pool/dataset/id/{quoted}")
            return bool(res and isinstance(res, dict) and res.get("id"))
        except TrueNASStorageError as exc:
            if "HTTP 404" in str(exc) or "not found" in str(exc).lower():
                return False
            raise

    def create_dataset(
        self,
        parent_dataset: str,
        vm_name: str,
        encrypt: bool = False,
    ) -> dict[str, Any]:
        full_path = self.dataset_path(parent_dataset, vm_name)
        payload = {
            "name": full_path,
            "inherit_encryption": False,
            "encryption": bool(encrypt),
        }
        log.info("Creating TrueNAS dataset '%s' (encrypt=%s)", full_path, encrypt)
        return self._request("POST", "pool/dataset", payload)

    def ensure_dataset(
        self,
        parent_dataset: str,
        vm_name: str,
        encrypt: bool = False,
    ) -> dict[str, Any]:
        full_path = self.dataset_path(parent_dataset, vm_name)
        if self.dataset_exists(full_path):
            quoted = urllib.parse.quote(full_path, safe="")
            return self._request("GET", f"pool/dataset/id/{quoted}")
        return self.create_dataset(parent_dataset, vm_name, encrypt=encrypt)

    def list_nfs_exports(self) -> list[dict[str, Any]]:
        res = self._request("GET", "sharing/nfs")
        return res if isinstance(res, list) else []

    def nfs_export_exists(self, export_path: str) -> dict[str, Any] | None:
        normalized = export_path.rstrip("/")
        for export in self.list_nfs_exports():
            paths = [p.rstrip("/") for p in export.get("paths", [])]
            if normalized in paths:
                return export
        return None

    def create_nfs_export(
        self,
        dataset_path: str,
        sec: str = "sys",
        comment: str = "",
    ) -> dict[str, Any]:
        full_mnt = (
            dataset_path
            if dataset_path.startswith("/mnt/")
            else f"/mnt/{dataset_path.strip('/')}"
        )
        sec_upper = sec.upper() if sec else "SYS"
        payload = {
            "paths": [full_mnt],
            "security": [sec_upper],
            "comment": comment or f"vm-provisioner export for {dataset_path}",
        }
        log.info("Creating NFS export for '%s' (security=%s)", full_mnt, sec_upper)
        return self._request("POST", "sharing/nfs", payload)

    def ensure_nfs_export(
        self,
        parent_dataset: str,
        vm_name: str,
        sec: str = "sys",
    ) -> dict[str, Any]:
        full_path = self.dataset_path(parent_dataset, vm_name)
        full_mnt = f"/mnt/{full_path}"
        existing = self.nfs_export_exists(full_mnt)
        if existing is not None:
            log.info("NFS export already exists for '%s'", full_mnt)
            return existing
        return self.create_nfs_export(full_path, sec=sec)
