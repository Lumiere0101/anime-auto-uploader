"""Dynamic domain auto-resolver for Samehadaku mirrors.

Resolution order:
1. ``BASE_SITE`` env override (if configured)
2. ``active_base_url`` cached in ``_meta/download_history.json``
3. ``ENTRY_URL`` hub (default: ``https://samehadaku.care``) via HTTP redirect,
   meta refresh, JS redirect patterns, and anchor links
4. Playwright stealth fallback if HTTP inspection is blocked by JS/Cloudflare

A candidate domain is ONLY considered valid if
``/wp-json/wp/v2/posts?per_page=1`` or ``/wp-json/wp/v2/episode?per_page=1``
returns HTTP 200 with a valid JSON list (preventing false positives from parked
domains, ads, or Cloudflare HTML challenge pages).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

_META_REFRESH_RE = re.compile(
    r"url\s*=\s*['\"]?([^'\";\s>]+)",
    re.IGNORECASE,
)
_JS_REDIRECT_RE = re.compile(
    r"(?:window\.location(?:\.href)?|location\.replace|location\.assign)\s*(?:=|\()\s*['\"](https?://[^'\"]+)['\"]",
    re.IGNORECASE,
)
_SAMEHADAKU_URL_RE = re.compile(
    r"https?://[a-z0-9.-]*samehadaku[a-z0-9.-]*\.[a-z]{2,}",
    re.IGNORECASE,
)
_SKIP_HOST_KEYWORDS = (
    "facebook.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "t.me",
    "telegram.",
    "discord.",
    "youtube.com",
    "tiktok.com",
    "google.com",
    "cloudflare.com",
    "wp.org",
    "wordpress.org",
    "pixeldrain.com",
    "bit.ly",
)
_SAMEHADAKU_KEYWORD = "samehadaku"


def normalize_origin(url: str) -> str | None:
    """Return ``scheme://netloc`` normalized without trailing slash."""
    if not url:
        return None
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _is_ignored_host(origin: str) -> bool:
    host = urlparse(origin).netloc.lower()
    return any(keyword in host for keyword in _SKIP_HOST_KEYWORDS)


def extract_candidate_origins(html: str, base_url: str) -> list[str]:
    """Extract candidate mirror origins from HTML meta refresh, JS, and anchors.

    Samehadaku-branded links are prioritized before other external links.
    """
    candidates: list[str] = []
    seen: set[str] = set()
    base_origin = normalize_origin(base_url)

    def add(raw_url: str, allow_same_origin: bool = False) -> None:
        if not raw_url:
            return
        absolute = urljoin(base_url, raw_url.strip())
        origin = normalize_origin(absolute)
        if not origin or _is_ignored_host(origin):
            return
        if not allow_same_origin and origin == base_origin:
            return
        if origin not in seen:
            seen.add(origin)
            candidates.append(origin)

    soup = BeautifulSoup(html or "", "html.parser")

    # 1. Meta refresh tags
    for meta in soup.find_all("meta"):
        http_equiv = str(meta.get("http-equiv", "")).lower()
        if http_equiv == "refresh":
            content = str(meta.get("content", ""))
            match = _META_REFRESH_RE.search(content)
            if match:
                add(match.group(1))

    # 2. Inline JS redirect patterns
    for script in soup.find_all("script"):
        script_text = script.string or script.get_text(" ", strip=False)
        for match in _JS_REDIRECT_RE.finditer(script_text or ""):
            add(match.group(1))

    # 3. Anchor tags (prioritize links mentioning samehadaku)
    preferred_anchors: list[str] = []
    other_anchors: list[str] = []
    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if href.startswith(("#", "javascript:", "mailto:")):
            continue
        text = anchor.get_text(" ", strip=True).lower()
        if _SAMEHADAKU_KEYWORD in href.lower() or _SAMEHADAKU_KEYWORD in text:
            preferred_anchors.append(href)
        else:
            other_anchors.append(href)

    for href in preferred_anchors:
        add(href)
    for href in other_anchors:
        add(href)

    # 4. Raw Samehadaku URLs anywhere in HTML/text/data attributes
    for match in _SAMEHADAKU_URL_RE.finditer(html or ""):
        add(match.group(0))

    # Also allow the base_url itself as a last-resort candidate if it serves WP JSON
    if base_origin and not _is_ignored_host(base_origin) and base_origin not in seen:
        candidates.append(base_origin)

    return candidates


def is_valid_wp_mirror(
    base_url: str,
    session: requests.Session,
    timeout: int = 15,
) -> bool:
    """Validate that ``base_url`` exposes a real WordPress REST API endpoint."""
    origin = normalize_origin(base_url)
    if not origin:
        return False

    for endpoint in ("/wp-json/wp/v2/posts?per_page=1", "/wp-json/wp/v2/episode?per_page=1"):
        url = f"{origin}{endpoint}"
        try:
            resp = session.get(
                url,
                headers={"Accept": "application/json", "Referer": f"{origin}/"},
                timeout=timeout,
                allow_redirects=True,
            )
        except TypeError:
            # Support simplified test fake sessions without headers kwarg
            try:
                resp = session.get(url, timeout=timeout, allow_redirects=True)
            except requests.RequestException as exc:
                logger.info("Mirror check error for %s: %s", url, exc)
                continue
        except requests.RequestException as exc:
            logger.info("Mirror check error for %s: %s", url, exc)
            continue

        if resp.status_code != 200:
            logger.info("Mirror check %s -> HTTP %d", url, resp.status_code)
            continue

        content_type = (resp.headers.get("Content-Type") or "").lower()
        if "html" in content_type:
            logger.info("Mirror check %s -> rejected HTML Content-Type (%s)", url, content_type)
            continue

        try:
            data = resp.json()
        except ValueError:
            logger.info("Mirror check %s -> invalid JSON", url)
            continue

        if isinstance(data, list):
            return True

    return False


def _fetch_html_with_playwright(entry_url: str, timeout: int = 30) -> str | None:
    """Optional Playwright stealth fallback when ENTRY_URL is JS/CF gated."""
    from src.parser import ensure_playwright_ready

    if not ensure_playwright_ready():
        logger.warning("Playwright not installed; skipping stealth fallback for %s", entry_url)
        return None
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.warning("Playwright not installed; skipping stealth fallback for %s", entry_url)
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
            page.goto(entry_url, wait_until="domcontentloaded", timeout=max(timeout, 45) * 1000)
            for _ in range(15):
                title = (page.title() or "").lower()
                if "just a moment" not in title and "attention required" not in title:
                    break
                page.wait_for_timeout(1000)
            page.wait_for_timeout(2000)
            html = page.content()
            final_url = page.url
            logger.info("Playwright ENTRY_URL loaded: final_url=%s title=%r", final_url, page.title())
            browser.close()
            final_origin = normalize_origin(final_url)
            entry_origin = normalize_origin(entry_url)
            if final_origin and final_origin != entry_origin:
                html = f'<meta http-equiv="refresh" content="0;url={final_origin}">\n{html}'
            return html
    except Exception as exc:
        logger.warning("Playwright fallback failed for %s: %s", entry_url, exc)
        return None


def _resolve_from_entry(
    entry_url: str,
    session: requests.Session,
    timeout: int,
    use_playwright_fallback: bool,
    playwright_fetcher: Callable[[str, int], str | None] | None = None,
) -> str | None:
    """Discover and validate a working mirror starting from ``entry_url``."""
    candidates: list[str] = []
    seen: set[str] = set()

    def enqueue(origin: str | None) -> None:
        if origin and origin not in seen:
            seen.add(origin)
            candidates.append(origin)

    # Step 1: Try HTTP GET on ENTRY_URL and inspect redirects + HTML
    try:
        resp = session.get(entry_url, timeout=timeout, allow_redirects=True)
        logger.info(
            "ENTRY_URL HTTP fetch: status=%d final_url=%s history=%d",
            resp.status_code,
            resp.url,
            len(resp.history),
        )
        for hist in resp.history:
            enqueue(normalize_origin(hist.headers.get("Location", "")))
        enqueue(normalize_origin(resp.url))
        if resp.text:
            for cand in extract_candidate_origins(resp.text, resp.url or entry_url):
                enqueue(cand)
    except requests.RequestException as exc:
        logger.warning("HTTP fetch for ENTRY_URL %s failed: %s", entry_url, exc)

    logger.info("ENTRY_URL HTTP candidates: %s", candidates)
    for cand in candidates:
        if is_valid_wp_mirror(cand, session, timeout=timeout):
            return cand

    # Step 2: Playwright stealth fallback if HTTP yielded no valid mirror
    if use_playwright_fallback:
        fetcher = playwright_fetcher or _fetch_html_with_playwright
        html = fetcher(entry_url, timeout)
        if html:
            pw_candidates = extract_candidate_origins(html, entry_url)
            logger.info("ENTRY_URL Playwright candidates: %s", pw_candidates)
            for cand in pw_candidates:
                if cand not in seen and is_valid_wp_mirror(cand, session, timeout=timeout):
                    return cand

    return None


def resolve_active_domain(
    entry_url: str,
    cached_base_url: str | None = None,
    base_site_override: str | None = None,
    session: requests.Session | None = None,
    timeout: int = 20,
    use_playwright_fallback: bool = True,
    playwright_fetcher: Callable[[str, int], str | None] | None = None,
) -> tuple[str, str]:
    """Resolve active Samehadaku domain.

    Returns:
        ``(resolved_origin, source)`` where ``source`` is one of
        ``"env_override"``, ``"cached_history"``, or ``"entry_url"``.

    Raises:
        RuntimeError: if no valid WordPress mirror can be found.
    """
    sess = session or requests.Session()

    # 1. Explicit manual override via BASE_SITE env var
    if base_site_override:
        origin = normalize_origin(base_site_override)
        if origin and is_valid_wp_mirror(origin, sess, timeout=timeout):
            logger.info("Using BASE_SITE override: %s", origin)
            return origin, "env_override"
        logger.warning("BASE_SITE override %s is invalid/unreachable; falling back", base_site_override)

    # 2. Cached active_base_url from history
    if cached_base_url:
        origin = normalize_origin(cached_base_url)
        if origin and is_valid_wp_mirror(origin, sess, timeout=timeout):
            logger.info("Using cached active_base_url: %s", origin)
            return origin, "cached_history"
        logger.warning("Cached mirror %s is dead/invalid; resolving from ENTRY_URL %s", cached_base_url, entry_url)

    # 3. Dynamic discovery from ENTRY_URL (+ optional Playwright fallback)
    discovered = _resolve_from_entry(
        entry_url=entry_url,
        session=sess,
        timeout=timeout,
        use_playwright_fallback=use_playwright_fallback,
        playwright_fetcher=playwright_fetcher,
    )
    if discovered:
        logger.info("Resolved active Samehadaku mirror from %s: %s", entry_url, discovered)
        return discovered, "entry_url"

    raise RuntimeError(
        f"Failed to resolve any valid Samehadaku mirror "
        f"(override={base_site_override!r}, cached={cached_base_url!r}, entry={entry_url!r})"
    )
