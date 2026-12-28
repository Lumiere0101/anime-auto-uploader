"""Schema v2 history management, rolling backups, last_run.json, and _INDEX.md."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from src.models import SCHEMA_VERSION, empty_history, now_iso

logger = logging.getLogger(__name__)


def atomic_write_text(path: Path, content: str) -> None:
    """Write text atomically using a temporary file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Serialize dict as pretty UTF-8 JSON and write atomically."""
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    atomic_write_text(path, payload)


def parse_history_text(raw: str | None) -> dict[str, Any]:
    """Parse Schema v2 JSON text or return a clean empty v2 history document."""
    if not raw or not raw.strip():
        return empty_history()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Corrupt history JSON detected; initializing clean Schema v2 history")
        return empty_history()

    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        logger.warning(
            "History schema version mismatch (got %r, expected %d); initializing clean Schema v2 history",
            data.get("schema_version") if isinstance(data, dict) else None,
            SCHEMA_VERSION,
        )
        return empty_history()

    data.setdefault("active_base_url", None)
    data.setdefault("updated_at", None)
    data.setdefault("episodes", {})
    data.setdefault("seen_pd_ids", {})
    return data


def format_size_human(size_bytes: int | None) -> str:
    """Format byte size for mobile-friendly _INDEX.md display."""
    if size_bytes is None or size_bytes <= 0:
        return "-"
    units = ("B", "KB", "MB", "GB", "TB")
    val = float(size_bytes)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            if unit in {"B", "KB"}:
                return f"{int(round(val))} {unit}"
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{size_bytes} B"


def build_index_markdown(
    history: dict[str, Any],
    generated_at: str,
    target_resolutions: tuple[str, ...] = ("720p", "1080p"),
) -> str:
    """Generate a compact, mobile-friendly ``_INDEX.md`` catalog."""
    episodes: dict[str, dict[str, Any]] = history.get("episodes", {})
    active_domain = history.get("active_base_url") or "-"

    total_files = sum(len(ep.get("files", {})) for ep in episodes.values())
    total_bytes = sum(
        int(f.get("size_bytes") or 0)
        for ep in episodes.values()
        for f in ep.get("files", {}).values()
    )

    lines: list[str] = [
        "# Anime Auto-Uploader Index",
        "",
        f"- **Updated:** `{generated_at}`",
        f"- **Active Mirror:** `{active_domain}`",
        f"- **Target Resolutions:** `{', '.join(target_resolutions)}`",
        f"- **Episodes Tracked:** `{len(episodes)}` | **Files:** `{total_files}` | **Total Size:** `{format_size_human(total_bytes)}`",
        "",
    ]

    if not episodes:
        lines.append("_Belum ada episode yang diunggah._")
        lines.append("")
        return "\n".join(lines)

    # Recent updates section (top 10 by last_checked_at / completed_at)
    sorted_recent = sorted(
        episodes.items(),
        key=lambda kv: str(kv[1].get("completed_at") or kv[1].get("last_checked_at") or ""),
        reverse=True,
    )
    lines.extend(["## Update Terbaru", ""])
    for _, ep in sorted_recent[:10]:
        files = ep.get("files", {})
        res_summary = ", ".join(
            f"{res} ({files[res].get('container', '?').upper()}, {format_size_human(files[res].get('size_bytes'))})"
            for res in sorted(files.keys())
        ) or "belum ada file"
        status = ep.get("status", "unknown")
        lines.append(
            f"- **{ep.get('anime', 'Unknown')}** — {ep.get('episode_label', '-')} "
            f"[`{status}`] · {res_summary}"
        )
    lines.append("")

    # Full grouped catalog by anime
    grouped: dict[str, list[dict[str, Any]]] = {}
    for ep in episodes.values():
        anime_name = str(ep.get("anime") or "Unknown")
        grouped.setdefault(anime_name, []).append(ep)

    lines.extend(["## Daftar Anime", ""])
    for anime_name in sorted(grouped.keys(), key=lambda s: s.lower()):
        lines.append(f"### {anime_name}")
        lines.append("")
        lines.append("| Episode | Status | File & Ukuran |")
        lines.append("| --- | --- | --- |")
        ep_list = sorted(
            grouped[anime_name],
            key=lambda e: (
                e.get("episode_num") is None,
                float(e.get("episode_num") or 0.0),
                str(e.get("episode_label") or ""),
            ),
        )
        for ep in ep_list:
            files = ep.get("files", {})
            if files:
                file_desc = " · ".join(
                    f"{res} ({files[res].get('container', '?').upper()}, {format_size_human(files[res].get('size_bytes'))})"
                    for res in sorted(files.keys())
                )
            else:
                file_desc = "-"
            lines.append(
                f"| {ep.get('episode_label', '-')} | `{ep.get('status', '-')}` | {file_desc} |"
            )
        lines.append("")

    return "\n".join(lines)


def prune_backup_names(existing_names: list[str], keep_days: int = 7) -> list[str]:
    """Return backup filenames to delete so only the newest ``keep_days`` remain."""
    backup_files = sorted(
        [name for name in existing_names if name.startswith("download_history_") and name.endswith(".json")]
    )
    if len(backup_files) <= keep_days:
        return []
    return backup_files[: len(backup_files) - keep_days]


def upload_history_bundle(
    rclone: Any,
    history: dict[str, Any],
    last_run: dict[str, Any],
    history_remote_path: str,
    last_run_remote_path: str,
    backups_remote_dir: str,
    index_remote_path: str,
    work_dir: Path,
    tz: Any,
    target_resolutions: tuple[str, ...],
    backup_keep_days: int = 7,
) -> None:
    """Persist history, last_run.json, rolling daily backup, and _INDEX.md."""
    timestamp = now_iso(tz)
    date_tag = datetime.now(tz).strftime("%Y-%m-%d")
    history["updated_at"] = timestamp

    local_history = work_dir / "download_history.json"
    local_last_run = work_dir / "last_run.json"
    local_index = work_dir / "_INDEX.md"

    atomic_write_json(local_history, history)
    atomic_write_json(local_last_run, last_run)
    index_md = build_index_markdown(
        history=history,
        generated_at=timestamp,
        target_resolutions=target_resolutions,
    )
    atomic_write_text(local_index, index_md)

    # Atomic-style overwrite via copyto
    rclone.copyto(local_history, history_remote_path)
    rclone.copyto(local_last_run, last_run_remote_path)
    rclone.copyto(local_index, index_remote_path)

    # Daily rolling backup (one snapshot per date, keep last 7)
    backup_name = f"download_history_{date_tag}.json"
    rclone.copyto(local_history, f"{backups_remote_dir.rstrip('/')}/{backup_name}")

    entries = rclone.lsjson(backups_remote_dir, recursive=False)
    names = [str(e.get("Name") or "") for e in entries if not e.get("IsDir")]
    for old_name in prune_backup_names(names, keep_days=backup_keep_days):
        rclone.deletefile(f"{backups_remote_dir.rstrip('/')}/{old_name}")
