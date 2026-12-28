# anime-auto-uploader (v2)

Clean rebuild of the Samehadaku → Pixeldrain → Google Drive automated uploader using **Schema v2**.

## Key Features
- **Dynamic Domain Auto-Resolver (`src/resolver.py`)**: Checks `BASE_SITE` (optional override) → cached `active_base_url` → `ENTRY_URL` (`https://samehadaku.care`) via HTTP redirects, meta refresh, JS redirects, and anchor parsing → Playwright stealth fallback. Validates mirrors against `/wp-json/wp/v2/posts?per_page=1` or `/wp-json/wp/v2/episode?per_page=1` returning HTTP 200 JSON list.
- **Focused Scraping Scope**: Only episodes from the last `MAX_AGE_DAYS` (default `7`, `Asia/Jakarta`), skips `batch` posts, targets only `TARGET_RESOLUTIONS` (default `720p,1080p`), prioritizes `MKV > MP4` with fallback queue (max 1 file per resolution).
- **Schema v2 & Drive Organization**:
  - `_meta/download_history.json` (with `schema_version: 2`, `active_base_url`, `episodes[slug]`, `seen_pd_ids`, `check_attempts`, `status`)
  - `_meta/last_run.json`
  - `_meta/backups/download_history_YYYY-MM-DD.json` (keeps latest 7)
  - `_INDEX.md` (mobile-friendly summary & catalog)
- **Safety Guards**: Time-budget stop (`MAX_RUNTIME_MINUTES=35` inside a `45`-minute job), `concurrency` lock, atomic JSON writes, HTML error-page detection, metadata-verified `.mkv`/`.mp4` extensions, and `finally` temp-file cleanup.

## Usage
```bash
# Preview archiving old Drive folders/history (safe dry-run by default)
python scripts/reset_drive.py

# Execute archive moves
python scripts/reset_drive.py --apply

# Run uploader in dry-run mode
python -m src.main --dry-run

# Run tests
pytest
```
