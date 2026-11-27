import asyncio
import html
import json
import os
import random
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
import requests
from playwright.async_api import async_playwright

try:
    from playwright_stealth import stealth_async
except ImportError:
    from playwright_stealth import Stealth
    async def stealth_async(page):
        await Stealth().apply_stealth_async(page)

BASE_SITE_URL = "https://v2.samehadaku.how"
BASE_LATEST_URL = f"{BASE_SITE_URL}/anime-terbaru/"
RCLONE_REMOTE = os.getenv("RCLONE_REMOTE", "gdrive:Anime_MKV")
GROUP_BY_RESOLUTION = False
STANDARD_MKV_RESOLUTIONS = {"360p", "480p", "720p", "1080p"}

MAX_AGE_DAYS = int(os.getenv("MAX_AGE_DAYS", "90"))
MAX_PAGES = int(os.getenv("MAX_PAGES", "80"))
MAX_WP_PAGES = int(os.getenv("MAX_WP_PAGES", "15"))
MAX_FILES_PER_RUN = int(os.getenv("MAX_FILES_PER_RUN", "60"))
MAX_CONSECUTIVE_OLD_PAGES = int(os.getenv("MAX_CONSECUTIVE_OLD_PAGES", "2"))
MAX_CONSECUTIVE_EMPTY_PAGES = int(os.getenv("MAX_CONSECUTIVE_EMPTY_PAGES", "2"))
CF_MAX_WAIT_SEC = int(os.getenv("CF_MAX_WAIT_SEC", "15"))
WIB = timezone(timedelta(hours=7))

LOCAL_HISTORY_FILE = "download_history.json"
REMOTE_HISTORY_PATH = f"{RCLONE_REMOTE}/download_history.json"
PIXELDRAIN_ID_REGEX = re.compile(r"pixeldrain\.com/(?:u|api/file)/([a-zA-Z0-9]+)")


def run_rclone(args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["rclone", *args], capture_output=True, text=True, check=check)


def pull_history() -> dict:
    res = run_rclone(["copyto", REMOTE_HISTORY_PATH, LOCAL_HISTORY_FILE], check=False)
    if res.returncode == 0 and os.path.exists(LOCAL_HISTORY_FILE):
        try:
            with open(LOCAL_HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def push_history(history: dict):
    with open(LOCAL_HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2, ensure_ascii=False)
    run_rclone(["copyto", LOCAL_HISTORY_FILE, REMOTE_HISTORY_PATH], check=True)


def normalize_url(url: str) -> str:
    return url.strip().rstrip("/")


def sanitize_folder_name(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]', "_", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned or "Uncategorized"


def extract_anime_name(raw_title: str) -> str:
    name = html.unescape(raw_title).strip()
    name = re.sub(r"\b(?:episode|eps?\.?)\s*\d+.*$", "", name, flags=re.I)
    name = re.sub(r"\b(?:subtitle\s+indonesia|sub\s+indo|end|tamat)\b.*$", "", name, flags=re.I)
    name = re.sub(r"[\-\|:]+\s*$", "", name)
    return sanitize_folder_name(name)


def format_episode_label(ep_num_raw: str) -> str:
    cleaned = ep_num_raw.strip()
    if "." in cleaned:
        major, minor = cleaned.split(".", 1)
        return f"Episode {int(major):02d}.{minor}"
    if "-" in cleaned:
        parts = cleaned.split("-", 1)
        if parts[1] == "5":
            return f"Episode {int(parts[0]):02d}.5"
        return f"Episode {int(parts[0]):02d}-{int(parts[1]):02d}"
    return f"Episode {int(cleaned):02d}"


def extract_episode_folder(ep_url: str = "", card_text: str = "", title: str = "", filename: str = "") -> str:
    if ep_url:
        m = re.search(r"(?:episode|eps?)[-_](\d{1,3}(?:[.-]\d{1,3})?)(?:\b|[-_/])", ep_url, re.I)
        if m:
            return format_episode_label(m.group(1))
    for src in (title, card_text):
        if not src:
            continue
        m = re.search(r"\b(?:episode|eps?\.?)\s*(\d{1,3}(?:\.\d+)?)\b", src, re.I)
        if m:
            return format_episode_label(m.group(1))
    if filename:
        m = re.search(r"(?<![a-zA-Z0-9])(\d{1,3}(?:\.\d+)?)[-_\s]+(?:\d{3,4}p|4k)", filename, re.I)
        if m:
            return format_episode_label(m.group(1))
    combined = f"{ep_url} {title} {filename}".lower()
    special = re.search(r"\b(ova|oad|special|movie)\b", combined)
    return f"Episode {special.group(1).upper()}" if special else "Episode Unknown"


def parse_is_within_days(date_text: str, max_days: int = MAX_AGE_DAYS):
    if not date_text:
        return None
    clean = date_text.strip().lower()
    clean = re.sub(r"^released\s+on\s*:\s*", "", clean, flags=re.I).strip()
    now = datetime.now(WIB)

    iso_match = re.search(r"\d{4}-\d{2}-\d{2}(?:[t ]\d{2}:\d{2}:\d{2})?", clean)
    if iso_match:
        try:
            dt = datetime.fromisoformat(clean.replace("z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=WIB)
            return (now - dt) <= timedelta(days=max_days)
        except ValueError:
            pass

    if any(k in clean for k in ("baru saja", "just now", "detik", "second", "menit", "minute", "jam", "hour", "today", "hari ini")):
        return True
    if any(k in clean for k in ("kemarin", "yesterday")):
        return max_days >= 1

    day_match = re.search(r"(\d+)\s*(hari|days?|d)\b", clean)
    if day_match:
        return int(day_match.group(1)) <= max_days

    week_match = re.search(r"(\d+)\s*(minggu|weeks?|w)\b", clean)
    if week_match:
        return (int(week_match.group(1)) * 7) <= max_days

    month_match = re.search(r"(\d+)\s*(bulan|months?|mo)\b", clean)
    if month_match:
        return (int(month_match.group(1)) * 30) <= max_days
    if re.search(r"\b(sebulan|a month)\b", clean):
        return 30 <= max_days

    if re.search(r"\b(tahun|years?)\b", clean):
        return False
    return None


def extract_pixeldrain_from_html(html_content: str) -> dict[str, str]:
    """Ekstrak link Pixeldrain MKV langsung dari HTML content WP API (tanpa Playwright)."""
    if not html_content or "pixeldrain" not in html_content.lower():
        return {}

    links = {}
    li_blocks = re.findall(r"<li[^>]*>(.*?)</li>", html_content, flags=re.I | re.S)
    for idx, block in enumerate(li_blocks):
        if "pixeldrain" not in block.lower():
            continue
        plain_text = re.sub(r"<[^>]+>", " ", block)
        res_match = re.search(r"(?<!\d)(360p|480p|720p|1080p|2160p|4k|fullhd)\b", plain_text, re.I)
        if not res_match:
            continue
        res_key = "1080p" if res_match.group(1).lower() == "fullhd" else res_match.group(1).lower()
        href_match = re.search(r'href=["\']([^"\']*pixeldrain[^"\']*)["\']', block, re.I)
        if href_match:
            if res_key in links:
                res_key = f"{res_key}_alt{idx}"
            links[res_key] = html.unescape(href_match.group(1))
    return links


def fetch_episodes_via_wp_api(max_days: int = MAX_AGE_DAYS) -> list[dict]:
    """Mengambil daftar episode via WordPress REST API untuk bypass pagination Cloudflare."""
    after_date = (datetime.now(timezone.utc) - timedelta(days=max_days)).strftime("%Y-%m-%dT%H:%M:%S")
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "application/json",
        "Referer": f"{BASE_SITE_URL}/",
    }

    endpoints = [
        f"{BASE_SITE_URL}/wp-json/wp/v2/posts",
        f"{BASE_SITE_URL}/wp-json/wp/v2/episode",
    ]

    for endpoint in endpoints:
        episodes, seen_urls = [], set()
        print(f"[WP-API] Mencoba endpoint: {endpoint}")

        for page_num in range(1, MAX_WP_PAGES + 1):
            url = f"{endpoint}?per_page=100&page={page_num}&after={after_date}"
            try:
                resp = requests.get(url, headers=headers, timeout=25)
            except Exception as e:
                print(f"[WP-API] Error request page {page_num}: {e}")
                break

            if resp.status_code != 200:
                print(f"[WP-API] Stop di page {page_num} (HTTP {resp.status_code})")
                break

            try:
                posts = resp.json()
            except ValueError:
                print(f"[WP-API] Respons bukan JSON di page {page_num} (kemungkinan Cloudflare).")
                break

            if not isinstance(posts, list) or not posts:
                break

            for post in posts:
                raw_link = (post.get("link") or "").strip()
                raw_title = html.unescape((post.get("title", {}).get("rendered") or "").strip())
                if not raw_link:
                    continue
                if "episode" not in raw_link.lower() and not re.search(r"\b(?:episode|eps?\.?)\s*\d+", raw_title, re.I):
                    continue

                ep_url = normalize_url(raw_link)
                if ep_url in seen_urls:
                    continue
                seen_urls.add(ep_url)

                content_html = post.get("content", {}).get("rendered") or ""
                inline_pd_links = extract_pixeldrain_from_html(content_html)

                episodes.append({
                    "anime_name": extract_anime_name(raw_title),
                    "episode_folder": extract_episode_folder(ep_url, "", raw_title),
                    "title": raw_title,
                    "card_text": "",
                    "url": ep_url,
                    "raw_url": raw_link,
                    "release_hint": post.get("date", ""),
                    "date_verified": True,
                    "inline_pd_links": inline_pd_links,
                })

            total_pages = int(resp.headers.get("X-WP-TotalPages", "1") or "1")
            print(f"[WP-API] Page {page_num}/{total_pages}: total terkumpul {len(episodes)} episode.")
            if page_num >= total_pages:
                break
            time.sleep(random.uniform(0.5, 1.0))

        if episodes:
            return episodes

    return []


def download_and_rclone_upload(pixeldrain_url: str, ep: dict, resolution: str, history: dict) -> tuple[str, dict | None]:
    history_key = f"{ep['url']}|{resolution}"
    if history_key in history:
        print(f"    [{resolution}] [SKIP-HISTORY] Sudah ada di riwayat.")
        return "SKIPPED", None

    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    match = PIXELDRAIN_ID_REGEX.search(pixeldrain_url)
    if not match:
        resolved = requests.head(pixeldrain_url, headers=headers, allow_redirects=True, timeout=15).url
        match = PIXELDRAIN_ID_REGEX.search(resolved)
    if not match:
        raise ValueError(f"URL Pixeldrain tidak valid: {pixeldrain_url}")

    pd_id = match.group(1)
    headers["Referer"] = f"https://pixeldrain.com/u/{pd_id}"

    info_resp = requests.get(f"https://pixeldrain.com/api/file/{pd_id}/info", headers=headers, timeout=20)
    info_resp.raise_for_status()
    meta = info_resp.json()

    raw_name = meta.get("name") or f"{ep['anime_name']}_{resolution}.mkv"
    filename = re.sub(r'[\\/*?:"<>|]', "_", os.path.basename(raw_name))
    expected_size = int(meta.get("size", 0))

    anime_folder = sanitize_folder_name(ep["anime_name"])
    ep_folder = ep["episode_folder"]
    if ep_folder == "Episode Unknown":
        ep_folder = extract_episode_folder(ep["url"], ep["card_text"], ep["title"], filename)
    ep_folder = sanitize_folder_name(ep_folder)

    subpath = f"{anime_folder}/{ep_folder}/{resolution}" if GROUP_BY_RESOLUTION else f"{anime_folder}/{ep_folder}"
    remote_dest = f"{RCLONE_REMOTE}/{subpath}/{filename}"
    tmp_path = os.path.join("/tmp", f"{pd_id}_{filename}")

    print(f"    [{resolution}] [DOWNLOAD] {filename} ({expected_size / (1024 * 1024):.2f} MB)")
    downloaded = 0
    start_time = time.time()

    try:
        with requests.get(f"https://pixeldrain.com/api/file/{pd_id}?download", headers=headers, stream=True, timeout=(15, 90)) as r:
            if r.status_code != 200:
                raise RuntimeError(f"Pixeldrain HTTP {r.status_code}: {r.text[:180]}")
            with open(tmp_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=512 * 1024):
                    if chunk:
                        f.write(chunk)
                        downloaded += len(chunk)

        elapsed = max(time.time() - start_time, 0.1)
        speed = (downloaded / (1024 * 1024)) / elapsed
        print(f"    [{resolution}] [DOWNLOADED] {speed:.2f} MB/s -> Uploading via rclone...")

        if expected_size and downloaded != expected_size:
            raise IOError(f"Download terpotong: {downloaded}/{expected_size} bytes")

        run_rclone(["moveto", tmp_path, remote_dest, "--drive-chunk-size", "32M"], check=True)
        print(f"    [{resolution}] [SUCCESS] -> {remote_dest}")

        return "UPLOADED", {
            "anime": anime_folder,
            "episode": ep_folder,
            "resolution": resolution,
            "filename": filename,
            "pd_id": pd_id,
            "downloaded_at": datetime.now(WIB).isoformat(timespec="seconds"),
        }
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


async def wait_for_cloudflare(page, max_wait_sec: int = CF_MAX_WAIT_SEC) -> bool:
    for _ in range(max_wait_sec):
        title = (await page.title()).lower()
        if "just a moment" not in title and "attention required" not in title:
            return True
        await page.wait_for_timeout(1000)
    return False


async def go_to_next_page(page, next_url: str) -> bool:
    next_btn = page.locator("a.next, a.nextpostslink, .pagination a[rel='next'], a:has-text('»')").first
    if await next_btn.count() > 0:
        try:
            await next_btn.scroll_into_view_if_needed()
            await asyncio.sleep(random.uniform(0.5, 1.2))
            await next_btn.click(timeout=15000)
            await page.wait_for_load_state("domcontentloaded", timeout=30000)
            return await wait_for_cloudflare(page)
        except Exception as e:
            print(f"[WARN] Klik pagination gagal, fallback ke goto(): {e}")

    await page.goto(next_url, wait_until="domcontentloaded", timeout=60000)
    return await wait_for_cloudflare(page)


async def extract_cards_from_page(page) -> tuple[list[dict], str]:
    raw_items = await page.evaluate(
        """() => {
            const ignoredHref = (href) => {
                if (!href) return true;
                const h = href.trim().toLowerCase();
                if (!h || h.startsWith("#") || h.startsWith("javascript:")) return true;
                if (h.includes("/anime-terbaru") || h.includes("/page/") || h.includes("/jadwal") || h.includes("/bookmark") || h.includes("/list-anime")) return true;
                return false;
            };

            const candidates = [];
            const seenCards = new Set();
            const anchors = Array.from(document.querySelectorAll("a[href]"));

            for (const a of anchors) {
                const href = a.getAttribute("href") || "";
                if (ignoredHref(href)) continue;

                let card = a.closest("article, li, .animposx, .dtla, .bx, .item, .post, .grid-item");
                if (!card) {
                    let p = a.parentElement;
                    for (let step = 0; step < 4 && p; step++) {
                        const txt = (p.innerText || "").trim();
                        if (/released\s+on\s*:/i.test(txt) && /episode/i.test(txt)) {
                            card = p;
                            break;
                        }
                        p = p.parentElement;
                    }
                }
                if (!card || seenCards.has(card)) continue;

                const cardText = (card.innerText || "").trim();
                if (!cardText) continue;
                const hasEp = /\b(?:episode|eps?\.?\s*\d+|ova|oad|special|movie)\b/i.test(cardText) || /episode[-_]\d+/i.test(href);
                if (!hasEp) continue;

                seenCards.add(card);
                const titleEl = card.querySelector("h2 a, h3 a, .entry-title a, .tt a, .title a, a[title]");
                const rawTitle = ((titleEl ? (titleEl.innerText || titleEl.getAttribute("title")) : (a.getAttribute("title") || a.innerText)) || "").trim();
                const linkHref = (titleEl ? titleEl.getAttribute("href") : href) || href;

                candidates.push({
                    title: rawTitle,
                    raw_url: linkHref,
                    card_text: cardText
                });
            }
            return candidates;
        }"""
    )
    if raw_items:
        return raw_items, "smart-card-detector"

    fallback_loc = page.locator("div.post-show ul li, article.animpost, div.animposx")
    cnt = await fallback_loc.count()
    fallback_items = []
    for i in range(cnt):
        el = fallback_loc.nth(i)
        a = el.locator("h2.entry-title a, .dtla h2 a, a[href]").first
        if await a.count() == 0:
            continue
        href = await a.get_attribute("href") or ""
        title = ((await a.inner_text()).strip() or (await a.get_attribute("title") or "")).strip()
        txt = (await el.inner_text()).strip()
        if href and txt:
            fallback_items.append({"title": title, "raw_url": href, "card_text": txt})
    return fallback_items, "fallback-locator"


async def scrape_all_recent_episodes(page) -> list[dict]:
    episodes, seen_urls = [], set()
    consecutive_old_pages = 0
    consecutive_empty_pages = 0

    for page_num in range(1, MAX_PAGES + 1):
        target_url = BASE_LATEST_URL if page_num == 1 else f"{BASE_LATEST_URL}page/{page_num}/"
        print(f"[SCAN] Halaman {page_num}: {target_url}")

        try:
            if page_num == 1:
                await page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
                passed = await wait_for_cloudflare(page)
            else:
                passed = await go_to_next_page(page, target_url)
        except Exception as e:
            print(f"[WARN] Gagal membuka halaman {page_num}: {e}")
            consecutive_empty_pages += 1
            if consecutive_empty_pages >= MAX_CONSECUTIVE_EMPTY_PAGES:
                break
            continue

        if not passed:
            print(f"[WARN] Halaman {page_num} tertahan Cloudflare lebih dari {CF_MAX_WAIT_SEC} detik.")
            consecutive_empty_pages += 1
            if consecutive_empty_pages >= MAX_CONSECUTIVE_EMPTY_PAGES:
                break
            continue

        await page.wait_for_timeout(1500)
        try:
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight * 0.45)")
            await page.wait_for_timeout(700)
        except Exception:
            pass

        items, mode = await extract_cards_from_page(page)
        count = len(items)
        if count == 0:
            consecutive_empty_pages += 1
            if consecutive_empty_pages >= MAX_CONSECUTIVE_EMPTY_PAGES:
                break
            continue

        consecutive_empty_pages = 0
        print(f"[DEBUG] Halaman {page_num}: {count} item via '{mode}'.")

        old_items = 0
        for item in items:
            raw_url = item["raw_url"]
            title = item["title"]
            card_text = item["card_text"]
            if not raw_url:
                continue

            if raw_url.startswith("/"):
                raw_url = f"{BASE_SITE_URL}{raw_url}"
            ep_url = normalize_url(raw_url)
            if ep_url in seen_urls:
                continue

            release_line = next(
                (ln.strip() for ln in card_text.splitlines() if re.search(r"(released\s+on|yang lalu|ago|hari|jam|menit|minggu|bulan|202\d)", ln, re.I)),
                "",
            )
            is_recent = parse_is_within_days(release_line, MAX_AGE_DAYS)
            if is_recent is False:
                old_items += 1
                continue

            seen_urls.add(ep_url)
            episodes.append({
                "anime_name": extract_anime_name(title),
                "episode_folder": extract_episode_folder(ep_url, card_text, title),
                "title": title,
