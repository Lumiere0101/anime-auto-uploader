"""Unit tests verifying main.run() stores drive_file_id in download_history.json."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from src.config import Config
from src.main import run
from src.parser import EpisodePost, PixeldrainCandidate
from src.pixeldrain import PixeldrainInfo


def _make_config(tmp_path: Path) -> Config:
    return Config(
        rclone_remote="gdrive:Anime_MKV",
        entry_url="https://samehadaku.how/",
        base_site="https://samehadaku.how",
        target_resolutions=("720p", "1080p"),
        max_age_days=7,
        max_files_per_run=5,
        max_runtime_minutes=10,
        max_check_attempts=3,
        max_api_pages=1,
        http_timeout=10,
        download_timeout=30,
        min_drive_free_gb=2.0,
        backup_keep_days=7,
        dry_run=False,
        use_playwright_fallback=False,
        work_dir=tmp_path / "work",
        timezone_name="Asia/Jakarta",
        request_user_agent="test-agent",
    )


def test_run_records_drive_file_id_and_handles_null(tmp_path: Path):
    cfg = _make_config(tmp_path)
    post = EpisodePost(
        slug="sample-anime-episode-1",
        url="https://samehadaku.how/sample-anime-episode-1/",
        title="Sample Anime Episode 1 Subtitle Indonesia",
        anime="Sample Anime",
        anime_slug="sample-anime",
        episode_num=1.0,
        episode_label="Episode 01",
        content_html="<html></html>",
        modified_at=None,
    )
    queues = {
        "720p": [PixeldrainCandidate(pd_id="pd720aaa", url="https://pixeldrain.com/u/pd720aaa", resolution="720p", container="mkv")],
        "1080p": [PixeldrainCandidate(pd_id="pd1080bb", url="https://pixeldrain.com/u/pd1080bb", resolution="1080p", container="mp4")],
    }

    fake_rclone = MagicMock()
    fake_rclone.read_text.return_value = None
    fake_rclone.about.return_value = {"total": 15 * 1024**3, "used": 1024**3, "free": 14 * 1024**3, "trashed": 0}
    # First upload (720p) resolves Drive ID, second upload (1080p) returns None (backward-compatible)
    fake_rclone.get_file_id.side_effect = ["1DriveIdFor720p", None]

    captured_history: dict = {}

    def fake_upload_bundle(**kwargs):
        captured_history.update(kwargs["history"])

    def fake_download(pd_id, dest_path, **kwargs):
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(b"video-bytes")
        return 11

    with (
        patch("src.main.RcloneClient", return_value=fake_rclone),
        patch("src.main.resolve_active_domain", return_value=("https://samehadaku.how", "override")),
        patch("src.main.fetch_recent_episodes", return_value=[post]),
        patch("src.main.parse_pixeldrain_queues", return_value=queues),
        patch(
            "src.main.fetch_file_info",
            side_effect=[
                PixeldrainInfo(pd_id="pd720aaa", name="ep1_720.mkv", size_bytes=11, mime_type="video/x-matroska", container="mkv"),
                PixeldrainInfo(pd_id="pd1080bb", name="ep1_1080.mp4", size_bytes=11, mime_type="video/mp4", container="mp4"),
            ],
        ),
        patch("src.main.download_file", side_effect=fake_download),
        patch("src.main.upload_history_bundle", side_effect=fake_upload_bundle),
    ):
        rc = run(cfg)

    assert rc == 0
    files = captured_history["episodes"]["sample-anime-episode-1"]["files"]
    assert files["720p"]["drive_file_id"] == "1DriveIdFor720p"
    assert files["1080p"]["drive_file_id"] is None
    assert fake_rclone.get_file_id.call_count == 2
