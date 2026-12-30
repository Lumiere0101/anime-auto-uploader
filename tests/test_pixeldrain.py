"""Unit tests for src/pixeldrain.py."""

from pathlib import Path

import pytest

from src.pixeldrain import (
    PixeldrainDeadLinkError,
    PixeldrainError,
    PixeldrainRateLimitError,
    PixeldrainTakedownError,
    RateLimitCircuitBreaker,
    download_file,
    fetch_file_info,
    infer_container,
    is_html_signature,
)


class _StreamResponse:
    def __init__(self, status_code: int, content_type: str, chunks: list[bytes], text: str = "") -> None:
        self.status_code = status_code
        self.headers = {"Content-Type": content_type}
        self._chunks = chunks
        self.text = text

    def __enter__(self) -> "_StreamResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def iter_content(self, chunk_size: int = 1024):
        yield from self._chunks


class _FakeSession:
    def __init__(self, resp: _StreamResponse) -> None:
        self._resp = resp

    def get(self, url: str, stream: bool = False, timeout: int = 60):
        return self._resp


def test_infer_container_prefers_filename_then_mime():
    assert infer_container(filename="ep01.mp4", mime_type="video/x-matroska") == "mp4"
    assert infer_container(filename="ep01.mkv", mime_type="video/mp4") == "mkv"
    assert infer_container(filename="ep01", mime_type="video/x-matroska") == "mkv"
    assert infer_container(filename="ep01", mime_type="video/mp4") == "mp4"
    assert infer_container(filename="ep01", mime_type="", fallback="mp4") == "mp4"


def test_is_html_signature():
    assert is_html_signature(b"  <!DOCTYPE html><html>") is True
    assert is_html_signature(b"<html><head></head></html>") is True
    assert is_html_signature(b"\x1aE\xdf\xa3\x9f\x42\x86\x81") is False


def test_download_file_rejects_html_payload_and_cleans_up(tmp_path: Path):
    dest = tmp_path / "video.mkv"
    session = _FakeSession(_StreamResponse(200, "application/octet-stream", [b"<html>error</html>"]))
    with pytest.raises(PixeldrainError, match="HTML error page"):
        download_file("abc12345", dest, session=session, min_bytes=1)
    assert not dest.exists()
    assert not dest.with_suffix(".mkv.part").exists()


def test_download_file_success(tmp_path: Path):
    dest = tmp_path / "video.mkv"
    payload = b"\x1aE\xdf\xa3" + (b"\x00" * 1024)
    session = _FakeSession(_StreamResponse(200, "video/x-matroska", [payload]))
    size = download_file("abc12345", dest, session=session, expected_size=len(payload), min_bytes=16)
    assert size == len(payload)
    assert dest.exists()


def test_dead_link_404_vs_rate_limit_429(tmp_path: Path):
    dest = tmp_path / "video.mkv"
    s404 = _FakeSession(_StreamResponse(404, "application/json", [], text='{"success":false,"value":"file_not_found"}'))
    with pytest.raises(PixeldrainDeadLinkError):
        fetch_file_info("dead1234", session=s404)
    with pytest.raises(PixeldrainDeadLinkError):
        download_file("dead1234", dest, session=s404)

    s429 = _FakeSession(_StreamResponse(429, "application/json", [], text='{"success":false,"value":"file_rate_limited"}'))
    with pytest.raises(PixeldrainRateLimitError):
        fetch_file_info("lim12345", session=s429)
    with pytest.raises(PixeldrainRateLimitError):
        download_file("lim12345", dest, session=s429)

    s451 = _FakeSession(
        _StreamResponse(
            451,
            "application/json",
            [],
            text='{"success":false,"value":"unavailable_for_legal_reasons","message":"takedown report"}',
        )
    )
    with pytest.raises(PixeldrainTakedownError):
        fetch_file_info("dmca1234", session=s451)
    with pytest.raises(PixeldrainTakedownError):
        download_file("dmca1234", dest, session=s451)
    assert issubclass(PixeldrainTakedownError, PixeldrainDeadLinkError)


def test_circuit_breaker_opens_on_3_consecutive_rate_limits():
    cb = RateLimitCircuitBreaker(threshold=3, base_backoff_seconds=2.0)
    assert cb.is_open is False

    opened1, delay1 = cb.record_rate_limit()
    assert opened1 is False and delay1 == 2.0

    opened2, delay2 = cb.record_rate_limit()
    assert opened2 is False and delay2 == 4.0

    # A successful download resets consecutive hits
    cb.record_success()
    assert cb.consecutive_hits == 0

    assert cb.record_rate_limit() == (False, 2.0)
    assert cb.record_rate_limit() == (False, 4.0)
    assert cb.record_rate_limit() == (True, 0.0)
    assert cb.is_open is True
    assert cb.total_hits == 5
