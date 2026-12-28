"""Minimal rclone CLI wrapper for Google Drive operations."""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class RcloneError(RuntimeError):
    """Raised when an rclone command exits with non-zero status."""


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

    def read_text(self, remote_path: str) -> str | None:
        """Read remote text file via ``rclone cat``; return None if missing."""
        proc = self._run(["cat", remote_path], check=False)
        if proc.returncode != 0:
            stderr = (proc.stderr or "").lower()
            if "not found" in stderr or "object not found" in stderr or "doesn't exist" in stderr:
                return None
            # Treat missing file gracefully while logging other errors
            logger.warning("rclone cat failed for %s: %s", remote_path, proc.stderr.strip())
            return None
        return proc.stdout

    def copyto(self, local_or_remote_src: str | Path, dest: str) -> None:
        """Upload/copy a single file to exact remote path."""
        self._run(["copyto", str(local_or_remote_src), dest])

    def moveto(self, src: str | Path, dest: str) -> None:
        """Move a single file to exact remote path (deletes local source on success)."""
        self._run(["moveto", str(src), dest, "--drive-chunk-size", "32M"])

    def move_dir(self, src: str, dest: str) -> None:
        """Move a remote directory and remove any empty source directories left behind."""
        self._run(["move", "--delete-empty-src-dirs", src, dest])
        # Best-effort remove top-level empty dir if still present on Drive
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
