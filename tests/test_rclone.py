"""Unit tests for src/rclone.py and Drive quota guard."""

from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

import pytest

from src.main import is_drive_space_sufficient
from src.rclone import (
    UPLOAD_TRANSFER_FLAGS,
    RcloneClient,
    RcloneError,
    RcloneRateLimitError,
    is_transient_rclone_error,
)

GIB = 1024 ** 3


def test_rclone_about_normal_quota():
    payload = json.dumps({"total": 15 * GIB, "used": 10 * GIB, "free": 5 * GIB, "trashed": 0})
    fake_proc = subprocess.CompletedProcess(args=["rclone"], returncode=0, stdout=payload, stderr="")
    client = RcloneClient()
    with patch("subprocess.run", return_value=fake_proc) as mock_run:
        info = client.about("gdrive:Anime_MKV")
    assert info == {"total": 15 * GIB, "used": 10 * GIB, "free": 5 * GIB, "trashed": 0}
    called_cmd = mock_run.call_args[0][0]
    assert called_cmd == ["rclone", "about", "gdrive:", "--json"]


def test_rclone_about_shared_drive_with_none_free():
    payload = json.dumps({"used": 4 * GIB, "free": None})
    fake_proc = subprocess.CompletedProcess(args=["rclone"], returncode=0, stdout=payload, stderr="")
    client = RcloneClient()
    with patch("subprocess.run", return_value=fake_proc):
        info = client.about("gdrive:Anime_MKV")
    assert info["used"] == 4 * GIB
    assert info["total"] is None
    assert info["free"] is None


def test_rclone_about_handles_failure_gracefully():
    fake_proc = subprocess.CompletedProcess(args=["rclone"], returncode=1, stdout="", stderr="unsupported")
    client = RcloneClient()
    with patch("subprocess.run", return_value=fake_proc):
        info = client.about("gdrive:Anime_MKV")
    assert info == {"total": None, "used": None, "free": None, "trashed": None}


def test_min_drive_free_gb_guard():
    assert is_drive_space_sufficient({"free": int(1.5 * GIB)}, min_free_gb=2.0) is False
    assert is_drive_space_sufficient({"free": int(2.5 * GIB)}, min_free_gb=2.0) is True
    assert is_drive_space_sufficient({"free": None}, min_free_gb=2.0) is True
    assert is_drive_space_sufficient(None, min_free_gb=2.0) is True


def test_upload_commands_include_hardened_transfer_flags():
    fake_proc = subprocess.CompletedProcess(args=["rclone"], returncode=0, stdout="", stderr="")
    client = RcloneClient()
    with patch("subprocess.run", return_value=fake_proc) as mock_run:
        client.moveto("tmp/a.mkv", "gdrive:Anime_MKV/a.mkv")
        moveto_cmd = mock_run.call_args[0][0]
        client.copyto("tmp/meta.json", "gdrive:Anime_MKV/_meta/meta.json")
        copyto_cmd = mock_run.call_args[0][0]

    for cmd in (moveto_cmd, copyto_cmd):
        for flag in UPLOAD_TRANSFER_FLAGS:
            assert flag in cmd
    assert "--drive-chunk-size" in moveto_cmd and "64M" in moveto_cmd
    assert "--drive-pacer-min-sleep" in moveto_cmd and "100ms" in moveto_cmd
    assert "--timeout" in moveto_cmd and "60s" in moveto_cmd
    assert "--contimeout" in moveto_cmd and "30s" in moveto_cmd
    assert "--retries" in moveto_cmd and "5" in moveto_cmd
    assert "--retries-sleep" in moveto_cmd and "10s" in moveto_cmd
    assert "--low-level-retries" in moveto_cmd and "10" in moveto_cmd


def test_rclone_retries_on_drive_rate_limit_and_succeeds():
    rate_err = subprocess.CompletedProcess(
        args=["rclone"],
        returncode=1,
        stdout="",
        stderr="CRITICAL: googleapi: Error 403: Quota exceeded ... RATE_LIMIT_EXCEEDED, rateLimitExceeded",
    )
    ok_proc = subprocess.CompletedProcess(args=["rclone"], returncode=0, stdout="", stderr="")
    client = RcloneClient(max_retries=4, retry_base_sleep=0.0, retry_max_sleep=0.0)
    with patch("subprocess.run", side_effect=[rate_err, rate_err, ok_proc]) as mock_run:
        client.moveto("tmp/a.mkv", "gdrive:Anime_MKV/a.mkv")
    assert mock_run.call_count == 3


def test_rclone_raises_rate_limit_error_after_exhausting_retries():
    rate_err = subprocess.CompletedProcess(
        args=["rclone"],
        returncode=1,
        stdout="",
        stderr="googleapi: Error 403: Quota exceeded, rateLimitExceeded",
    )
    client = RcloneClient(max_retries=3, retry_base_sleep=0.0, retry_max_sleep=0.0)
    with patch("subprocess.run", return_value=rate_err) as mock_run:
        with pytest.raises(RcloneRateLimitError):
            client.copyto("tmp/meta.json", "gdrive:Anime_MKV/_meta/meta.json")
    assert mock_run.call_count == 3
    assert is_transient_rclone_error(rate_err.stderr) is True


def test_rclone_does_not_retry_non_transient_error():
    perm_err = subprocess.CompletedProcess(
        args=["rclone"],
        returncode=1,
        stdout="",
        stderr="ERROR : invalid remote configuration",
    )
    client = RcloneClient(max_retries=4, retry_base_sleep=0.0, retry_max_sleep=0.0)
    with patch("subprocess.run", return_value=perm_err) as mock_run:
        with pytest.raises(RcloneError) as exc_info:
            client.moveto("tmp/a.mkv", "gdrive:Anime_MKV/a.mkv")
    assert not isinstance(exc_info.value, RcloneRateLimitError)
    assert mock_run.call_count == 1


def test_get_file_id_returns_drive_id_from_lsjson():
    payload = json.dumps([
        {
            "Path": "Anime - Episode 01 [1080p].mkv",
            "Name": "Anime - Episode 01 [1080p].mkv",
            "Size": 450000000,
            "IsDir": False,
            "ID": "1AbCdEfGhIjKlMnOpQrStUvWxYz",
        }
    ])
    fake_proc = subprocess.CompletedProcess(args=["rclone"], returncode=0, stdout=payload, stderr="")
    client = RcloneClient()
    with patch("subprocess.run", return_value=fake_proc) as mock_run:
        file_id = client.get_file_id("gdrive:Anime_MKV/Anime/Episode 01/Anime - Episode 01 [1080p].mkv")

    assert file_id == "1AbCdEfGhIjKlMnOpQrStUvWxYz"
    called_cmd = mock_run.call_args[0][0]
    assert called_cmd == ["rclone", "lsjson", "gdrive:Anime_MKV/Anime/Episode 01/Anime - Episode 01 [1080p].mkv"]


def test_get_file_id_returns_none_when_missing_or_failed():
    client = RcloneClient()
    no_id_proc = subprocess.CompletedProcess(
        args=["rclone"],
        returncode=0,
        stdout=json.dumps([{"Name": "a.mkv", "IsDir": False}]),
        stderr="",
    )
    with patch("subprocess.run", return_value=no_id_proc):
        assert client.get_file_id("gdrive:Anime_MKV/a.mkv") is None

    err_proc = subprocess.CompletedProcess(args=["rclone"], returncode=1, stdout="", stderr="not found")
    with patch("subprocess.run", return_value=err_proc):
        assert client.get_file_id("gdrive:Anime_MKV/a.mkv") is None
