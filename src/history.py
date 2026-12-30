"""Schema v2 history management, rolling backups, last_run.json, and mobile-friendly _INDEX.md."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from src.models import SCHEMA_VERSION, empty_history, now_iso

logger = logging.getLogger(__name__)

_GIB = 1024 ** 3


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
            return f"{val:.2f} {unit}" if unit in {"GB", "TB"} else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{size_bytes} B"


def _format_drive_capacity(drive_info: dict[str, int | None] | None) -> str:
    if not drive_info:
        return "N/A"
    used = drive_info.get("used")
    total = drive_info.get("total")
    free = drive_info.get("free")
    if used is None and total is None and free is None:
        return "Unlimited / Shared Drive"
    used_str = format_size_human(used) if used is not None else "?"
    total_str = format_size_human(total) if total is not None else "Unlimited"
    free_str = f"{free / _GIB:.2f} GB" if free is not None else "N/A"
    return f"{used_str} / {total_str} (Free: {free_str})"


def _format_run_status(last_run: dict[str, Any] | None) -> str:
    if not last_run:
        return "OK"
    if last_run.get("stopped_by_low_drive_space"):
        return "PAUSED (Low Drive Space)"
    if last_run.get("stopped_by_rate_limit"):
        return "PAUSED (Pixeldrain Rate-Limit Circuit Breaker)"
    if last_run.get("stopped_by_time_budget"):
        return "PARTIAL (Time Budget Reached)"
    if last_run.get("stopped_by_file_limit"):
        return "PARTIAL (Max Files Limit Reached)"
    failed = int(last_run.get("files_failed", 0) or 0)
    dead_skipped = int(last_run.get("dead_links_skipped", 0) or 0)
    uploaded = int(last_run.get("files_uploaded", 0) or 0)
    if failed > 0:
        return f"OK ({uploaded} uploaded, {failed} failed)"
    if dead_skipped > 0:
        return f"OK ({uploaded} uploaded, {dead_skipped} dead/DMCA skipped)"
    return f"OK ({uploaded} uploaded)"


def _format_short_wib(iso_ts: str | None) -> str:
    if not iso_ts:
        return "-"
    try:
        dt = datetime.fromisoformat(iso_ts)
        return dt.strftime("%Y-%m-%d %H:%M WIB")
    except ValueError:
        return iso_ts


def build_index_markdown(
    history: dict[str, Any],
    generated_at: str,
    target_resolutions: tuple[str, ...] = ("720p", "1080p"),
    last_run: dict[str, Any] | None = None,
    drive_info: dict[str, int | None] | None = None,
    min_drive_free_gb: float = 2.0,
) -> str:
    """Generate a mobile-friendly ``_INDEX.md`` dashboard for Google Drive."""
    episodes: dict[str, dict[str, Any]] = history.get("episodes", {})
    active_domain = history.get("active_base_url") or "-"

    grouped: dict[str, list[dict[str, Any]]] = {}
    for ep in episodes.values():
        anime_name = str(ep.get("anime") or "Unknown")
        grouped.setdefault(anime_name, []).append(ep)

    total_anime = len(grouped)
    total_episodes = len(episodes)
    total_files = sum(len(ep.get("files", {})) for ep in episodes.values())
    total_bytes = sum(
        int(f.get("size_bytes") or 0)
        for ep in episodes.values()
        for f in ep.get("files", {}).values()
    )

    lines: list[str] = [
        "# Anime Auto-Uploader Dashboard",
        "",
        f"- **Last Update:** `{_format_short_wib(generated_at)}`",
        f"- **Active Mirror:** `{active_domain}`",
        f"- **Last Run Status:** `{_format_run_status(last_run)}`",
        f"- **Google Drive Capacity:** `{_format_drive_capacity(drive_info)}`",
        f"- **Library:** `{total_anime}` Anime · `{total_episodes}` Episodes · `{total_files}` Files (`{format_size_human(total_bytes)}`)",
        f"- **Target Resolutions:** `{', '.join(target_resolutions)}` (`MKV > MP4`)",
        "",
    ]

    # Conditional Warning Banner
    warnings: list[str] = []
    free_bytes = drive_info.get("free") if drive_info else None
    if (free_bytes is not None and free_bytes < min_drive_free_gb * _GIB) or (
        last_run and last_run.get("stopped_by_low_drive_space")
    ):
        free_gb_str = f"{free_bytes / _GIB:.2f} GB" if free_bytes is not None else "unknown"
        warnings.append(
            f"**Low Google Drive Space:** Sisa ruang `{free_gb_str}` di bawah batas aman `{min_drive_free_gb:.1f} GB`. "
            "Antrean download dihentikan sementara hingga ruang dikosongkan."
        )
    if last_run and last_run.get("stopped_by_rate_limit"):
        warnings.append(
            "**Pixeldrain Rate-Limit Circuit Breaker Open:** Terdeteksi 3x rate-limit beruntun. "
            "Sisa antrean akan dilanjutkan otomatis pada jadwal cron berikutnya."
        )
    if last_run and last_run.get("stopped_by_time_budget"):
        warnings.append(
            "**Time-Budget Guard Triggered:** Run berhenti aman sebelum batas waktu runner agar metadata tersimpan. "
            "Sisa episode dilanjutkan pada run berikutnya."
        )

    if warnings:
        lines.append("> **PERHATIAN**")
        for msg in warnings:
            lines.append(f"> - {msg}")
        lines.append("")

    if not episodes:
        lines.append("_Belum ada episode yang diunggah._")
        lines.append("")
        return "\n".join(lines)

    # Latest Uploads (7 Days) - top 20 most recent uploaded files
    recent_files: list[tuple[str, str, str, str, str, str]] = []
    try:
        ref_dt = datetime.fromisoformat(generated_at)
        cutoff_dt = ref_dt - timedelta(days=7)
    except ValueError:
        cutoff_dt = None

    for ep in episodes.values():
        anime = str(ep.get("anime") or "Unknown")
        ep_label = str(ep.get("episode_label") or "-")
        for res, fmeta in ep.get("files", {}).items():
            dl_at = str(fmeta.get("downloaded_at") or ep.get("completed_at") or ep.get("last_checked_at") or "")
            if cutoff_dt is not None and dl_at:
                try:
                    dl_dt = datetime.fromisoformat(dl_at)
                    if dl_dt.tzinfo is not None and cutoff_dt.tzinfo is not None and dl_dt < cutoff_dt:
                        continue
                except ValueError:
                    pass
            container = str(fmeta.get("container") or "?").upper()
            size_str = format_size_human(fmeta.get("size_bytes"))
            recent_files.append((dl_at, anime, ep_label, f"{res} {container}", size_str, _format_short_wib(dl_at)))

    recent_files.sort(key=lambda row: row[0], reverse=True)
    lines.extend(["## Latest Uploads (7 Days)", ""])
    if recent_files:
        lines.append("| Anime | Episode | Format | Size | Uploaded (WIB) |")
        lines.append("| --- | --- | --- | --- | --- |")
        for _, anime, ep_label, fmt, size_str, wib_str in recent_files[:20]:
            lines.append(f"| {anime} | {ep_label} | `{fmt}` | {size_str} | {wib_str} |")
    else:
        lines.append("_Tidak ada file baru dalam 7 hari terakhir._")
    lines.append("")

    # Catalog by Anime (alphabetical)
    lines.extend(["## Catalog by Anime", ""])
    for anime_name in sorted(grouped.keys(), key=lambda s: s.lower()):
        lines.append(f"### {anime_name}")
        lines.append("")
        lines.append("| Episode | Status | Files |")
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
                    f"`{res} {str(files[res].get('container', '?')).upper()}` ({format_size_human(files[res].get('size_bytes'))})"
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
    drive_info: dict[str, int | None] | None = None,
    min_drive_free_gb: float = 2.0,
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
        last_run=last_run,
        drive_info=drive_info,
        min_drive_free_gb=min_drive_free_gb,
    )
    atomic_write_text(local_index, index_md)

    # Atomic-style overwrite via copyto
    rclone.copyto(local_history, history_remote_path)
    rclone.copyto(local_last_run, last_run_remote_path)
    rclone.copyto(local_index, index_remote_path)

    # Daily rolling backup (one snapshot per date, keep last 7) — best-effort so
    # primary metadata updates never fail the whole workflow on transient Drive limits.
    backup_name = f"download_history_{date_tag}.json"
    try:
        rclone.copyto(local_history, f"{backups_remote_dir.rstrip('/')}/{backup_name}")
        entries = rclone.lsjson(backups_remote_dir, recursive=False)
        names = [str(e.get("Name") or "") for e in entries if not e.get("IsDir")]
        for old_name in prune_backup_names(names, keep_days=backup_keep_days):
            rclone.deletefile(f"{backups_remote_dir.rstrip('/')}/{old_name}")
    except Exception as exc:
        logger.warning("Daily rolling backup skipped due to Drive error: %s", exc)
