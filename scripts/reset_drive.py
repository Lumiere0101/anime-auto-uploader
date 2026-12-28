"""Archive legacy Google Drive folders and history files before a clean v2 rebuild.

Defaults to ``--dry-run`` mode so nothing is moved without explicit ``--apply``.
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.rclone import RcloneClient, RcloneError

PRESERVED_NAMES = {"_meta", "_archive", "_INDEX.md"}
LEGACY_FILES = {"download_history.json", "colab_download_history.json"}


@dataclass(frozen=True)
class ArchiveAction:
    """Single archive move operation."""

    src: str
    dst: str
    is_dir: bool


def build_archive_plan(
    entries: list[dict[str, object]],
    remote: str,
    archive_prefix: str,
) -> list[ArchiveAction]:
    """Compute server-side move operations for legacy folders and history files."""
    root = remote.rstrip("/")
    target = f"{root}/{archive_prefix.strip('/')}"
    plan: list[ArchiveAction] = []

    for entry in entries:
        name = str(entry.get("Name") or "").strip()
        is_dir = bool(entry.get("IsDir"))
        if not name or name in PRESERVED_NAMES:
            continue
        if is_dir or name in LEGACY_FILES:
            plan.append(ArchiveAction(src=f"{root}/{name}", dst=f"{target}/{name}", is_dir=is_dir))

    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Archive old Anime_MKV folders & legacy JSON files before clean v2 start."
    )
    parser.add_argument(
        "--remote",
        default=os.getenv("RCLONE_REMOTE", "gdrive:Anime_MKV"),
        help="Target rclone remote folder (default: gdrive:Anime_MKV)",
    )
    parser.add_argument(
        "--archive-name",
        default=None,
        help="Subfolder name under _archive/ (default: legacy_YYYY-MM-DD)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Execute the moves (default is safe --dry-run preview)",
    )
    args = parser.parse_args(argv)

    date_tag = datetime.now(ZoneInfo("Asia/Jakarta")).strftime("%Y-%m-%d")
    archive_name = args.archive_name or f"legacy_{date_tag}"
    archive_prefix = f"_archive/{archive_name}"

    rclone = RcloneClient()
    try:
        entries = rclone.lsjson(args.remote, recursive=False)
    except RcloneError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    plan = build_archive_plan(entries, remote=args.remote, archive_prefix=archive_prefix)

    if not plan:
        print(f"No legacy items found in {args.remote}.")
        return 0

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"[{mode}] Planned {len(plan)} move(s) into {args.remote}/{archive_prefix}:")
    for action in plan:
        kind = "DIR " if action.is_dir else "FILE"
        op = "rclone move --delete-empty-src-dirs" if action.is_dir else "rclone moveto"
        print(f"  [{kind}] {action.src} -> {action.dst} ({op})")

    if not args.apply:
        print("\nDry-run only. Re-run with --apply to execute server-side moves.")
        return 0

    for action in plan:
        if action.is_dir:
            rclone.move_dir(action.src, action.dst)
        else:
            rclone.moveto(action.src, action.dst)
        print(f"Moved: {action.src} -> {action.dst}")

    print("Archive complete. Remote is ready for clean Schema v2 run.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
