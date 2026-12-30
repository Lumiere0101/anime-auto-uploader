"""Samehadaku WordPress REST API client and Pixeldrain link parser."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from src.models import (
    extract_anime_slug,
    extract_anime_title,
    is_batch_post,
    parse_episode_info,
    url_to_slug,
)

logger = logging.getLogger(__name__)

# Resolution alias mapping restricted to canonical target names
_RESOLUTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("1080p", re.compile(r"\b(?:1080p|fullhd|fhd)\b", re.IGNORECASE)),
    ("720p", re.compile(r"\b(?:720p|mp4hd|hd)\b", re.IGNORECASE)),
    ("480p", re.compile(r"\b(?:480p|sd)\b", re.IGNORECASE)),
    ("360p", re.compile(r"\b360p\b", re.IGNORECASE)),
    ("2160p", re.compile(r"\b(?:2160p|4k|uhd)\b", re.IGNORECASE)),
)

_PIXELDRAIN_ID_RE = re.compile(
    r"pixeldrain\.(?:com|net)/(?:u|api/file|d)/([A-Za-z0-9_-]{5,})",
    re.IGNORECASE,
)

_CONTAINER_MKV_RE = re.compile(r"\bmkv\b", re.IGNORECASE)
_CONTAINER_MP4_RE = re.compile(r"\bmp4\b|mp4hd", re.IGNORECASE)


@dataclass(frozen=True)
class PixeldrainCandidate:
    """Single download mirror candidate for a given resolution."""

    pd_id: str
    url: str
    resolution: str
    container: str  # "mkv", "mp4", or "unknown"


@dataclass(frozen=True)
class EpisodePost:
    """Normalized metadata for a Samehadaku episode post."""

    slug: str
    url: str
    title: str
    anime: str
    anime_slug: str
    episode_num: float | None
    episode_label: str
    content_html: str
    modified_at: str | None


def normalize_resolution(text: str) -> str | None:
    """Map label text to a canonical resolution string (e.g. '720p', '1080p')."""
    if not text:
        return None
    for canonical, pattern in _RESOLUTION_PATTERNS:
        if pattern.search(text):
            return canonical
    return None


def detect_container(text: str, heading_context: str = "") -> str:
    """Infer container preference ('mkv', 'mp4', or 'unknown') from HTML context."""
    combined = f"{heading_context} {text}"
    if _CONTAINER_MKV_RE.search(combined):
        return "mkv"
    if _CONTAINER_MP4_RE.search(combined):
        return "mp4"
    return "unknown"


def _find_heading_context(tag: Any) -> str:
    """Detect MKV/MP4 section label from the enclosing list/container, not sibling <li> tags."""
    list_node = tag.find_parent(["ul", "ol"])
    if list_node is not None:
        # 1. Check previous siblings of <ul>/<ol> (e.g. <p><b>MKV</b></p>, <h3>MKV</h3>)
        sib = list_node.find_previous_sibling()
        hops = 0
        while sib is not None and hops < 3:
            text = sib.get_text(" ", strip=True)
            if text and len(text) <= 80:
                if _CONTAINER_MKV_RE.search(text) or _CONTAINER_MP4_RE.search(text):
                    return text
            sib = sib.find_previous_sibling()
            hops += 1

        # 2. Check enclosing container's heading/text before the list
        container = list_node.find_parent(["div", "section", "article"])
        if container is not None:
            for header in container.find_all(["h1", "h2", "h3", "h4", "h5", "p", "b", "strong"], limit=4):
                if list_node in header.parents or header in list_node.descendants:
                    continue
                text = header.get_text(" ", strip=True)
                if text and len(text) <= 80:
                    if _CONTAINER_MKV_RE.search(text) or _CONTAINER_MP4_RE.search(text):
                        return text

    # 3. Fallback: check previous heading before the list node
    anchor_node = list_node or tag
    prev = anchor_node.find_previous(["h1", "h2", "h3", "h4", "h5", "p", "b", "strong"])
    hops = 0
    while prev is not None and hops < 5:
        text = prev.get_text(" ", strip=True)
        if text and len(text) <= 80:
            if _CONTAINER_MKV_RE.search(text) or _CONTAINER_MP4_RE.search(text):
                return text
        prev = prev.find_previous(["h1", "h2", "h3", "h4", "h5", "p", "b", "strong"])
        hops += 1
    return ""


def _container_priority(container: str) -> int:
    """Lower rank means higher priority: MKV (0) > MP4 (1) > unknown (2)."""
    if container == "mkv":
        return 0
    if container == "mp4":
        return 1
    return 2


def parse_pixeldrain_queues(
    html: str,
    target_resolutions: tuple[str, ...] = ("720p", "1080p"),
) -> dict[str, list[PixeldrainCandidate]]:
    """Parse Pixeldrain links from episode HTML into prioritized fallback queues.

    Only returns resolutions listed in ``target_resolutions``.
    Within each resolution queue, candidates are ordered MKV -> MP4 -> unknown,
    deduplicated by ``pd_id``.
    """
    allowed = {r.lower() for r in target_resolutions}
    soup = BeautifulSoup(html or "", "html.parser")

    raw_by_res: dict[str, list[PixeldrainCandidate]] = {}
    seen_ids: set[str] = set()

    for li in soup.find_all("li"):
        anchors = li.find_all("a", href=True)
        if not anchors:
            continue

        # Label usually sits in <strong>/<b> inside the <li> before the links
        label_el = li.find(["strong", "b", "span"])
        label_text = label_el.get_text(" ", strip=True) if label_el else ""
        full_li_text = li.get_text(" ", strip=True)

        resolution = normalize_resolution(label_text) or normalize_resolution(full_li_text)
        if not resolution or resolution not in allowed:
            continue

        heading_ctx = _find_heading_context(li)
        container = detect_container(label_text or full_li_text, heading_context=heading_ctx)

        for anchor in anchors:
            href = str(anchor["href"]).strip()
            match = _PIXELDRAIN_ID_RE.search(href)
            if not match:
                continue
            pd_id = match.group(1)
            if pd_id in seen_ids:
                continue
            seen_ids.add(pd_id)

            anchor_text = anchor.get_text(" ", strip=True)
            item_container = container
            if item_container == "unknown":
                item_container = detect_container(anchor_text, heading_context=full_li_text)

            raw_by_res.setdefault(resolution, []).append(
                PixeldrainCandidate(
                    pd_id=pd_id,
                    url=href,
                    resolution=resolution,
                    container=item_container,
                )
            )

    # Sort each queue: MKV first, then MP4, then unknown (stable sort keeps DOM order inside tier)
    queues: dict[str, list[PixeldrainCandidate]] = {}
    for res in target_resolutions:
        res_key = res.lower()
        items = raw_by_res.get(res_key, [])
        if items:
            queues[res_key] = sorted(items, key=lambda c: _container_priority(c.container))

    return queues


def _strip_html_text(value: str) -> str:
    return BeautifulSoup(value or "", "html.parser").get_text(" ", strip=True)


def parse_wp_post(post: dict[str, Any]) -> EpisodePost | None:
    """Convert a raw WordPress REST API post object into an ``EpisodePost``.

    Returns ``None`` if the post is a batch release or lacks a usable link.
    """
    link = str(post.get("link") or "").strip()
    if not link:
        return None

    raw_title = ""
    title_obj = post.get("title")
    if isinstance(title_obj, dict):
        raw_title = _strip_html_text(str(title_obj.get("rendered") or ""))
    elif isinstance(title_obj, str):
        raw_title = _strip_html_text(title_obj)

    slug = str(post.get("slug") or "").strip().lower() or url_to_slug(link)
    if is_batch_post(title=raw_title, slug=slug, url=link):
        return None

    content_html = ""
    content_obj = post.get("content")
    if isinstance(content_obj, dict):
        content_html = str(content_obj.get("rendered") or "")
    elif isinstance(content_obj, str):
        content_html = content_obj

    anime = extract_anime_title(raw_title)
    anime_slug = extract_anime_slug(slug, anime_title=anime)
    ep_num, ep_label = parse_episode_info(raw_title, slug=slug)
    modified_at = str(post.get("modified_gmt") or post.get("date_gmt") or "").strip() or None

    return EpisodePost(
        slug=slug,
        url=link,
        title=raw_title,
        anime=anime,
        anime_slug=anime_slug,
        episode_num=ep_num,
        episode_label=ep_label,
        content_html=content_html,
        modified_at=modified_at,
    )


def fetch_recent_episodes(
    base_url: str,
    session: requests.Session,
    max_age_days: int = 7,
    max_pages: int = 15,
    timeout: int = 30,
    now: datetime | None = None,
) -> list[EpisodePost]:
    """Fetch recent non-batch episode posts from WordPress REST API."""
    ref_now = now or datetime.utcnow()
    after_iso = (ref_now - timedelta(days=max_age_days)).strftime("%Y-%m-%dT%H:%M:%S")

    origin = base_url.rstrip("/")
    wp_headers = {"Accept": "application/json", "Referer": f"{origin}/"}
    chosen_endpoint: str | None = None
    for endpoint in ("/wp-json/wp/v2/posts", "/wp-json/wp/v2/episode"):
        try:
            probe = session.get(
                f"{origin}{endpoint}",
                params={"per_page": 1},
                headers=wp_headers,
                timeout=timeout,
            )
            if probe.status_code == 200 and isinstance(probe.json(), list):
                chosen_endpoint = endpoint
                break
        except (requests.RequestException, ValueError):
            continue

    if not chosen_endpoint:
        raise RuntimeError(f"No usable WordPress REST endpoint on {origin}")

    episodes: list[EpisodePost] = []
    seen_slugs: set[str] = set()

    for page in range(1, max_pages + 1):
        try:
            resp = session.get(
                f"{origin}{chosen_endpoint}",
                params={
                    "per_page": 100,
                    "page": page,
                    "after": after_iso,
                    "orderby": "date",
                    "order": "desc",
                },
                headers=wp_headers,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            logger.warning("Failed fetching WP API page %d: %s", page, exc)
            break

        if resp.status_code == 400:
            # WordPress returns 400 when page exceeds total pages
            break
        if resp.status_code != 200:
            logger.warning("WP API page %d returned HTTP %d", page, resp.status_code)
            break

        try:
            items = resp.json()
        except ValueError:
            break

        if not isinstance(items, list) or not items:
            break

        for raw_post in items:
            if not isinstance(raw_post, dict):
                continue
            parsed = parse_wp_post(raw_post)
            if parsed is None or parsed.slug in seen_slugs:
                continue
            seen_slugs.add(parsed.slug)
            episodes.append(parsed)

        total_pages_hdr = resp.headers.get("X-WP-TotalPages")
        if total_pages_hdr and total_pages_hdr.isdigit() and page >= int(total_pages_hdr):
            break

    return episodes


def fetch_page_html_http(
    url: str,
    session: requests.Session,
    timeout: int = 30,
) -> str | None:
    """Fetch an episode page via direct HTTP before falling back to Playwright.

    Returns ``None`` on HTTP/network errors or when a Cloudflare challenge page
    is detected so the caller can seamlessly fall back to Playwright stealth.
    """
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    if origin:
        headers["Referer"] = f"{origin}/"

    try:
        resp = session.get(url, headers=headers, timeout=timeout, allow_redirects=True)
    except requests.RequestException as exc:
        logger.debug("Direct HTTP page fetch failed for %s: %s", url, exc)
        return None

    if resp.status_code != 200 or not resp.text:
        logger.debug("Direct HTTP page fetch returned HTTP %d for %s", resp.status_code, url)
        return None

    head_lower = resp.text[:4096].lower()
    if (
        "<title>just a moment" in head_lower
        or "<title>attention required" in head_lower
        or "cf-browser-verification" in head_lower
    ):
        logger.debug("Direct HTTP page fetch hit Cloudflare challenge for %s", url)
        return None

    return resp.text


_PLAYWRIGHT_LAZY_ATTEMPTED = False


def ensure_playwright_ready() -> bool:
    """Ensure Playwright + Chromium are available, installing lazily on demand if enabled.

    Avoids paying the 15-40s Chromium installation cost on every CI run when direct HTTP works.
    """
    global _PLAYWRIGHT_LAZY_ATTEMPTED
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        pass

    lazy_enabled = os.getenv("LAZY_INSTALL_PLAYWRIGHT", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if not lazy_enabled or _PLAYWRIGHT_LAZY_ATTEMPTED:
        return False

    _PLAYWRIGHT_LAZY_ATTEMPTED = True
    logger.info("Direct HTTP blocked; lazily installing Playwright + Chromium on demand...")
    try:
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "-q", "playwright>=1.44.0", "playwright-stealth>=1.0.6"],
            check=True,
            timeout=180,
        )
        subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            check=True,
            timeout=240,
        )
        return True
    except Exception as exc:
        logger.warning("Lazy Playwright installation failed: %s", exc)
        return False


def fetch_page_html_playwright(url: str, timeout: int = 30) -> str | None:
    """Fallback to Playwright stealth to render dynamic episode download links."""
    if not ensure_playwright_ready():
        logger.warning("Playwright not installed; cannot fetch %s", url)
        return None
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.warning("Playwright not installed; cannot fetch %s", url)
        return None

    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    )
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            context = browser.new_context(user_agent=ua)
            page = context.new_page()
            try:
                from playwright_stealth import stealth_sync

                stealth_sync(page)
            except ImportError:
                try:
                    from playwright_stealth import Stealth

                    Stealth().apply_stealth_sync(page)
                except Exception:
                    pass
            except Exception:
                pass
            page.goto(url, wait_until="domcontentloaded", timeout=max(timeout, 45) * 1000)
            for _ in range(15):
                title = (page.title() or "").lower()
                if "just a moment" not in title and "attention required" not in title:
                    break
                page.wait_for_timeout(1000)
            page.wait_for_timeout(1500)
            html = page.content()
            browser.close()
            return html
    except Exception as exc:
        logger.warning("Playwright episode fetch failed for %s: %s", url, exc)
        return None
