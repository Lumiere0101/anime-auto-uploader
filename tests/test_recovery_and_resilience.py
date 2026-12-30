"""Unit tests for partial recovery, HTTP 451 DMCA handling, Drive retry resilience, and HTTP-first page fetch."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from src.config import Config
from src.history import upload_history_bundle
from src.main import _collect_partial_recovery_posts, run
from src.parser import EpisodePost, PixeldrainCandidate
from src.pixeldrain import PixeldrainInfo, PixeldrainTakedownError
from src.rclone import RcloneError, RcloneRateLimitError


def _make_config(tmp_path: Path, **overrides) -> Config:
    base = dict(
        rclone_remote="gdrive:Anime_MKV",
        entry_url="https://samehadaku.care",
        base_site="https://samehadaku.casa",
        target_resolutions=("720p", "1080p"),
        max_age_days=7,
        partial_retry_days=21,
        max_files_per_run=10,
        max_runtime_minutes=10,
        max_check_attempts=8,
        max_api_pages=1,
        http_timeout=10,
        download_timeout=30,
        min_drive_free_gb=2.0,
        backup_keep_days=7,
        dry_run=False,
        use_playwright_fallback=True,
        work_dir=tmp_path / "work",
        timezone_name="Asia/Jakarta",
        request_user_agent="test-agent",
    )
    base.update(overrides)
    return Config(**base)


def test_collect_partial_recovery_posts_includes_aged_partial_and_skips_stale_or_complete():
    tz = ZoneInfo("Asia/Jakarta")
    now = datetime(2026, 12, 31, 1, 30, tzinfo=tz)
    history = {
        "schema_version": 2,
        "episodes": {
            "kyouran-reijou-nia-liston-episode-12": {
                "anime": "Kyouran Reijou Nia Liston",
                "anime_slug": "kyouran-reijou-nia-liston",
                "episode_num": 12.0,
                "episode_label": "Episode 12",
                "folder": "Kyouran Reijou Nia Liston/Episode 12",
                "source_url": "https://old-domain.example/kyouran-reijou-nia-liston-episode-12/",
                "status": "partial",
                "files": {"720p": {"downloaded_at": (now - timedelta(days=8)).isoformat()}},
                "check_attempts": 2,
                "last_checked_at": (now - timedelta(days=1)).isoformat(),
            },
            "too-old-partial-episode-1": {
                "anime": "Too Old",
                "anime_slug": "too-old",
                "episode_num": 1.0,
                "episode_label": "Episode 01",
                "status": "partial",
                "files": {},
                "check_attempts": 1,
                "last_checked_at": (now - timedelta(days=30)).isoformat(),
            },
            "already-complete-ep-1": {
                "anime": "Done",
                "status": "complete",
                "files": {"720p": {}, "1080p": {}},
                "check_attempts": 1,
                "last_checked_at": now.isoformat(),
            },
            "already-in-recent-ep-2": {
                "anime": "Recent",
                "status": "partial",
                "files": {},
                "check_attempts": 1,
                "last_checked_at": now.isoformat(),
            },
        },
    }

    posts = _collect_partial_recovery_posts(
        history=history,
        exclude_slugs={"already-in-recent-ep-2"},
        active_base_url="https://samehadaku.casa",
        max_check_attempts=8,
        partial_retry_days=21,
        now=now,
    )
    assert len(posts) == 1
    assert posts[0].slug == "kyouran-reijou-nia-liston-episode-12"
    # Uses active_base_url instead of stale old-domain.example
    assert posts[0].url == "https://samehadaku.casa/kyouran-reijou-nia-liston-episode-12/"


def test_run_prioritizes_new_episodes_recovers_aged_partial_and_uses_http_before_playwright(tmp_path: Path):
    cfg = _make_config(tmp_path)
    tz = ZoneInfo("Asia/Jakarta")
    now_str = datetime.now(tz).isoformat(timespec="seconds")

    initial_history = {
        "schema_version": 2,
        "active_base_url": "https://samehadaku.casa",
        "updated_at": now_str,
        "episodes": {
            "kyouran-reijou-nia-liston-episode-12": {
                "anime": "Kyouran Reijou Nia Liston",
                "anime_slug": "kyouran-reijou-nia-liston",
                "episode_num": 12.0,
                "episode_label": "Episode 12",
                "folder": "Kyouran Reijou Nia Liston/Episode 12",
                "source_url": "https://samehadaku.casa/kyouran-reijou-nia-liston-episode-12/",
                "status": "partial",
                "files": {
                    "720p": {
                        "filename": "Kyouran Reijou Nia Liston - Episode 12 [720p].mkv",
                        "container": "mkv",
                        "pd_id": "ukbTJ7GY",
                        "size_bytes": 100,
                        "downloaded_at": now_str,
                        "drive_file_id": "id720",
                    }
                },
                "check_attempts": 1,
                "last_checked_at": now_str,
                "completed_at": None,
            }
        },
        "seen_pd_ids": {"ukbTJ7GY": "kyouran-reijou-nia-liston-episode-12:720p"},
    }

    new_post = EpisodePost(
        slug="tantei-wa-mou-shindeiru-s2-episode-13-end",
        url="https://samehadaku.casa/tantei-wa-mou-shindeiru-s2-episode-13-end/",
        title="Tantei wa Mou, Shindeiru S2 Episode 13 [END]",
        anime="Tantei wa Mou, Shindeiru S2",
        anime_slug="tantei-wa-mou-shindeiru-s2",
        episode_num=13.0,
        episode_label="Episode 13",
        content_html="",  # Empty WP API HTML, just like live Samehadaku
        modified_at=None,
    )

    page_html_by_url = {
        new_post.url: """
            <div class="download-eps"><p><b>MKV</b></p><ul>
              <li><strong>720p</strong> <a href="https://pixeldrain.com/u/XaV9gcRq">Pixeldrain</a></li>
              <li><strong>1080p</strong> <a href="https://pixeldrain.com/u/XqUALoei">Pixeldrain</a></li>
            </ul></div>
        """,
        "https://samehadaku.casa/kyouran-reijou-nia-liston-episode-12/": """
            <div class="download-eps"><p><b>MKV</b></p><ul>
              <li><strong>720p</strong> <a href="https://pixeldrain.com/u/ukbTJ7GY">Pixeldrain</a></li>
              <li><strong>1080p</strong> <a href="https://pixeldrain.com/u/gzNEahFF">Pixeldrain</a></li>
            </ul></div>
        """,
    }

    upload_order: list[str] = []
    fake_rclone = MagicMock()
    fake_rclone.read_text.return_value = json.dumps(initial_history)
    fake_rclone.about.return_value = {"total": 100 * 1024**3, "used": 10 * 1024**3, "free": 90 * 1024**3, "trashed": 0}
    fake_rclone.get_file_id.return_value = "driveId123"
    fake_rclone.moveto.side_effect = lambda src, dest: upload_order.append(dest)

    captured: dict = {}

    def fake_upload_bundle(**kwargs):
        captured["history"] = kwargs["history"]
        captured["last_run"] = kwargs["last_run"]

    def fake_download(pd_id, dest_path, **kwargs):
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(b"video-data")
        return 10

    with (
        patch("src.main.RcloneClient", return_value=fake_rclone),
        patch("src.main.resolve_active_domain", return_value=("https://samehadaku.casa", "cached_history")),
        patch("src.main.fetch_recent_episodes", return_value=[new_post]),
        patch("src.main.fetch_page_html_http", side_effect=lambda url, **kw: page_html_by_url.get(url)),
        patch("src.main.fetch_page_html_playwright") as mock_pw,
        patch(
            "src.main.fetch_file_info",
            side_effect=lambda pd_id, **kw: PixeldrainInfo(
                pd_id=pd_id, name=f"{pd_id}.mkv", size_bytes=10, mime_type="video/x-matroska", container="mkv"
            ),
        ),
        patch("src.main.download_file", side_effect=fake_download),
        patch("src.main.upload_history_bundle", side_effect=fake_upload_bundle),
    ):
        rc = run(cfg)

    assert rc == 0
    # Playwright was NEVER launched because direct HTTP succeeded!
    mock_pw.assert_not_called()
    # New episode uploaded FIRST, then aged partial recovered
    assert len(upload_order) == 3
    assert "Tantei wa Mou, Shindeiru S2" in upload_order[0]
    assert "Tantei wa Mou, Shindeiru S2" in upload_order[1]
    assert "Kyouran Reijou Nia Liston" in upload_order[2]
    assert captured["history"]["episodes"]["kyouran-reijou-nia-liston-episode-12"]["status"] == "complete"
    assert captured["last_run"]["partials_recovered"] == 1
    assert captured["last_run"]["files_uploaded"] == 3
    assert captured["last_run"]["files_failed"] == 0


def test_dmca_451_does_not_inflate_files_failed_and_drive_rate_limit_preserves_check_attempts(tmp_path: Path):
    cfg = _make_config(tmp_path, use_playwright_fallback=False)
    dmca_post = EpisodePost(
        slug="kikansha-ep-12",
        url="https://samehadaku.casa/kikansha-ep-12/",
        title="Kikansha Episode 12",
        anime="Kikansha",
        anime_slug="kikansha",
        episode_num=12.0,
        episode_label="Episode 12",
        content_html="""
            <div class="download-eps"><p><b>MKV</b></p><ul>
              <li><strong>720p</strong> <a href="https://pixeldrain.com/u/dmca720a">Pixeldrain</a></li>
              <li><strong>1080p</strong> <a href="https://pixeldrain.com/u/dmca1080">Pixeldrain</a></li>
            </ul></div>
        """,
        modified_at=None,
    )
    rl_post = EpisodePost(
        slug="drive-rl-ep-1",
        url="https://samehadaku.casa/drive-rl-ep-1/",
        title="Drive RL Episode 1",
        anime="Drive RL",
        anime_slug="drive-rl",
        episode_num=1.0,
        episode_label="Episode 01",
        content_html="""
            <div class="download-eps"><p><b>MKV</b></p><ul>
              <li><strong>720p</strong> <a href="https://pixeldrain.com/u/mkv720aa">Pixeldrain</a></li>
            </ul><p><b>MP4</b></p><ul>
              <li><strong>MP4HD</strong> <a href="https://pixeldrain.com/u/mp4720bb">Pixeldrain</a></li>
            </ul></div>
        """,
        modified_at=None,
    )

    fake_rclone = MagicMock()
    fake_rclone.read_text.return_value = None
    fake_rclone.about.return_value = {"total": 100 * 1024**3, "used": 10 * 1024**3, "free": 90 * 1024**3, "trashed": 0}
    fake_rclone.moveto.side_effect = RcloneRateLimitError("403 rateLimitExceeded")

    downloaded_ids: list[str] = []

    def fake_download(pd_id, dest_path, **kwargs):
        downloaded_ids.append(pd_id)
        if pd_id.startswith("dmca"):
            raise PixeldrainTakedownError(f"HTTP 451 for {pd_id}")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(b"video-bytes")
        return 11

    captured: dict = {}

    def fake_upload_bundle(**kwargs):
        captured["history"] = kwargs["history"]
        captured["last_run"] = kwargs["last_run"]

    with (
        patch("src.main.RcloneClient", return_value=fake_rclone),
        patch("src.main.resolve_active_domain", return_value=("https://samehadaku.casa", "cached_history")),
        patch("src.main.fetch_recent_episodes", return_value=[dmca_post, rl_post]),
        patch(
            "src.main.fetch_file_info",
            side_effect=lambda pd_id, **kw: PixeldrainInfo(
                pd_id=pd_id, name=f"{pd_id}.mkv", size_bytes=11, mime_type="video/x-matroska", container="mkv"
            ),
        ),
        patch("src.main.download_file", side_effect=fake_download),
        patch("src.main.upload_history_bundle", side_effect=fake_upload_bundle),
    ):
        rc = run(cfg)

    assert rc == 0
    # DMCA 451 links count in dead_links_skipped, NOT files_failed
    assert captured["last_run"]["dead_links_skipped"] == 2
    # Only the 1 Drive rate-limit failure counted in files_failed; did NOT waste time downloading mp4720bb!
    assert captured["last_run"]["files_failed"] == 1
    assert "mp4720bb" not in downloaded_ids
    # kikansha check_attempts incremented normally, drive-rl check_attempts NOT burned on transient Drive error
    assert captured["history"]["episodes"]["kikansha-ep-12"]["check_attempts"] == 1
    assert captured["history"]["episodes"]["drive-rl-ep-1"]["check_attempts"] == 0


def test_upload_history_bundle_survives_optional_backup_failure(tmp_path: Path):
    fake_rclone = MagicMock()

    def copyto_side_effect(src, dest):
        if "/backups/" in dest:
            raise RcloneError("403 rateLimitExceeded on backup")

    fake_rclone.copyto.side_effect = copyto_side_effect

    upload_history_bundle(
        rclone=fake_rclone,
        history={"schema_version": 2, "episodes": {}, "seen_pd_ids": {}},
        last_run={"files_uploaded": 0, "files_failed": 0, "dead_links_skipped": 4},
        history_remote_path="gdrive:Anime_MKV/_meta/download_history.json",
        last_run_remote_path="gdrive:Anime_MKV/_meta/last_run.json",
        backups_remote_dir="gdrive:Anime_MKV/_meta/backups",
        index_remote_path="gdrive:Anime_MKV/_INDEX.md",
        work_dir=tmp_path,
        tz=ZoneInfo("Asia/Jakarta"),
        target_resolutions=("720p", "1080p"),
    )
    # Primary 3 files + 1 attempted backup = 4 calls, no exception raised
    assert fake_rclone.copyto.call_count == 4
    index_text = (tmp_path / "_INDEX.md").read_text(encoding="utf-8")
    assert "OK (0 uploaded, 4 dead/DMCA skipped)" in index_text


def test_fast_exit_skips_drive_metadata_rewrite_when_nothing_actionable(tmp_path: Path):
    cfg = _make_config(tmp_path, use_playwright_fallback=False)
    initial_history = {
        "schema_version": 2,
        "active_base_url": "https://samehadaku.casa",
        "updated_at": "2026-12-30T21:00:00+07:00",
        "episodes": {
            "already-done-ep-1": {
                "anime": "Already Done",
                "anime_slug": "already-done",
                "episode_num": 1.0,
                "episode_label": "Episode 01",
                "folder": "Already Done/Episode 01",
                "status": "complete",
                "files": {"720p": {}, "1080p": {}},
                "check_attempts": 1,
                "last_checked_at": "2026-12-30T21:00:00+07:00",
            }
        },
        "seen_pd_ids": {},
    }
    post = EpisodePost(
        slug="already-done-ep-1",
        url="https://samehadaku.casa/already-done-ep-1/",
        title="Already Done Episode 1",
        anime="Already Done",
        anime_slug="already-done",
        episode_num=1.0,
        episode_label="Episode 01",
        content_html="",
        modified_at=None,
    )

    fake_rclone = MagicMock()
    fake_rclone.read_text.return_value = json.dumps(initial_history)
    fake_rclone.about.return_value = {"total": 100 * 1024**3, "used": 10 * 1024**3, "free": 90 * 1024**3, "trashed": 0}

    with (
        patch("src.main.RcloneClient", return_value=fake_rclone),
        patch("src.main.resolve_active_domain", return_value=("https://samehadaku.casa", "cached_history")),
        patch("src.main.fetch_recent_episodes", return_value=[post]),
        patch("src.main.upload_history_bundle") as mock_upload_bundle,
    ):
        rc = run(cfg)

    assert rc == 0
    mock_upload_bundle.assert_not_called()
    assert fake_rclone.about.call_count == 1

