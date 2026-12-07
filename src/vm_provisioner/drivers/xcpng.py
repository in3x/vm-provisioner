#!/usr/bin/env python3
"""XCP-ng driver stub — interface-ready placeholder for Phase 2+.

Demonstrates how a future XCP-ng backend plugs into the driver layer without
changing Cloud-Init templates or CLI flags. The real implementation will wrap
``xe`` CLI calls (or XenAPI over XML-RPC) on the pool master:

* create a VDI of ``disk_gb`` on the configured SR,
* ``xe vdi-import`` the SHA256-verified cloud image,
* upload the NoCloud cidata.iso as a small ISO SR VDI,
* ``xe vm-install``/``vm-create`` with the profile MAC on the VIF,
* ``xe vm-start``.

Until implemented, every lifecycle method raises DriverError so misuse is
loud rather than silent.
"""

from __future__ import annotations

from pathlib import Path

from ..base_driver import BaseDriver, DriverError


class XCPngDriver(BaseDriver):
    name = "xcpng"

    def _unavailable(self, method: str) -> None:
        raise DriverError(
            f"XCP-ng driver is a stub: '{method}' is not implemented yet. "
            'Phase 1 target is the TrueNAS SCALE driver (driver = "truenas"). '
            "To extend: implement xe/XenAPI calls here; cloud-init templates and "
            "CLI flags stay unchanged."
        )

    def create_vm(self, cidata_iso: Path, image: Path) -> dict:
        self._unavailable("create_vm")

    def destroy_vm(self) -> None:
        self._unavailable("destroy_vm")

    def status(self) -> dict:
        self._unavailable("status")

    def wait_for_ssh(self, timeout_sec: int = 600, poll_sec: int = 10) -> bool:
        self._unavailable("wait_for_ssh")
