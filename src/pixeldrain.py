"""Pixeldrain metadata verification and safe download helpers."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

logger = logging.getLogger(__name__)

_PIXELDRAIN_API_BASE = "https://pixeldrain.com/api/file"
_MIN_VIDEO_BYTES = 1024 * 1024  # 1 MiB sanity floor for anime episodes


class PixeldrainError(RuntimeError):
    """Raised when a Pixeldrain file is missing, invalid, or an HTML error page."""


@dataclass(frozen=True)
class PixeldrainInfo:
    """Verified file metadata from Pixeldrain."""

    pd_id: str
    name: str
    size_bytes: int | None
    mime_type: str
    container: str  # "mkv" or "mp4"


def infer_container(
    filename: str = "",
    mime_type: str = "",
    fallback: str = "mkv",
) -> str:
    """Determine actual container extension ('mkv' or 'mp4') from metadata."""
    lower_name = (filename or "").lower()
    if lower_name.endswith(".mkv"):
        return "mkv"
    if lower_name.endswith(".mp4"):
        return "mp4"

    lower_mime = (mime_type or "").lower()
    if "matroska" in lower_mime or "mkv" in lower_mime:
        return "mkv"
    if "mp4" in lower_mime:
        return "mp4"

    return "mp4" if fallback == "mp4" else "mkv"


def is_html_signature(sample: bytes) -> bool:
    """Detect if a downloaded file starts like an HTML error/challenge page."""
    head = (sample or b"").lstrip()[:256].lower()
    return (
        head.startswith(b"<!doctype html")
        or head.startswith(b"<html")
        or b"<head" in head
        or b"<body" in head
    )


def fetch_file_info(
    pd_id: str,
    session: requests.Session,
    fallback_container: str = "mkv",
    timeout: int = 20,
) -> PixeldrainInfo:
    """Inspect Pixeldrain ``/info`` endpoint to verify existence and real container."""
    url = f"{_PIXELDRAIN_API_BASE}/{pd_id}/info"
    try:
        resp = session.get(url, timeout=timeout)
    except requests.RequestException as exc:
        raise PixeldrainError(f"Failed to query Pixeldrain info for {pd_id}: {exc}") from exc

    if resp.status_code != 200:
        raise PixeldrainError(f"Pixeldrain info HTTP {resp.status_code} for {pd_id}")

    content_type = (resp.headers.get("Content-Type") or "").lower()
    if "html" in content_type:
        raise PixeldrainError(f"Pixeldrain returned HTML instead of JSON info for {pd_id}")

    try:
        data: dict[str, Any] = resp.json()
    except ValueError as exc:
        raise PixeldrainError(f"Invalid JSON info from Pixeldrain for {pd_id}") from exc

    if data.get("success") is False:
        raise PixeldrainError(f"Pixeldrain reported failure for {pd_id}: {data.get('message')}")

    name = str(data.get("name") or "")
    mime_type = str(data.get("mime_type") or "")
    raw_size = data.get("size")
    size_bytes = int(raw_size) if isinstance(raw_size, (int, float)) and raw_size > 0 else None
    container = infer_container(filename=name, mime_type=mime_type, fallback=fallback_container)

    return PixeldrainInfo(
        pd_id=pd_id,
        name=name,
        size_bytes=size_bytes,
        mime_type=mime_type,
        container=container,
    )


def download_file(
    pd_id: str,
    dest_path: Path,
    session: requests.Session,
    expected_size: int | None = None,
    timeout: int = 600,
    min_bytes: int = _MIN_VIDEO_BYTES,
) -> int:
    """Stream-download a Pixeldrain file and validate it is not an HTML error page.

    Returns the downloaded byte count. Removes partial file on any error.
    """
    url = f"{_PIXELDRAIN_API_BASE}/{pd_id}?download"
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_suffix(dest_path.suffix + ".part")

    total = 0
    first_chunk_checked = False
    try:
        with session.get(url, stream=True, timeout=timeout) as resp:
            if resp.status_code != 200:
                raise PixeldrainError(f"Pixeldrain download HTTP {resp.status_code} for {pd_id}")

            content_type = (resp.headers.get("Content-Type") or "").lower()
            if "text/html" in content_type:
                raise PixeldrainError(f"Pixeldrain returned text/html for {pd_id}")

            with part_path.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=1024 * 1024):
                    if not chunk:
                        continue
                    if not first_chunk_checked:
                        first_chunk_checked = True
                        if is_html_signature(chunk):
                            raise PixeldrainError(
                                f"Downloaded payload for {pd_id} is an HTML error page"
                            )
                    fh.write(chunk)
                    total += len(chunk)

        if total < min_bytes:
            raise PixeldrainError(
                f"Downloaded file for {pd_id} too small ({total} bytes < {min_bytes})"
            )
        if expected_size is not None and total != expected_size:
            raise PixeldrainError(
                f"Size mismatch for {pd_id}: got {total} bytes, expected {expected_size}"
            )

        part_path.replace(dest_path)
        return total
    except BaseException:
        if dest_path.exists():
            dest_path.unlink(missing_ok=True)
        raise
    finally:
        if part_path.exists():
            part_path.unlink(missing_ok=True)
