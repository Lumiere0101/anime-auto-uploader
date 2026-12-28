"""Unit tests for src/pixeldrain.py."""

from pathlib import Path

import pytest

from src.pixeldrain import PixeldrainError, download_file, infer_container, is_html_signature


class _StreamResponse:
    def __init__(self, status_code: int, content_type: str, chunks: list[bytes]) -> None:
        self.status_code = status_code
        self.headers = {"Content-Type": content_type}
        self._chunks = chunks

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
