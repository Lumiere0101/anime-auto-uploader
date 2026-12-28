"""Unit tests for scripts/reset_drive.py."""

from scripts.reset_drive import ArchiveAction, build_archive_plan


def test_build_archive_plan_preserves_v2_meta_and_archives_legacy():
    entries = [
        {"Name": "_meta", "IsDir": True},
        {"Name": "_archive", "IsDir": True},
        {"Name": "_INDEX.md", "IsDir": False},
        {"Name": "FX Senshi Kurumi-chan", "IsDir": True},
        {"Name": "download_history.json", "IsDir": False},
        {"Name": "colab_download_history.json", "IsDir": False},
        {"Name": "notes.txt", "IsDir": False},
    ]
    plan = build_archive_plan(entries, remote="gdrive:Anime_MKV", archive_prefix="_archive/legacy_2026-12-29")
    assert plan == [
        ArchiveAction(
            src="gdrive:Anime_MKV/FX Senshi Kurumi-chan",
            dst="gdrive:Anime_MKV/_archive/legacy_2026-12-29/FX Senshi Kurumi-chan",
            is_dir=True,
        ),
        ArchiveAction(
            src="gdrive:Anime_MKV/download_history.json",
            dst="gdrive:Anime_MKV/_archive/legacy_2026-12-29/download_history.json",
            is_dir=False,
        ),
        ArchiveAction(
            src="gdrive:Anime_MKV/colab_download_history.json",
            dst="gdrive:Anime_MKV/_archive/legacy_2026-12-29/colab_download_history.json",
            is_dir=False,
        ),
    ]
