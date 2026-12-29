"""Minimal rclone CLI wrapper for Google Drive operations."""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

UPLOAD_TRANSFER_FLAGS: tuple[str, ...] = (
    "--drive-chunk-size",
    "64M",
    "--timeout",
    "60s",
    "--contimeout",
    "30s",
    "--retries",
    "2",
    "--low-level-retries",
    "3",
)


class RcloneError(RuntimeError):
    """Raised when an rclone command exits with non-zero status."""


def _remote_root(remote_path: str) -> str:
    """Extract rclone remote prefix (e.g. 'gdrive:Anime_MKV' -> 'gdrive:')."""
    if ":" in remote_path:
        return remote_path.split(":", 1)[0] + ":"
    return remote_path


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value >= 0:
        return int(value)
    return None


class RcloneClient:
    """Thin subprocess wrapper around ``rclone``."""

    def __init__(self, binary: str = "rclone", timeout: int = 300) -> None:
        self.binary = binary
        self.timeout = timeout

    def _run(self, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        cmd = [self.binary, *args]
        logger.debug("Running rclone: %s", " ".join(cmd))
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise RcloneError(f"rclone binary not found: {self.binary!r}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RcloneError(f"rclone timed out after {self.timeout}s: {' '.join(cmd)}") from exc
        if check and proc.returncode != 0:
            raise RcloneError(
                f"rclone failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr.strip()}"
            )
        return proc

    def about(self, remote_path: str) -> dict[str, int | None]:
        """Query Drive quota via ``rclone about <remote:> --json``.

        Safely handles missing/None fields (e.g. Shared Drives) or unsupported remotes.
        """
        root = _remote_root(remote_path)
        proc = self._run(["about", root, "--json"], check=False)
        empty: dict[str, int | None] = {
            "total": None,
            "used": None,
            "free": None,
            "trashed": None,
        }
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            logger.warning("rclone about failed for %s: %s", root, (proc.stderr or "").strip())
            return empty
        try:
            raw = json.loads(proc.stdout)
        except json.JSONDecodeError:
            logger.warning("Invalid JSON from rclone about %s", root)
            return empty
        if not isinstance(raw, dict):
            return empty
        return {
            "total": _opt_int(raw.get("total")),
            "used": _opt_int(raw.get("used")),
            "free": _opt_int(raw.get("free")),
            "trashed": _opt_int(raw.get("trashed")),
        }

    def read_text(self, remote_path: str) -> str | None:
        """Read remote text file via ``rclone cat``; return None if missing."""
        proc = self._run(["cat", remote_path], check=False)
        if proc.returncode != 0:
            stderr = (proc.stderr or "").lower()
            if "not found" in stderr or "object not found" in stderr or "doesn't exist" in stderr:
                return None
            logger.warning("rclone cat failed for %s: %s", remote_path, proc.stderr.strip())
            return None
        return proc.stdout

    def copyto(self, local_or_remote_src: str | Path, dest: str) -> None:
        """Upload/copy a single file to exact remote path with hardened transfer flags."""
        self._run(["copyto", str(local_or_remote_src), dest, *UPLOAD_TRANSFER_FLAGS])

    def moveto(self, src: str | Path, dest: str) -> None:
        """Move a single file to exact remote path with hardened transfer flags."""
        self._run(["moveto", str(src), dest, *UPLOAD_TRANSFER_FLAGS])

    def move_dir(self, src: str, dest: str) -> None:
        """Move a remote directory and remove any empty source directories left behind."""
        self._run(["move", "--delete-empty-src-dirs", src, dest])
        self._run(["rmdir", src], check=False)

    def deletefile(self, remote_path: str) -> None:
        """Delete a single file on remote."""
        self._run(["deletefile", remote_path])

    def lsjson(self, remote_path: str, recursive: bool = False) -> list[dict[str, Any]]:
        """List remote entries as JSON."""
        args = ["lsjson", remote_path]
        if recursive:
            args.append("-R")
        proc = self._run(args, check=False)
        if proc.returncode != 0:
            return []
        try:
            data = json.loads(proc.stdout or "[]")
            return data if isinstance(data, list) else []
        except json.JSONDecodeError:
            return []

    def get_file_id(self, remote_path: str) -> str | None:
        """Retrieve Google Drive file ID for ``remote_path`` via ``rclone lsjson``.

        Returns ``None`` if the remote does not expose an ``ID`` or the lookup fails,
        so callers remain backward-compatible and never fail a completed upload.
        """
        try:
            entries = self.lsjson(remote_path, recursive=False)
        except RcloneError as exc:
            logger.warning("rclone lsjson failed while resolving ID for %s: %s", remote_path, exc)
            return None

        target_name = remote_path.rsplit("/", 1)[-1]
        fallback_id: str | None = None
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("IsDir"):
                continue
            raw_id = entry.get("ID")
            if not isinstance(raw_id, str) or not raw_id.strip():
                continue
            file_id = raw_id.strip()
            if entry.get("Name") == target_name:
                return file_id
            if fallback_id is None:
                fallback_id = file_id
        return fallback_id
