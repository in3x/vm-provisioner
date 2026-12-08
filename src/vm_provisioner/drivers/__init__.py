"""Pluggable hypervisor drivers and driver factory."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..base_driver import BaseDriver, DriverError
from .truenas import TrueNASDriver
from .xcpng import XCPngDriver

if TYPE_CHECKING:
    from ..config import SiteConfig

__all__ = ["BaseDriver", "DriverError", "TrueNASDriver", "XCPngDriver", "get_driver"]


def get_driver(cfg: SiteConfig) -> BaseDriver:
    """Instantiate the driver named by the site profile."""
    drivers: dict[str, type[BaseDriver]] = {
        TrueNASDriver.name: TrueNASDriver,
        XCPngDriver.name: XCPngDriver,
    }
    cls = drivers.get(cfg.driver)
    if cls is None:
        raise DriverError(
            f"Unknown driver '{cfg.driver}'. Available: {', '.join(sorted(drivers))}"
        )
    return cls(cfg)
