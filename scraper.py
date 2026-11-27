import asyncio, html, json, os, random, re, subprocess, time
from datetime import datetime, timedelta, timezone
import requests
from playwright.async_api import async_playwright

try:
    from playwright_stealth import stealth_async
except ImportError:
    from playwright_stealth import Stealth
    async def stealth_async(page):
        await Stealth().apply_stealth_async(page)

BASE_SITE = "https://v2.samehadaku.how"
RCLONE_REMOTE = os.getenv("RCLONE_REMOTE", "gdrive:Anime_MKV")
MAX_AGE_DAYS = int(os.getenv("MAX_AGE_DAYS", "90"))
MAX_FILES = int(os.getenv("MAX_FILES_PER_RUN", "60"))
WIB = timezone(timedelta(hours=7))
LOCAL_HIST, REMOTE_HIST = "download_history.json", f"{RCLONE_REMOTE}/download_history.json"
PD_RE = re.compile(r"pixeldrain\.com/(?:u|api/file)/([a-zA-Z0-9]+)")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"

def rclone(args, check=True):
    return subprocess.run(["rclone", *args], capture_output=True, text=True, check=check)

def pull_history():
    if rclone(["copyto", REMOTE_HIST, LOCAL_HIST], check=False).returncode == 0 and os.path.exists(LOCAL_HIST):
        try:
            return json.load(open(LOCAL_HIST, encoding="utf-8"))
        except Exception:
            pass
    return {}

def push_history(h):
    json.dump(h, open(LOCAL_HIST, "w", encoding="utf-8"), indent=2, ensure_ascii=False)
    rclone(["copyto", LOCAL_HIST, REMOTE_HIST])

def clean_name(s):
    return re.sub(r"\s+", " ", re.sub(r'[\\/*?:"<>|]', "_", s)).strip(" .") or "Uncategorized"

def get_anime(title):
    s = html.unescape(title).strip()
    s = re.sub(r"\b(?:episode|eps?\.?)\s*\d+.*$", "", s, flags=re.I)
    s = re.sub(r"\b(?:subtitle\s+indonesia|sub\s+indo|end|tamat)\b.*$", "", s, flags=re.I)
    return clean_name(re.sub(r"[\-\|:]+\s*$", "", s))

def get_ep(url="", title="", fname=""):
    for src, pat in [(url, r"(?:episode|eps?)[-_](\d{1,3}(?:[.-]\d{1,3})?)"), (title, r"\b(?:episode|eps?\.?)\s*(\d{1,3}(?:\.\d+)?)"), (fname, r"(?<![a-zA-Z0-9])(\d{1,3}(?:\.\d+)?)[-_\s]+(?:\d{3,4}p|4k)")]:
        m = re.search(pat, src or "", re.I)
        if m:
            raw = m.group(1)
            return f"Episode {int(raw.split('.')[0]):02d}.{raw.split('.')[1]}" if "." in raw else f"Episode {int(raw.split('-')[0]):02d}"
    m = re.search(r"\b(ova|oad|special|movie)\b", f"{url} {title} {fname}".lower())
    return f"Episode {m.group(1).upper()}" if m else "Episode Unknown"

def parse_pd_html(content):
    links = {}
    if not content or "pixeldrain" not in content.lower():
        return links
    for i, blk in enumerate(re.findall(r"<li[^>]*>(.*?)</li>", content, re.I | re.S)):
        if "pixeldrain" not in blk.lower():
            continue
        rm = re.search(r"(?<!\d)(360p|480p|720p|1080p|2160p|4k|fullhd)\b", re.sub(r"<[^>]+>", " ", blk), re.I)
        hm = re.search(r'href=["\']([^"\']*pixeldrain[^"\']*)["\']', blk, re.I)
        if rm and hm:
            k = "1080p" if rm.group(1).lower() == "fullhd" else rm.group(1).lower()
            links[f"{k}_alt{i}" if k in links else k] = html.unescape(hm.group(1))
    return links

def fetch_wp_api():
    after = (datetime.now(timezone.utc) - timedelta(days=MAX_AGE_DAYS)).strftime("%Y-%m-%dT%H:%M:%S")
    hdrs = {"User-Agent": UA, "Accept": "application/json", "Referer": f"{BASE_SITE}/"}
    for ep_path in ("posts", "episode"):
        eps, seen = [], set()
        print(f"[WP-API] Cek /wp-json/wp/v2/{ep_path}")
        for pg in range(1, 16):
            r = requests.get(f"{BASE_SITE}/wp-json/wp/v2/{ep_path}?per_page=100&page={pg}&after={after}", headers=hdrs, timeout=25)
            if r.status_code != 200:
                print(f"[WP-API] Stop page {pg} (HTTP {r.status_code})")
                break
            try:
                posts = r.json()
            except ValueError:
                print(f"[WP-API] Non-JSON di page {pg} (Cloudflare).")
                break
            if not isinstance(posts, list) or not posts:
                break
            for p in posts:
                url = (p.get("link") or "").strip().rstrip("/")
                title = html.unescape((p.get("title", {}).get("rendered") or "").strip())
                if not url or url in seen or ("episode" not in url.lower() and not re.search(r"\beps?\.?\s*\d+|episode\s*\d+", title, re.I)):
                    continue
                seen.add(url)
                eps.append({"anime": get_anime(title), "ep": get_ep(url, title), "title": title, "url": url, "pd": parse_pd_html(p.get("content", {}).get("rendered", ""))})
            if pg >= int(r.headers.get("X-WP-TotalPages", "1") or "1"):
                break
            time.sleep(0.6)
        if eps:
            return eps
    return []

def download_upload(pd_url, ep, res, hist):
    key = f"{ep['url']}|{res}"
    if key in hist:
        return "SKIPPED", None
    hdrs = {"User-Agent": UA}
    m = PD_RE.search(pd_url) or PD_RE.search(requests.head(pd_url, headers=hdrs, allow_redirects=True, timeout=15).url)
    if not m:
        raise ValueError(f"URL Pixeldrain tidak valid: {pd_url}")
    pid = m.group(1)
    hdrs["Referer"] = f"https://pixeldrain.com/u/{pid}"
    meta = requests.get(f"https://pixeldrain.com/api/file/{pid}/info", headers=hdrs, timeout=20).json()
    fname = clean_name(os.path.basename(meta.get("name") or f"{ep['anime']}_{res}.mkv"))
    size = int(meta.get("size", 0))
    ep_dir = get_ep(ep["url"], ep["title"], fname) if ep["ep"] == "Episode Unknown" else ep["ep"]
    dest = f"{RCLONE_REMOTE}/{ep['anime']}/{ep_dir}/{fname}"
    tmp = f"/tmp/{pid}_{fname}"
    print(f"    [{res}] [DOWNLOAD] {fname} ({size / 1048576:.2f} MB)")
    try:
        with requests.get(f"https://pixeldrain.com/api/file/{pid}?download", headers=hdrs, stream=True, timeout=(15, 90)) as r:
            if r.status_code != 200:
                raise RuntimeError(f"Pixeldrain HTTP {r.status_code}: {r.text[:150]}")
            got = 0
            with open(tmp, "wb") as f:
                for ch in r.iter_content(524288):
                    if ch:
                        f.write(ch)
                        got += len(ch)
        if size and got != size:
            raise IOError(f"Terpotong: {got}/{size}")
        rclone(["moveto", tmp, dest, "--drive-chunk-size", "32M"])
        print(f"    [{res}] [SUCCESS] -> {dest}")
        return "UPLOADED", {"anime": ep["anime"], "ep": ep_dir, "res": res, "file": fname, "pd_id": pid, "at": datetime.now(WIB).isoformat(timespec="seconds")}
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)

async def get_links_pw(page, ep):
    if ep.get("pd"):
        return ep["pd"]
    await page.goto(ep["url"], wait_until="domcontentloaded", timeout=60000)
    for _ in range(15):
        if "just a moment" not in (await page.title()).lower():
            break
        await page.wait_for_timeout(1000)
    return parse_pd_html(await page.content())

async def main():
    hist = pull_history()
    stats = {"UPLOADED": 0, "SKIPPED": 0, "FAILED": 0}
    eps = await asyncio.to_thread(fetch_wp_api)
    print(f"[INFO] Ditemukan {len(eps)} episode via WP-API (<= {MAX_AGE_DAYS} hari).")
    if not eps:
        print("[WARN] WP-API kosong/diblokir. Selesai.")
        return

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = await browser.new_context(user_agent=UA, extra_http_headers={"Referer": f"{BASE_SITE}/"})
        page = await ctx.new_page()
        await stealth_async(page)
        try:
            for ep in eps:
                if stats["UPLOADED"] >= MAX_FILES:
                    break
                ckey = f"{ep['url']}|__COMPLETE__"
                if ckey in hist:
                    stats["SKIPPED"] += 1
                    continue
                print(f"\n[PROCESS] {ep['anime']} | {ep['ep']}")
                links = await get_links_pw(page, ep)
                if not links:
                    continue
                fails, dirty = 0, False
                for res, url in links.items():
                    if stats["UPLOADED"] >= MAX_FILES:
                        break
                    try:
                        st, entry = await asyncio.to_thread(download_upload, url, ep, res, hist)
                        stats[st] += 1
                        if entry:
                            hist[f"{ep['url']}|{res}"] = entry
                            dirty = True
                    except Exception as e:
                        print(f"    [{res}] [ERROR] {e}")
                        fails += 1
                        stats["FAILED"] += 1
                    await asyncio.sleep(random.uniform(0.8, 1.4))
                if fails == 0 and {"360p", "480p", "720p", "1080p"}.issubset(links):
                    hist[ckey] = {"at": datetime.now(WIB).isoformat(timespec="seconds")}
                    dirty = True
                if dirty:
                    push_history(hist)
        finally:
            await browser.close()
    print(f"\n=== SELESAI === Uploaded: {stats['UPLOADED']} | Skipped: {stats['SKIPPED']} | Failed: {stats['FAILED']}")

if __name__ == "__main__":
    asyncio.run(main())