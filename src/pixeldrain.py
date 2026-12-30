"""Pixeldrain metadata verification, safe streaming download, and rate-limit circuit breaker."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

logger = logging.getLogger(__name__)

_PIXELDRAIN_API_BASE = "https://pixeldrain.com/api/file"
_MIN_VIDEO_BYTES = 1024 * 1024  # 1 MiB sanity floor for anime episodes
_RATE_LIMIT_MARKERS = (
    "rate_limit",
    "rate limit",
    "bandwidth",
    "too many requests",
    "file_rate_limited",
    "captcha",
)


class PixeldrainError(RuntimeError):
    """Base error for Pixeldrain failures."""


class PixeldrainDeadLinkError(PixeldrainError):
    """Raised when a Pixeldrain file does not exist (HTTP 404/410) — safe to fallback."""


class PixeldrainTakedownError(PixeldrainDeadLinkError):
    """Raised when a Pixeldrain file is blocked for legal/DMCA reasons (HTTP 451)."""


class PixeldrainRateLimitError(PixeldrainError):
    """Raised when Pixeldrain enforces a rate-limit or bandwidth cap (HTTP 429 / limit payload)."""


@dataclass
class RateLimitCircuitBreaker:
    """Tracks consecutive Pixeldrain rate-limit events and opens after ``threshold`` hits."""

    threshold: int = 3
    base_backoff_seconds: float = 2.0
    max_backoff_seconds: float = 16.0
    consecutive_hits: int = 0
    total_hits: int = 0

    @property
    def is_open(self) -> bool:
        return self.consecutive_hits >= self.threshold

    def record_success(self) -> None:
        self.consecutive_hits = 0

    def record_rate_limit(self) -> tuple[bool, float]:
        """Record a rate-limit event.

        Returns:
            ``(opened, backoff_seconds)`` — ``backoff_seconds`` is 0.0 once the breaker opens.
        """
        self.consecutive_hits += 1
        self.total_hits += 1
        if self.is_open:
            return True, 0.0
        delay = min(self.base_backoff_seconds * (2 ** (self.consecutive_hits - 1)), self.max_backoff_seconds)
        return False, delay


@dataclass(frozen=True)
class PixeldrainInfo:
    """Verified file metadata from Pixeldrain."""

    pd_id: str
    name: str
    size_bytes: int | None
    mime_type: str
    container: str  # "mkv" or "mp4"


def _looks_like_rate_limit(status_code: int, body_snippet: str = "") -> bool:
    if status_code == 429:
        return True
    lower = (body_snippet or "").lower()
    if status_code in {403, 503} and any(m in lower for m in _RATE_LIMIT_MARKERS):
        return True
    return False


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

    body_text = ""
    try:
        body_text = resp.text[:400] if hasattr(resp, "text") and isinstance(resp.text, str) else ""
    except Exception:
        body_text = ""

    if resp.status_code in {404, 410}:
        raise PixeldrainDeadLinkError(f"Pixeldrain file missing (HTTP {resp.status_code}) for {pd_id}")
    if resp.status_code == 451:
        raise PixeldrainTakedownError(f"Pixeldrain file removed for legal/DMCA reasons (HTTP 451) for {pd_id}")
    if _looks_like_rate_limit(resp.status_code, body_text):
        raise PixeldrainRateLimitError(
            f"Pixeldrain rate-limited info request (HTTP {resp.status_code}) for {pd_id}"
        )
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
        val = str(data.get("value") or "").lower()
        msg = str(data.get("message") or "")
        if "not_found" in val:
            raise PixeldrainDeadLinkError(f"Pixeldrain file not found for {pd_id}: {msg}")
        if "unavailable_for_legal_reasons" in val or "takedown" in f"{val} {msg}".lower():
            raise PixeldrainTakedownError(f"Pixeldrain legal/DMCA takedown for {pd_id}: {msg}")
        if any(m in f"{val} {msg}".lower() for m in _RATE_LIMIT_MARKERS):
            raise PixeldrainRateLimitError(f"Pixeldrain rate-limit for {pd_id}: {msg}")
        raise PixeldrainError(f"Pixeldrain reported failure for {pd_id}: {msg}")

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

    Distinguishes dead links (404/410) from rate-limits (429 / bandwidth cap).
    Removes partial file in ``finally`` on any error.
    """
    url = f"{_PIXELDRAIN_API_BASE}/{pd_id}?download"
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_suffix(dest_path.suffix + ".part")

    total = 0
    first_chunk_checked = False
    try:
        with session.get(url, stream=True, timeout=timeout) as resp:
            if resp.status_code in {404, 410}:
                raise PixeldrainDeadLinkError(
                    f"Pixeldrain download missing (HTTP {resp.status_code}) for {pd_id}"
                )
            if resp.status_code == 451:
                raise PixeldrainTakedownError(
                    f"Pixeldrain download removed for legal/DMCA reasons (HTTP 451) for {pd_id}"
                )
            if resp.status_code != 200:
                snippet = ""
                try:
                    snippet = resp.text[:400] if hasattr(resp, "text") and isinstance(resp.text, str) else ""
                except Exception:
                    snippet = ""
                if _looks_like_rate_limit(resp.status_code, snippet):
                    raise PixeldrainRateLimitError(
                        f"Pixeldrain download rate-limited (HTTP {resp.status_code}) for {pd_id}"
                    )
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
