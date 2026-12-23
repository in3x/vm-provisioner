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
import urllib.error
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)

CHUNK_SIZE = 1024 * 1024


def default_cache_dir() -> Path:
    env = os.environ.get("VM_PROVISIONER_CACHE")
    if env:
        return Path(env)
    return Path.home() / ".cache" / "vm-provisioner" / "images"


def digest_file(path: Path, algo: str = "sha256") -> str:
    """Compute cryptographic hash of a file using algo (sha256 or sha512)."""
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK_SIZE), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_file(path: Path) -> str:
    return digest_file(path, "sha256")


def lookup_upstream_hash(image_url: str, timeout: int = 5) -> str | None:
    """Fetch the official checksum from upstream provider (SHA256SUMS or SHA512SUMS)."""
    clean_url = image_url.strip()
    if "/" not in clean_url:
        return None
    filename = clean_url.rstrip("/").rsplit("/", 1)[-1]
    base_url = clean_url.rstrip("/").rsplit("/", 1)[0]
    for sum_name in ["SHA512SUMS", "SHA256SUMS"]:
        target_url = f"{base_url}/{sum_name}"
        try:
            req = urllib.request.Request(
                target_url, headers={"User-Agent": "vm-provisioner"}
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                text = resp.read().decode("utf-8", errors="replace")
                for line in text.splitlines():
                    if filename in line:
                        parts = line.strip().split()
                        if parts and len(parts[0]) in (64, 128):
                            return parts[0].lower()
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            log.debug("Lookup %s failed: %s", target_url, exc)
    return None


def cached_image_path(url: str, cache_dir: Path | None = None) -> Path:
    """Deterministic cache filename derived from the URL."""
    cache_dir = cache_dir or default_cache_dir()
    name = url.rstrip("/").rsplit("/", 1)[-1] or "image.raw"
    return cache_dir / name


def fetch_image(
    url: str,
    expected_sha256: str,
    cache_dir: Path | None = None,
    timeout: int = 60,
) -> Path:
    """Download ``url`` into the cache and verify its SHA256 or SHA512.

    Reuses a previously verified cached copy. Raises ValueError on checksum
    mismatch and RuntimeError on download failure.
    """
    cache_dir = cache_dir or default_cache_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)
    dest = cached_image_path(url, cache_dir)
    algo = "sha512" if len(expected_sha256.strip()) == 128 else "sha256"

    if dest.is_file():
        digest = digest_file(dest, algo)
        if digest == expected_sha256.lower().strip():
            log.info("Using cached image %s (%s verified)", dest, algo)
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

    digest = digest_file(tmp, algo)
    if digest != expected_sha256.lower().strip():
        tmp.unlink()
        raise ValueError(
            f"{algo.upper()} mismatch for {url}:\n"
            f"  Expected: {expected_sha256}\n"
            f"  Computed: {digest}\n"
            "Update image.sha256 in the site profile to the official checksum."
        )
    tmp.replace(dest)
    log.info("Verified and cached %s (%s=%s)", dest, algo, digest)
    return dest
