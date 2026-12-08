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
    def wait_for_ssh(self, timeout_sec: int = 600, poll_sec: int = 10) -> bool:
        """Block until the guest answers SSH; return True on success."""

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
