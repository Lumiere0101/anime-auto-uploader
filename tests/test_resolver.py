"""Unit tests for src/resolver.py (dynamic domain auto-resolver)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest
import requests

from src.resolver import extract_candidate_origins, is_valid_wp_mirror, resolve_active_domain


@dataclass
class FakeResponse:
    status_code: int = 200
    url: str = ""
    text: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    json_data: Any = None
    history: list[Any] = field(default_factory=list)

    def json(self) -> Any:
        if isinstance(self.json_data, Exception):
            raise self.json_data
        return self.json_data


class FakeSession:
    def __init__(self, routes: dict[str, FakeResponse | Exception]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    def get(self, url: str, timeout: int = 15, allow_redirects: bool = True) -> FakeResponse:
        self.calls.append(url)
        if url not in self.routes:
            raise requests.ConnectionError(f"Unrouted URL: {url}")
        result = self.routes[url]
        if isinstance(result, Exception):
            raise result
        return result


def test_resolve_via_http_redirect():
    redirect_hop = FakeResponse(
        status_code=302,
        headers={"Location": "https://samehadaku.casa/"},
    )
    session = FakeSession(
        {
            "https://samehadaku.care": FakeResponse(
                status_code=200,
                url="https://samehadaku.casa/",
                text="<html><title>Samehadaku</title></html>",
                headers={"Content-Type": "text/html"},
                history=[redirect_hop],
            ),
            "https://samehadaku.casa/wp-json/wp/v2/posts?per_page=1": FakeResponse(
                status_code=200,
                headers={"Content-Type": "application/json; charset=UTF-8"},
                json_data=[{"id": 1}],
            ),
        }
    )

    domain, source = resolve_active_domain(
        entry_url="https://samehadaku.care",
        session=session,
        use_playwright_fallback=False,
    )
    assert domain == "https://samehadaku.casa"
    assert source == "entry_url"


def test_resolve_via_meta_refresh():
    html = """
    <html><head>
      <meta http-equiv="refresh" content="0;url=https://v2.samehadaku.si/" />
    </head><body>Redirecting...</body></html>
    """
    session = FakeSession(
        {
            "https://samehadaku.care": FakeResponse(
                status_code=200,
                url="https://samehadaku.care",
                text=html,
                headers={"Content-Type": "text/html"},
            ),
            "https://v2.samehadaku.si/wp-json/wp/v2/posts?per_page=1": FakeResponse(
                status_code=404,
            ),
            "https://v2.samehadaku.si/wp-json/wp/v2/episode?per_page=1": FakeResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                json_data=[{"id": 42}],
            ),
        }
    )

    domain, source = resolve_active_domain(
        entry_url="https://samehadaku.care",
        session=session,
        use_playwright_fallback=False,
    )
    assert domain == "https://v2.samehadaku.si"
    assert source == "entry_url"


def test_resolve_via_anchor_link_prioritizes_samehadaku():
    html = """
    <html><body>
      <a href="https://facebook.com/samehadaku">FB</a>
      <a href="https://ads.example.com">Sponsor</a>
      <a href="https://v3.samehadaku.casa/home">Link Resmi Samehadaku</a>
    </body></html>
    """
    cands = extract_candidate_origins(html, "https://samehadaku.care")
    assert cands[0] == "https://v3.samehadaku.casa"
    assert "https://facebook.com" not in cands

    session = FakeSession(
        {
            "https://samehadaku.care": FakeResponse(
                status_code=200,
                url="https://samehadaku.care",
                text=html,
                headers={"Content-Type": "text/html"},
            ),
            "https://v3.samehadaku.casa/wp-json/wp/v2/posts?per_page=1": FakeResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                json_data=[],
            ),
        }
    )
    domain, source = resolve_active_domain(
        entry_url="https://samehadaku.care",
        session=session,
        use_playwright_fallback=False,
    )
    assert domain == "https://v3.samehadaku.casa"
    assert source == "entry_url"


def test_rejects_parked_domain_200_html():
    session = FakeSession(
        {
            "https://parked.example/wp-json/wp/v2/posts?per_page=1": FakeResponse(
                status_code=200,
                text="<html><body>Buy this domain!</body></html>",
                headers={"Content-Type": "text/html; charset=utf-8"},
                json_data=ValueError("not json"),
            ),
            "https://parked.example/wp-json/wp/v2/episode?per_page=1": FakeResponse(
                status_code=200,
                text="<html><body>Cloudflare challenge</body></html>",
                headers={"Content-Type": "text/html"},
                json_data=ValueError("not json"),
            ),
        }
    )
    assert is_valid_wp_mirror("https://parked.example", session=session) is False


def test_fallback_from_dead_cached_mirror_to_new_domain():
    session = FakeSession(
        {
            # Cached mirror is dead
            "https://v2.samehadaku.how/wp-json/wp/v2/posts?per_page=1": requests.ConnectionError("DNS fail"),
            "https://v2.samehadaku.how/wp-json/wp/v2/episode?per_page=1": requests.ConnectionError("DNS fail"),
            # Entry hub points to new mirror
            "https://samehadaku.care": FakeResponse(
                status_code=200,
                url="https://samehadaku.care",
                text='<script>window.location.href = "https://samehadaku.casa/";</script>',
                headers={"Content-Type": "text/html"},
            ),
            "https://samehadaku.casa/wp-json/wp/v2/posts?per_page=1": FakeResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                json_data=[{"id": 99}],
            ),
        }
    )

    domain, source = resolve_active_domain(
        entry_url="https://samehadaku.care",
        cached_base_url="https://v2.samehadaku.how",
        session=session,
        use_playwright_fallback=False,
    )
    assert domain == "https://samehadaku.casa"
    assert source == "entry_url"


def test_base_site_override_wins_when_valid():
    session = FakeSession(
        {
            "https://override.samehadaku.test/wp-json/wp/v2/posts?per_page=1": FakeResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                json_data=[{"id": 1}],
            ),
        }
    )
    domain, source = resolve_active_domain(
        entry_url="https://samehadaku.care",
        cached_base_url="https://cached.samehadaku.test",
        base_site_override="https://override.samehadaku.test/",
        session=session,
        use_playwright_fallback=False,
    )
    assert domain == "https://override.samehadaku.test"
    assert source == "env_override"


def test_playwright_fallback_when_http_blocked():
    session = FakeSession(
        {
            "https://samehadaku.care": FakeResponse(
                status_code=403,
                url="https://samehadaku.care",
                text="<html>Just a moment...</html>",
                headers={"Content-Type": "text/html"},
            ),
            "https://samehadaku.care/wp-json/wp/v2/posts?per_page=1": FakeResponse(status_code=403),
            "https://samehadaku.care/wp-json/wp/v2/episode?per_page=1": FakeResponse(status_code=403),
            "https://samehadaku.live/wp-json/wp/v2/posts?per_page=1": FakeResponse(
                status_code=200,
                headers={"Content-Type": "application/json"},
                json_data=[{"id": 7}],
            ),
        }
    )

    domain, source = resolve_active_domain(
        entry_url="https://samehadaku.care",
        session=session,
        use_playwright_fallback=True,
        playwright_fetcher=lambda _url, _timeout: '<a href="https://samehadaku.live">Enter Samehadaku</a>',
    )
    assert domain == "https://samehadaku.live"
    assert source == "entry_url"


def test_raises_when_no_valid_mirror_found():
    session = FakeSession(
        {
            "https://samehadaku.care": FakeResponse(
                status_code=200,
                url="https://samehadaku.care",
                text="<html>No links here</html>",
                headers={"Content-Type": "text/html"},
            ),
            "https://samehadaku.care/wp-json/wp/v2/posts?per_page=1": FakeResponse(status_code=503),
            "https://samehadaku.care/wp-json/wp/v2/episode?per_page=1": FakeResponse(status_code=503),
        }
    )
    with pytest.raises(RuntimeError, match="Failed to resolve"):
        resolve_active_domain(
            entry_url="https://samehadaku.care",
            session=session,
            use_playwright_fallback=False,
        )
