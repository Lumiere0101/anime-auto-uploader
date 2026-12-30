"""Unit tests for src/parser.py."""

from src.parser import (
    fetch_page_html_http,
    normalize_resolution,
    parse_pixeldrain_queues,
    parse_wp_post,
)


def test_normalize_resolution_aliases():
    assert normalize_resolution("MP4HD") == "720p"
    assert normalize_resolution("HD 720p") == "720p"
    assert normalize_resolution("FULLHD") == "1080p"
    assert normalize_resolution("FHD") == "1080p"
    assert normalize_resolution("1080p") == "1080p"
    assert normalize_resolution("360p") == "360p"
    assert normalize_resolution("480p") == "480p"


def test_parse_pixeldrain_queues_filters_and_prioritizes_mkv_over_mp4():
    html = """
    <div class="download-eps">
      <h3>MP4</h3>
      <ul>
        <li><strong>360p</strong> <a href="https://pixeldrain.com/u/low360">Pixeldrain</a></li>
        <li><strong>480p</strong> <a href="https://pixeldrain.com/u/low480">Pixeldrain</a></li>
        <li><strong>MP4HD</strong> <a href="https://pixeldrain.com/u/mp4hd720">Pixeldrain</a></li>
        <li><strong>FULLHD</strong> <a href="https://pixeldrain.com/u/mp4fhd10">Pixeldrain</a></li>
      </ul>
      <h3>MKV</h3>
      <ul>
        <li><strong>720p</strong> <a href="https://pixeldrain.com/u/mkv720aa">Pixeldrain</a>
            <a href="https://pixeldrain.com/u/mkv720bb">Alt</a></li>
        <li><strong>FHD</strong> <a href="https://pixeldrain.com/u/mkv1080a">Pixeldrain</a></li>
        <li><strong>720p</strong> <a href="https://pixeldrain.com/u/mp4hd720">DuplicateID</a></li>
      </ul>
    </div>
    """
    queues = parse_pixeldrain_queues(html, target_resolutions=("720p", "1080p"))
    assert set(queues.keys()) == {"720p", "1080p"}

    q720 = queues["720p"]
    assert [c.pd_id for c in q720] == ["mkv720aa", "mkv720bb", "mp4hd720"]
    assert q720[0].container == "mkv"
    assert q720[-1].container == "mp4"

    q1080 = queues["1080p"]
    assert [c.pd_id for c in q1080] == ["mkv1080a", "mp4fhd10"]
    assert q1080[0].container == "mkv"
    assert q1080[1].container == "mp4"


def test_parse_pixeldrain_queues_detects_mkv_heading_after_multiple_li():
    html = """
    <div class="download-eps">
      <p><b>MKV</b></p>
      <ul>
        <li><strong>360p</strong> <a href="https://pixeldrain.com/u/mkv360aa">Pixeldrain</a></li>
        <li><strong>480p</strong> <a href="https://pixeldrain.com/u/mkv480aa">Pixeldrain</a></li>
        <li><strong>720p</strong> <a href="https://pixeldrain.com/u/mkv720aa">Pixeldrain</a></li>
        <li><strong>1080p</strong> <a href="https://pixeldrain.com/u/mkv1080a">Pixeldrain</a></li>
      </ul>
      <p><b>MP4</b></p>
      <ul>
        <li><strong>MP4HD</strong> <a href="https://pixeldrain.com/u/mp4720aa">Pixeldrain</a></li>
        <li><strong>FULLHD</strong> <a href="https://pixeldrain.com/u/mp41080a">Pixeldrain</a></li>
      </ul>
    </div>
    """
    queues = parse_pixeldrain_queues(html, target_resolutions=("720p", "1080p"))
    assert queues["720p"][0].pd_id == "mkv720aa"
    assert queues["720p"][0].container == "mkv"
    assert queues["720p"][1].pd_id == "mp4720aa"
    assert queues["720p"][1].container == "mp4"
    assert queues["1080p"][0].pd_id == "mkv1080a"
    assert queues["1080p"][0].container == "mkv"


def test_parse_wp_post_skips_batch():
    batch_post = {
        "link": "https://samehadaku.casa/anime-batch/",
        "slug": "anime-batch",
        "title": {"rendered": "Anime Episode 1-12 Batch Subtitle Indonesia"},
        "content": {"rendered": ""},
    }
    assert parse_wp_post(batch_post) is None

    ep_post = {
        "link": "https://samehadaku.casa/anime-episode-5-5/",
        "slug": "anime-episode-5-5",
        "title": {"rendered": "Anime Episode 5.5 Subtitle Indonesia"},
        "content": {"rendered": "<p>content</p>"},
    }
    parsed = parse_wp_post(ep_post)
    assert parsed is not None
    assert parsed.episode_num == 5.5
    assert parsed.episode_label == "Episode 05.5"
    assert parsed.anime == "Anime"


def test_parse_wp_post_handles_episode_range_and_end_tag():
    range_post = {
        "link": "https://samehadaku.casa/monster-strike-meraxdeath-episode-1-2/",
        "slug": "monster-strike-meraxdeath-episode-1-2",
        "title": {"rendered": "Monster Strike: Mera×Death Episode 1-2"},
        "content": {"rendered": ""},
    }
    parsed = parse_wp_post(range_post)
    assert parsed is not None
    assert parsed.anime == "Monster Strike Mera×Death"
    assert parsed.anime_slug == "monster-strike-meraxdeath"
    assert parsed.episode_num == 1.0
    assert parsed.episode_label == "Episode 01-02"

    tantei_post = {
        "link": "https://samehadaku.casa/tantei-wa-mou-shindeiru-s2-episode-13-end/",
        "slug": "tantei-wa-mou-shindeiru-s2-episode-13-end",
        "title": {"rendered": "Tantei wa Mou, Shindeiru S2 Episode 13 [END]"},
        "content": {"rendered": ""},
    }
    parsed2 = parse_wp_post(tantei_post)
    assert parsed2 is not None
    assert parsed2.anime == "Tantei wa Mou, Shindeiru S2"
    assert parsed2.episode_num == 13.0
    assert parsed2.episode_label == "Episode 13"


def test_fetch_page_html_http_rejects_cloudflare_and_returns_valid_html():
    class _Resp:
        def __init__(self, status_code: int, text: str) -> None:
            self.status_code = status_code
            self.text = text

    class _Sess:
        def __init__(self, resp: _Resp) -> None:
            self._resp = resp

        def get(self, url: str, headers=None, timeout: int = 30, allow_redirects: bool = True):
            return self._resp

    ok_html = "<html><head><title>Episode</title></head><body><div class='download-eps'></div></body></html>"
    assert fetch_page_html_http("https://samehadaku.casa/ep-1/", session=_Sess(_Resp(200, ok_html))) == ok_html

    cf_html = "<html><head><title>Just a moment...</title></head><body>checking</body></html>"
    assert fetch_page_html_http("https://samehadaku.casa/ep-1/", session=_Sess(_Resp(200, cf_html))) is None
    assert fetch_page_html_http("https://samehadaku.casa/ep-1/", session=_Sess(_Resp(403, "forbidden"))) is None
