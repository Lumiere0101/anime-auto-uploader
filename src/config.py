"""Environment-driven configuration for anime-auto-uploader."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_resolutions(value: str | None) -> tuple[str, ...]:
    if not value:
        return ("720p", "1080p")
    items = [item.strip().lower() for item in value.split(",") if item.strip()]
    # Preserve order while deduplicating
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return tuple(result) if result else ("720p", "1080p")


@dataclass(frozen=True)
class Config:
    """Runtime settings loaded from environment variables."""

    entry_url: str = "https://samehadaku.care"
    base_site: str | None = None
    rclone_remote: str = "gdrive:Anime_MKV"
    max_age_days: int = 7
    max_files_per_run: int = 60
    max_runtime_minutes: int = 35
    max_check_attempts: int = 8
    max_api_pages: int = 15
    partial_retry_days: int = 21
    min_drive_free_gb: float = 2.0
    target_resolutions: tuple[str, ...] = ("720p", "1080p")
    timezone_name: str = "Asia/Jakarta"
    backup_keep_days: int = 7
    dry_run: bool = False
    use_playwright_fallback: bool = True
    work_dir: Path = field(default_factory=lambda: Path("tmp"))
    http_timeout: int = 30
    download_timeout: int = 600
    request_user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)

    @property
    def meta_remote_dir(self) -> str:
        return f"{self.rclone_remote.rstrip('/')}/_meta"

    @property
    def history_remote_path(self) -> str:
        return f"{self.meta_remote_dir}/download_history.json"

    @property
    def last_run_remote_path(self) -> str:
        return f"{self.meta_remote_dir}/last_run.json"

    @property
    def backups_remote_dir(self) -> str:
        return f"{self.meta_remote_dir}/backups"

    @property
    def index_remote_path(self) -> str:
        return f"{self.rclone_remote.rstrip('/')}/_INDEX.md"

    @classmethod
    def from_env(cls) -> "Config":
        base_site_raw = os.getenv("BASE_SITE", "").strip()
        return cls(
            entry_url=os.getenv("ENTRY_URL", "https://samehadaku.care").strip().rstrip("/"),
            base_site=base_site_raw.rstrip("/") if base_site_raw else None,
            rclone_remote=os.getenv("RCLONE_REMOTE", "gdrive:Anime_MKV").strip().rstrip("/"),
            max_age_days=int(os.getenv("MAX_AGE_DAYS", "7")),
            max_files_per_run=int(os.getenv("MAX_FILES_PER_RUN", "60")),
            max_runtime_minutes=int(os.getenv("MAX_RUNTIME_MINUTES", "35")),
            max_check_attempts=int(os.getenv("MAX_CHECK_ATTEMPTS", "8")),
            max_api_pages=int(os.getenv("MAX_API_PAGES", "15")),
            partial_retry_days=int(os.getenv("PARTIAL_RETRY_DAYS", "21")),
            min_drive_free_gb=float(os.getenv("MIN_DRIVE_FREE_GB", "2.0")),
            target_resolutions=_parse_resolutions(os.getenv("TARGET_RESOLUTIONS", "720p,1080p")),
            timezone_name=os.getenv("TIMEZONE", "Asia/Jakarta").strip() or "Asia/Jakarta",
            backup_keep_days=int(os.getenv("BACKUP_KEEP_DAYS", "7")),
            dry_run=_parse_bool(os.getenv("DRY_RUN"), default=False),
            use_playwright_fallback=_parse_bool(
                os.getenv("USE_PLAYWRIGHT_FALLBACK"), default=True
            ),
            work_dir=Path(os.getenv("WORK_DIR", "tmp")),
            http_timeout=int(os.getenv("HTTP_TIMEOUT", "30")),
            download_timeout=int(os.getenv("DOWNLOAD_TIMEOUT", "600")),
        )
