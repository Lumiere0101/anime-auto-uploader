"""Data normalization helpers and Schema v2 structures."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

SCHEMA_VERSION = 2

_INVALID_FS_CHARS = re.compile(r'[\\/:*?"<>|]+')
_MULTISPACE = re.compile(r"\s+")
_BATCH_PATTERN = re.compile(r"\bbatch\b", re.IGNORECASE)
_EP_RANGE_PATTERN = re.compile(
    r"\b(?:episode|ep|eps)\s*[-.:]?\s*(\d+(?:\.\d+)?)\s*(?:[-–—~+&]|s/d|to)\s*(\d+(?:\.\d+)?)(?!\s*p\b)\b",
    re.IGNORECASE,
)
_SLUG_EP_RANGE_PATTERN = re.compile(
    r"(?:^|-)(?:episode|ep|eps)-(\d+)-(\d+)(?=-|$)",
    re.IGNORECASE,
)
_EP_NUM_PATTERN = re.compile(
    r"\b(?:episode|ep|eps)\s*[-.:]?\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_SPECIAL_TAG_PATTERN = re.compile(
    r"\b(ova|oad|ona|special|sp|movie|recap)\b(?:\s*(\d+(?:\.\d+)?))?",
    re.IGNORECASE,
)
_SLUG_EP_SUFFIX = re.compile(
    r"-(?:episode|ep|eps)-\d+(?:[.-]\d+)?(?:-[a-z0-9-]+)?$"
    r"|-(?:ova|oad|ona|special|sp|movie)(?:-\d+)?(?:-[a-z0-9-]+)?$",
    re.IGNORECASE,
)
_TITLE_EP_SUFFIX = re.compile(
    r"\s*\b(?:episode|ep|eps|ova|oad|ona|special|sp|movie|subtitle\s+indonesia|sub\s+indo)\b.*$",
    re.IGNORECASE,
)


def now_iso(tz: Any) -> str:
    """Return current timezone-aware ISO 8601 timestamp (seconds precision)."""
    return datetime.now(tz).isoformat(timespec="seconds")


def sanitize_name(name: str) -> str:
    """Clean anime/folder/file names for Google Drive & Windows compatibility."""
    cleaned = _INVALID_FS_CHARS.sub(" ", name or "")
    cleaned = _MULTISPACE.sub(" ", cleaned).strip(" .")
    return cleaned or "Unknown"


def slugify_text(text: str) -> str:
    """Convert arbitrary text into a lowercase hyphenated slug."""
    s = (text or "").lower().strip()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-") or "unknown"


def url_to_slug(url: str) -> str:
    """Extract canonical domain-independent slug from a Samehadaku episode URL."""
    parsed = urlparse((url or "").strip())
    path = parsed.path.strip("/").lower()
    if not path:
        return slugify_text(url)
    # Use the final path segment for WP permalinks like /anime-episode-1/
    segment = path.split("/")[-1]
    return re.sub(r"[^a-z0-9._-]+", "-", segment).strip("-") or "unknown"


def is_batch_post(title: str = "", slug: str = "", url: str = "") -> bool:
    """Return True if the post looks like a batch release."""
    haystack = " ".join([title or "", slug or "", url or ""])
    return bool(_BATCH_PATTERN.search(haystack))


def _is_valid_episode_range(start: float, end: float) -> bool:
    """Return True if ``(start, end)`` represents a plausible multi-episode release range."""
    return end > start and (end - start) <= 12 and end < 1900


def parse_episode_info(title: str, slug: str = "") -> tuple[float | None, str]:
    """Parse episode number (supports ranges, decimals & OVA/Special) and human label.

    Examples:
        "Anime Title Episode 8"       -> (8.0, "Episode 08")
        "Anime Title Episode 8.5"     -> (8.5, "Episode 08.5")
        "Anime Title Episode 1-2"     -> (1.0, "Episode 01-02")
        "Anime Title Episode 12-13"   -> (12.0, "Episode 12-13")
        "Anime Title Episode 100"     -> (100.0, "Episode 100")
        "Anime Title OVA 2"           -> (2.0, "OVA 02")
        "Anime Title OVA"             -> (None, "OVA")
    """
    source = (title or "").strip()
    raw_slug = (slug or "").strip().lower()
    slug_fallback = raw_slug.replace("-", " ")

    # 1. Explicit episode range in title (e.g. "Episode 1-2", "Episode 1+2", "Ep 12–13")
    if source:
        range_match = _EP_RANGE_PATTERN.search(source)
        if range_match:
            start = float(range_match.group(1))
            end = float(range_match.group(2))
            if _is_valid_episode_range(start, end):
                return start, format_episode_range_label(start, end)

    # 2. Single episode number in title (checked before slug range so "Episode 1.5" wins over slug "-1-5")
    if source:
        match = _EP_NUM_PATTERN.search(source)
        if match:
            num = float(match.group(1))
            return num, format_episode_label(num)

    # 3. Episode range in raw hyphenated slug (e.g. "monster-strike-meraxdeath-episode-1-2")
    if raw_slug:
        slug_range = _SLUG_EP_RANGE_PATTERN.search(raw_slug)
        if slug_range:
            start = float(slug_range.group(1))
            end = float(slug_range.group(2))
            if _is_valid_episode_range(start, end):
                return start, format_episode_range_label(start, end)

    # 4. Single episode number in slug fallback
    if slug_fallback:
        match = _EP_NUM_PATTERN.search(slug_fallback)
        if match:
            num = float(match.group(1))
            return num, format_episode_label(num)

    # 5. OVA / Special / Movie / Recap tags
    for text in (source, slug_fallback):
        match = _SPECIAL_TAG_PATTERN.search(text)
        if match:
            tag = match.group(1).upper()
            if tag in {"SP", "SPECIAL"}:
                tag = "Special"
            elif tag == "MOVIE":
                tag = "Movie"
            elif tag == "RECAP":
                tag = "Recap"
            raw_num = match.group(2)
            if raw_num:
                num = float(raw_num)
                if num.is_integer():
                    return num, f"{tag} {int(num):02d}"
                return num, f"{tag} {num:g}"
            return None, tag

    return None, "Episode 00"


def _format_episode_number(num: float) -> str:
    """Format a numeric episode value with two-digit zero-padding while preserving decimals."""
    if num.is_integer():
        return f"{int(num):02d}"
    int_part = int(num)
    frac_str = f"{num:.6f}".rstrip("0").split(".")[1]
    return f"{int_part:02d}.{frac_str}"


def format_episode_label(num: float) -> str:
    """Format numeric episode with zero-padding while preserving decimals."""
    return f"Episode {_format_episode_number(num)}"


def format_episode_range_label(start: float, end: float) -> str:
    """Format multi-episode range (e.g. 1, 2 -> 'Episode 01-02')."""
    return f"Episode {_format_episode_number(start)}-{_format_episode_number(end)}"


def extract_anime_title(title: str) -> str:
    """Derive clean anime title from a Samehadaku episode post title."""
    cleaned = _TITLE_EP_SUFFIX.sub("", title or "").strip(" -:|")
    return sanitize_name(cleaned) if cleaned else sanitize_name(title)


def extract_anime_slug(episode_slug: str, anime_title: str = "") -> str:
    """Derive stable anime slug from episode slug or fallback to anime title."""
    base = (episode_slug or "").strip("/").lower()
    if base:
        stripped = _SLUG_EP_SUFFIX.sub("", base).strip("-")
        if stripped:
            return stripped
    return slugify_text(anime_title)


def build_episode_folder(anime: str, episode_label: str) -> str:
    """Relative Drive folder path: '<anime>/<episode_label>'."""
    return f"{sanitize_name(anime)}/{sanitize_name(episode_label)}"


def build_output_filename(
    anime: str,
    episode_label: str,
    resolution: str,
    container: str,
) -> str:
    """Build consistent filename: '<anime> - <episode_label> [<res>].<ext>'."""
    ext = container.lower().lstrip(".")
    if ext not in {"mkv", "mp4"}:
        ext = "mkv"
    return f"{sanitize_name(anime)} - {sanitize_name(episode_label)} [{resolution.lower()}].{ext}"


def build_file_entry(
    filename: str,
    container: str,
    pd_id: str,
    size_bytes: int,
    downloaded_at: str,
    drive_file_id: str | None = None,
) -> dict[str, Any]:
    """Build a Schema v2 ``files[res]`` metadata entry.

    ``drive_file_id`` is optional and stored as ``None`` (JSON ``null``) when unavailable,
    preserving full backward compatibility with existing history records.
    """
    cleaned_id = drive_file_id.strip() if isinstance(drive_file_id, str) and drive_file_id.strip() else None
    return {
        "filename": filename,
        "container": container,
        "pd_id": pd_id,
        "size_bytes": size_bytes,
        "downloaded_at": downloaded_at,
        "drive_file_id": cleaned_id,
    }


def empty_history(active_base_url: str | None = None, updated_at: str | None = None) -> dict[str, Any]:
    """Create a fresh Schema v2 history document."""
    return {
        "schema_version": SCHEMA_VERSION,
        "active_base_url": active_base_url,
        "updated_at": updated_at,
        "episodes": {},
        "seen_pd_ids": {},
    }
