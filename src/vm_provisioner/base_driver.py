#!/usr/bin/env python3
"""Abstract hypervisor driver interface (the 10% pluggable layer).

Cloud-Init templates and the CLI are identical across hypervisors; only a
driver subclass knows how to turn a SiteConfig into a running VM.
"""

from __future__ import annotations

import abc
from pathlib import Path

from .config import SiteConfig


class DriverError(RuntimeError):
    """Raised when a hypervisor operation fails."""


class BaseDriver(abc.ABC):
    """Lifecycle contract every hypervisor driver must implement."""

    #: short identifier matched against SiteConfig.driver
    name: str = "base"

    def __init__(self, cfg: SiteConfig) -> None:
        self.cfg = cfg

    @abc.abstractmethod
    def create_vm(self, cidata_iso: Path, image: Path) -> dict:
        """Create disk, upload/attach ISO and base image, configure NIC, boot."""

    @abc.abstractmethod
    def destroy_vm(self) -> None:
        """Stop and remove the VM and its disk (idempotent)."""

    @abc.abstractmethod
    def status(self) -> dict:
        """Return {'state': 'running'|'stopped'|'absent', ...}."""

    @abc.abstractmethod
    def wait_for_ssh(self, timeout_sec: int = 600, poll_sec: int = 10) -> bool:
        """Block until the guest answers SSH; return True on success."""

    def check_mac_in_use(self, mac: str) -> str | None:
        """Return identifier of existing VM using this MAC on hypervisor, or None."""
        return None


def get_driver(cfg: SiteConfig) -> BaseDriver:
    """Instantiate the driver named by the site profile."""
    from .drivers import truenas, xcpng

    drivers = {
        truenas.TrueNASDriver.name: truenas.TrueNASDriver,
        xcpng.XCPngDriver.name: xcpng.XCPngDriver,
    }
    cls = drivers.get(cfg.driver)
    if cls is None:
        raise DriverError(
            f"Unknown driver '{cfg.driver}'. Available: {', '.join(sorted(drivers))}"
        )
    return cls(cfg)
