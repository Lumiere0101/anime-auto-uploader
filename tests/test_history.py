"""Unit tests for src/history.py."""

import json
from pathlib import Path

from src.history import (
    atomic_write_json,
    build_index_markdown,
    format_size_human,
    parse_history_text,
    prune_backup_names,
)


def test_parse_history_text_resets_old_schema_version():
    old_doc = json.dumps({"https://v2.samehadaku.how/ep-1/|720p": {"anime": "X"}})
    parsed = parse_history_text(old_doc)
    assert parsed["schema_version"] == 2
    assert parsed["episodes"] == {}
    assert parsed["active_base_url"] is None


def test_atomic_write_json(tmp_path: Path):
    target = tmp_path / "_meta" / "download_history.json"
    atomic_write_json(target, {"schema_version": 2, "active_base_url": "https://samehadaku.casa"})
    loaded = json.loads(target.read_text(encoding="utf-8"))
    assert loaded["schema_version"] == 2
    assert loaded["active_base_url"] == "https://samehadaku.casa"


def test_prune_backup_names_keeps_latest_7():
    names = [f"download_history_2026-12-{day:02d}.json" for day in range(1, 11)]
    names.append("other_file.txt")
    to_delete = prune_backup_names(names, keep_days=7)
    assert to_delete == [
        "download_history_2026-12-01.json",
        "download_history_2026-12-02.json",
        "download_history_2026-12-03.json",
    ]


def test_build_index_markdown():
    gib = 1024 ** 3
    history = {
        "schema_version": 2,
        "active_base_url": "https://samehadaku.casa",
        "episodes": {
            "anime-a-episode-8": {
                "anime": "Anime A",
                "episode_num": 8.0,
                "episode_label": "Episode 08",
                "status": "complete",
                "completed_at": "2026-12-29T03:00:00+07:00",
                "files": {
                    "720p": {
                        "container": "mkv",
                        "size_bytes": 150 * 1024 * 1024,
                        "downloaded_at": "2026-12-29T02:55:00+07:00",
                    },
                    "1080p": {
                        "container": "mp4",
                        "size_bytes": 320 * 1024 * 1024,
                        "downloaded_at": "2026-12-29T03:00:00+07:00",
                    },
                },
            }
        },
    }
    md = build_index_markdown(
        history,
        generated_at="2026-12-29T03:10:00+07:00",
        last_run={"files_uploaded": 2, "files_failed": 0, "stopped_by_rate_limit": True},
        drive_info={"total": 15 * gib, "used": 13.5 * gib, "free": int(1.5 * gib)},
        min_drive_free_gb=2.0,
    )
    assert "# Anime Auto-Uploader Dashboard" in md
    assert "https://samehadaku.casa" in md
    assert "1.50 GB" in md
    assert "PERHATIAN" in md
    assert "Low Google Drive Space" in md
    assert "Pixeldrain Rate-Limit Circuit Breaker Open" in md
    assert "## Latest Uploads (7 Days)" in md
    assert "## Catalog by Anime" in md
    assert "Anime A" in md
    assert "Episode 08" in md
    assert "MKV" in md
    assert "MP4" in md
    assert format_size_human(150 * 1024 * 1024) == "150.0 MB"
