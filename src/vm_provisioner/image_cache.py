#!/usr/bin/env python3
"""Local cache for base cloud images with SHA256 verification.

Downloads the configured cloud image once into a cache dir (default
``~/.cache/vm-provisioner/images`` or ``VM_PROVISIONER_CACHE``), verifies its
SHA256 against the site profile, and reuses it on subsequent runs.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)

CHUNK_SIZE = 1024 * 1024


def default_cache_dir() -> Path:
    env = os.environ.get("VM_PROVISIONER_CACHE")
    if env:
        return Path(env)
    return Path.home() / ".cache" / "vm-provisioner" / "images"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK_SIZE), b""):
            h.update(chunk)
    return h.hexdigest()


def cached_image_path(url: str, cache_dir: Path | None = None) -> Path:
    """Deterministic cache filename derived from the URL."""
    cache_dir = cache_dir or default_cache_dir()
    name = url.rstrip("/").rsplit("/", 1)[-1] or "image.raw"
    return cache_dir / name


def fetch_image(
    url: str, expected_sha256: str, cache_dir: Path | None = None, timeout: int = 60
) -> Path:
    """Download ``url`` into the cache and verify its SHA256.

    Reuses a previously verified cached copy. Raises ValueError on checksum
    mismatch and RuntimeError on download failure.
    """
    cache_dir = cache_dir or default_cache_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)
    dest = cached_image_path(url, cache_dir)

    if dest.is_file():
        digest = sha256_file(dest)
        if digest == expected_sha256.lower():
            log.info("Using cached image %s (sha256 verified)", dest)
            return dest
        log.warning("Cached image %s has stale checksum; re-downloading", dest)
        dest.unlink()

    log.info("Downloading %s -> %s", url, dest)
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        with (
            urllib.request.urlopen(url, timeout=timeout) as resp,
            open(tmp, "wb") as out,
        ):
            shutil.copyfileobj(resp, out, CHUNK_SIZE)
    except Exception as exc:
        if tmp.exists():
            tmp.unlink()
        raise RuntimeError(f"Failed to download {url}: {exc}") from exc

    digest = sha256_file(tmp)
    if digest != expected_sha256.lower():
        tmp.unlink()
        raise ValueError(
            f"SHA256 mismatch for {url}: expected {expected_sha256}, got {digest}. "
            "Update image.sha256 in the site profile to the official checksum."
        )
    tmp.replace(dest)
    log.info("Verified and cached %s (sha256=%s)", dest, digest)
    return dest
