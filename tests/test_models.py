"""Unit tests for src/models.py."""

from src.models import (
    SCHEMA_VERSION,
    build_episode_folder,
    build_file_entry,
    build_output_filename,
    empty_history,
    extract_anime_slug,
    extract_anime_title,
    is_batch_post,
    parse_episode_info,
    url_to_slug,
)


def test_url_to_slug_domain_independent():
    a = url_to_slug("https://v2.samehadaku.how/hyouken-s2-episode-8/")
    b = url_to_slug("https://samehadaku.si/hyouken-s2-episode-8")
    assert a == b == "hyouken-s2-episode-8"


def test_parse_episode_info_integers_decimals_and_ova():
    assert parse_episode_info("Anime X Episode 8 Subtitle Indonesia") == (8.0, "Episode 08")
    assert parse_episode_info("Anime X Episode 8.5 Subtitle Indonesia") == (8.5, "Episode 08.5")
    assert parse_episode_info("Anime X Episode 100") == (100.0, "Episode 100")
    assert parse_episode_info("Anime X OVA") == (None, "OVA")
    assert parse_episode_info("Anime X OVA 2") == (2.0, "OVA 02")
    assert parse_episode_info("Anime X Special 3") == (3.0, "Special 03")


def test_parse_episode_info_ranges_and_guards():
    assert parse_episode_info("Monster Strike: Mera×Death Episode 1-2") == (1.0, "Episode 01-02")
    assert parse_episode_info(
        "Monster Strike: Mera×Death Episode 1-2 [END]",
        slug="monster-strike-meraxdeath-episode-1-2",
    ) == (1.0, "Episode 01-02")
    assert parse_episode_info("Anime X Episode 12-13 Subtitle Indonesia") == (12.0, "Episode 12-13")
    assert parse_episode_info("Anime X Ep 1+2") == (1.0, "Episode 01-02")
    assert parse_episode_info("Anime X Episode 1–2") == (1.0, "Episode 01-02")
    assert parse_episode_info("Anime X Episode 1 & 2") == (1.0, "Episode 01-02")
    assert parse_episode_info("Anime X Episode 100-101") == (100.0, "Episode 100-101")
    # Slug fallback when title lacks episode numbers
    assert parse_episode_info(
        "Monster Strike: Mera×Death",
        slug="monster-strike-meraxdeath-episode-1-2",
    ) == (1.0, "Episode 01-02")
    # False-positive guards (resolutions, years, decimals)
    assert parse_episode_info("Anime X Episode 1 - 720p") == (1.0, "Episode 01")
    assert parse_episode_info("Anime X Episode 12 - 1080p") == (12.0, "Episode 12")
    assert parse_episode_info("Anime X Episode 1 - 2026") == (1.0, "Episode 01")
    assert parse_episode_info("Anime X Episode 1.5 Subtitle Indonesia", slug="anime-x-episode-1-5") == (1.5, "Episode 01.5")
    assert parse_episode_info("Anime X Episode 5.5 Subtitle Indonesia", slug="anime-x-episode-5-5") == (5.5, "Episode 05.5")


def test_is_batch_post():
    assert is_batch_post(title="Anime X Episode 1-12 Batch Subtitle Indonesia") is True
    assert is_batch_post(slug="anime-x-batch-sub-indo") is True
    assert is_batch_post(title="Anime X Episode 8 Subtitle Indonesia", slug="anime-x-ep-8") is False


def test_extract_anime_title_and_slug():
    assert extract_anime_title("FX Senshi Kurumi-chan Episode 9 Subtitle Indonesia") == "FX Senshi Kurumi-chan"
    assert extract_anime_title("Spirit Circle Episode 7") == "Spirit Circle"
    assert extract_anime_slug("fx-senshi-kurumi-chan-episode-9") == "fx-senshi-kurumi-chan"
    assert extract_anime_slug("anime-x-episode-8-5") == "anime-x"
    assert extract_anime_slug("anime-x-ova") == "anime-x"


def test_build_folder_and_filename():
    folder = build_episode_folder("Anime: Test / S2", "Episode 08.5")
    assert folder == "Anime Test S2/Episode 08.5"
    fname = build_output_filename("Anime: Test / S2", "Episode 08.5", "1080p", "mp4")
    assert fname == "Anime Test S2 - Episode 08.5 [1080p].mp4"


def test_empty_history_schema_v2():
    doc = empty_history(active_base_url="https://samehadaku.casa", updated_at="2026-12-29T03:00:00+07:00")
    assert doc["schema_version"] == SCHEMA_VERSION == 2
    assert doc["active_base_url"] == "https://samehadaku.casa"
    assert doc["episodes"] == {}
    assert doc["seen_pd_ids"] == {}


def test_build_file_entry_with_and_without_drive_file_id():
    with_id = build_file_entry(
        filename="Anime - Episode 01 [1080p].mkv",
        container="mkv",
        pd_id="abc12345",
        size_bytes=524288000,
        downloaded_at="2026-12-29T10:00:00+07:00",
        drive_file_id="  1DriveFileIdXYZ  ",
    )
    assert with_id["drive_file_id"] == "1DriveFileIdXYZ"
    assert with_id["filename"] == "Anime - Episode 01 [1080p].mkv"
    assert with_id["size_bytes"] == 524288000

    without_id = build_file_entry(
        filename="Anime - Episode 01 [720p].mp4",
        container="mp4",
        pd_id="xyz98765",
        size_bytes=210000000,
        downloaded_at="2026-12-29T10:05:00+07:00",
        drive_file_id=None,
    )
    assert without_id["drive_file_id"] is None

    blank_id = build_file_entry(
        filename="Anime - Episode 01 [720p].mp4",
        container="mp4",
        pd_id="xyz98765",
        size_bytes=210000000,
        downloaded_at="2026-12-29T10:05:00+07:00",
        drive_file_id="   ",
    )
    assert blank_id["drive_file_id"] is None
