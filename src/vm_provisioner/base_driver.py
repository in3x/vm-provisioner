#!/usr/bin/env python3
"""Abstract hypervisor driver interface (the 10% pluggable layer).

Cloud-Init templates and the CLI are identical across hypervisors; only a
driver subclass knows how to turn a SiteConfig into a running VM.
"""

from __future__ import annotations

import abc
from pathlib import Path
from typing import Any

from .config import SiteConfig


class DriverError(RuntimeError):
    """Raised when a hypervisor operation fails."""


class BaseDriver(abc.ABC):
    """Lifecycle contract every hypervisor driver must implement."""

    name: str = "base"
    cfg: SiteConfig

    def __init__(self, cfg: SiteConfig) -> None:
        self.cfg = cfg

    @abc.abstractmethod
    def create_vm(self, cidata_iso: Path, image: Path) -> dict[str, Any]:
        """Create disk, upload/attach ISO and base image, configure NIC, boot."""

    @abc.abstractmethod
    def destroy_vm(self) -> None:
        """Stop and remove the VM and its disk (idempotent)."""

    @abc.abstractmethod
    def status(self) -> dict[str, Any]:
        """Return {'state': 'running'|'stopped'|'absent', ...}."""

    @abc.abstractmethod
    def wait_for_ssh(
        self, timeout_sec: int = 600, poll_sec: int = 10, keep_seed: bool = False
    ) -> bool:
        """Block until the guest answers SSH; return True on success."""

    def cleanup_seed_drive(self) -> bool:
        """Hot-unplug and destroy ephemeral seed drive if supported by driver."""
        return False

    def check_mac_in_use(self, mac: str) -> str | None:
        """Return identifier of existing VM using this MAC on hypervisor, or None."""
        _ = mac
        return None

    def stream_image(self, image: Path) -> None:
        """Stream verified image to hypervisor volume (optional)."""
        _ = image

    def image_stream_command(self, image: Path) -> str:
        """Return the command to stream the image to hypervisor (optional)."""
        _ = image
        return ""

    def boot_rescue(self, iso_name: str, sr_name: str = "") -> dict[str, Any]:
        """Attach rescue ISO, swap boot priority, and start/reboot the VM."""
        raise NotImplementedError(
            f"Driver '{self.name}' does not implement boot_rescue."
        )

    def revert_rescue(self) -> dict[str, Any]:
        """Detach rescue ISO, restore normal OS boot priority, and reboot."""
        raise NotImplementedError(
            f"Driver '{self.name}' does not implement revert_rescue."
        )

    def create_template(
        self, template_name: str, image: Path, sr_name: str = ""
    ) -> dict[str, Any]:
        """Create a golden VM template with pre-imported OS disk on hypervisor."""
        raise NotImplementedError(
            f"Driver '{self.name}' does not implement create_template."
        )

    def destroy_template(self, template_name: str) -> bool:
        """Destroy a golden VM template and its associated disk images."""
        raise NotImplementedError(
            f"Driver '{self.name}' does not implement destroy_template."
        )

    def list_templates(self) -> list[dict[str, Any]]:
        """List available VM templates on the hypervisor."""
        return []

    def preflight(self) -> list[dict[str, str]]:
        """Run active pre-flight readiness checks against the hypervisor.

        Returns a list of check dicts:
        {"status": "PASS" | "WARN" | "FAIL", "category": str, "message": str, "fix": str}
        """
        return []
