"""Main CLI orchestrator for anime-auto-uploader (Schema v2)."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

from src.config import Config
from src.history import parse_history_text, upload_history_bundle
from src.models import (
    build_episode_folder,
    build_file_entry,
    build_output_filename,
    extract_anime_slug,
    now_iso,
)
from src.parser import (
    EpisodePost,
    fetch_page_html_http,
    fetch_page_html_playwright,
    fetch_recent_episodes,
    parse_pixeldrain_queues,
)
from src.pixeldrain import (
    PixeldrainDeadLinkError,
    PixeldrainError,
    PixeldrainRateLimitError,
    PixeldrainTakedownError,
    RateLimitCircuitBreaker,
    download_file,
    fetch_file_info,
)
from src.rclone import RcloneClient, RcloneError, RcloneRateLimitError
from src.resolver import resolve_active_domain

logger = logging.getLogger("anime_auto_uploader")

_GIB = 1024 ** 3


def _configure_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _should_stop(deadline_monotonic: float, uploaded_count: int, max_files: int) -> bool:
    if uploaded_count >= max_files:
        return True
    return time.monotonic() >= deadline_monotonic


def is_drive_space_sufficient(
    drive_info: dict[str, int | None] | None,
    min_free_gb: float,
) -> bool:
    """Return False only when Drive explicitly reports free bytes below ``min_free_gb``."""
    if not drive_info:
        return True
    free_bytes = drive_info.get("free")
    if free_bytes is None:
        return True
    return free_bytes >= int(min_free_gb * _GIB)


def _query_drive_quota(rclone: RcloneClient, remote: str, dry_run: bool) -> dict[str, int | None]:
    try:
        info = rclone.about(remote)
        free = info.get("free")
        used = info.get("used")
        total = info.get("total")
        if free is not None or used is not None or total is not None:
            logger.info(
                "Drive quota (%s): used=%.2f GB, total=%s, free=%s",
                remote,
                (used or 0) / _GIB,
                f"{total / _GIB:.2f} GB" if total is not None else "Unlimited",
                f"{free / _GIB:.2f} GB" if free is not None else "N/A",
            )
        return info
    except RcloneError as exc:
        if dry_run:
            logger.warning("[DRY-RUN] Could not query Drive quota: %s", exc)
        else:
            logger.warning("Could not query Drive quota: %s", exc)
        return {"total": None, "used": None, "free": None, "trashed": None}


def _ensure_episode_record(
    history: dict[str, Any],
    post: EpisodePost,
    timestamp: str,
) -> dict[str, Any]:
    episodes = history.setdefault("episodes", {})
    record = episodes.get(post.slug)
    folder = build_episode_folder(post.anime, post.episode_label)
    if record is None:
        record = {
            "anime": post.anime,
            "anime_slug": post.anime_slug,
            "episode_num": post.episode_num,
            "episode_label": post.episode_label,
            "folder": folder,
            "source_url": post.url,
            "status": "partial",
            "files": {},
            "check_attempts": 0,
            "last_checked_at": timestamp,
            "completed_at": None,
        }
        episodes[post.slug] = record
    else:
        record["source_url"] = post.url
        record.setdefault("files", {})
        record.setdefault("check_attempts", 0)
        # Keep existing folder/label stable if files are already uploaded to Drive
        # so 720p and 1080p stay in the same folder.
        if not record["files"] or not record.get("folder"):
            record["folder"] = folder
            record["episode_label"] = post.episode_label
    return record


def _collect_partial_recovery_posts(
    history: dict[str, Any],
    exclude_slugs: set[str],
    active_base_url: str,
    max_check_attempts: int,
    partial_retry_days: int,
    now: datetime,
) -> list[EpisodePost]:
    """Build recovery EpisodePost items for aged ``partial`` episodes outside WP API age window."""
    if partial_retry_days <= 0:
        return []

    cutoff = now - timedelta(days=partial_retry_days)
    origin = active_base_url.rstrip("/")
    recovered: list[tuple[str, EpisodePost]] = []

    for slug, record in history.get("episodes", {}).items():
        if slug in exclude_slugs or not isinstance(record, dict):
            continue
        if record.get("status") != "partial":
            continue
        if int(record.get("check_attempts") or 0) >= max_check_attempts:
            continue

        # Check recency against last_checked_at or newest downloaded_at
        timestamps: list[str] = []
        if isinstance(record.get("last_checked_at"), str) and record["last_checked_at"]:
            timestamps.append(record["last_checked_at"])
        for fmeta in (record.get("files") or {}).values():
            if isinstance(fmeta, dict) and isinstance(fmeta.get("downloaded_at"), str) and fmeta["downloaded_at"]:
                timestamps.append(fmeta["downloaded_at"])

        newest_ts = max(timestamps) if timestamps else ""
        if newest_ts:
            try:
                dt = datetime.fromisoformat(newest_ts)
                if dt.tzinfo is None and cutoff.tzinfo is not None:
                    dt = dt.replace(tzinfo=cutoff.tzinfo)
                elif dt.tzinfo is not None and cutoff.tzinfo is None:
                    dt = dt.replace(tzinfo=None)
                if dt < cutoff:
                    continue
            except ValueError:
                pass

        anime = str(record.get("anime") or "Unknown")
        anime_slug = str(record.get("anime_slug") or extract_anime_slug(slug, anime_title=anime))
        ep_num_raw = record.get("episode_num")
        ep_num = float(ep_num_raw) if isinstance(ep_num_raw, (int, float)) and not isinstance(ep_num_raw, bool) else None
        ep_label = str(record.get("episode_label") or "Episode 00")
        url = f"{origin}/{slug.strip('/')}/"

        recovered.append(
            (
                newest_ts,
                EpisodePost(
                    slug=slug,
                    url=url,
                    title=f"{anime} {ep_label}",
                    anime=anime,
                    anime_slug=anime_slug,
                    episode_num=ep_num,
                    episode_label=ep_label,
                    content_html="",
                    modified_at=None,
                ),
            )
        )

    # Newest partial episodes first
    recovered.sort(key=lambda item: item[0], reverse=True)
    return [post for _, post in recovered]


def _update_episode_status(
    record: dict[str, Any],
    target_resolutions: tuple[str, ...],
    max_check_attempts: int,
    timestamp: str,
) -> None:
    files: dict[str, Any] = record.get("files", {})
    if all(res in files for res in target_resolutions):
        record["status"] = "complete"
        if not record.get("completed_at"):
            record["completed_at"] = timestamp
    elif int(record.get("check_attempts") or 0) >= max_check_attempts:
        record["status"] = "stale"
    else:
        record["status"] = "partial"


def run(config: Config, max_episodes: int | None = None) -> int:
    start_monotonic = time.monotonic()
    deadline_monotonic = start_monotonic + (config.max_runtime_minutes * 60)
    started_at = now_iso(config.tz)

    rclone = RcloneClient()
    session = requests.Session()
    session.headers.update({"User-Agent": config.request_user_agent})
    breaker = RateLimitCircuitBreaker(threshold=3, base_backoff_seconds=2.0)

    summary: dict[str, Any] = {
        "started_at": started_at,
        "finished_at": None,
        "dry_run": config.dry_run,
        "active_base_url": None,
        "domain_source": None,
        "drive_quota": None,
        "episodes_seen": 0,
        "episodes_skipped": 0,
        "partials_queued": 0,
        "partials_recovered": 0,
        "files_uploaded": 0,
        "files_failed": 0,
        "dead_links_skipped": 0,
        "rate_limit_hits": 0,
        "stopped_by_time_budget": False,
        "stopped_by_file_limit": False,
        "stopped_by_low_drive_space": False,
        "stopped_by_rate_limit": False,
        "warnings": [],
        "errors": [],
    }

    # 1. Load Schema v2 history from Drive
    try:
        raw_history = rclone.read_text(config.history_remote_path)
    except RcloneError as exc:
        if config.dry_run:
            logger.warning("[DRY-RUN] %s; proceeding with empty local history.", exc)
            raw_history = None
        else:
            logger.error("Failed reading history from Drive: %s", exc)
            return 1
    history = parse_history_text(raw_history)
    dirty = False

    # 2. Check Google Drive free space upfront
    drive_info = _query_drive_quota(rclone, config.rclone_remote, dry_run=config.dry_run)
    summary["drive_quota"] = drive_info

    if not is_drive_space_sufficient(drive_info, config.min_drive_free_gb):
        free_gb = (drive_info["free"] or 0) / _GIB
        warn = (
            f"Google Drive free space ({free_gb:.2f} GB) is below MIN_DRIVE_FREE_GB "
            f"({config.min_drive_free_gb:.2f} GB); skipping downloads cleanly."
        )
        logger.warning("%s", warn)
        summary["stopped_by_low_drive_space"] = True
        summary["warnings"].append(warn)
        summary["finished_at"] = now_iso(config.tz)
        if not config.dry_run:
            config.work_dir.mkdir(parents=True, exist_ok=True)
            upload_history_bundle(
                rclone=rclone,
                history=history,
                last_run=summary,
                history_remote_path=config.history_remote_path,
                last_run_remote_path=config.last_run_remote_path,
                backups_remote_dir=config.backups_remote_dir,
                index_remote_path=config.index_remote_path,
                work_dir=config.work_dir,
                tz=config.tz,
                target_resolutions=config.target_resolutions,
                backup_keep_days=config.backup_keep_days,
                drive_info=drive_info,
                min_drive_free_gb=config.min_drive_free_gb,
            )
        return 0

    # 3. Resolve active Samehadaku domain
    try:
        active_base_url, domain_source = resolve_active_domain(
            entry_url=config.entry_url,
            cached_base_url=history.get("active_base_url"),
            base_site_override=config.base_site,
            session=session,
            timeout=config.http_timeout,
            use_playwright_fallback=config.use_playwright_fallback,
        )
    except RuntimeError as exc:
        logger.error("%s", exc)
        summary["errors"].append(str(exc))
        summary["finished_at"] = now_iso(config.tz)
        return 1

    summary["active_base_url"] = active_base_url
    summary["domain_source"] = domain_source
    if history.get("active_base_url") != active_base_url:
        logger.info(
            "Updating active_base_url: %r -> %r",
            history.get("active_base_url"),
            active_base_url,
        )
        history["active_base_url"] = active_base_url
        dirty = True

    # 4. Fetch recent non-batch episodes
    try:
        posts = fetch_recent_episodes(
            base_url=active_base_url,
            session=session,
            max_age_days=config.max_age_days,
            max_pages=config.max_api_pages,
            timeout=config.http_timeout,
            now=datetime.now(timezone.utc).replace(tzinfo=None),
        )
    except Exception as exc:
        logger.error("Failed fetching episode list: %s", exc)
        summary["errors"].append(f"fetch_episodes: {exc}")
        posts = []

    summary["episodes_seen"] = len(posts)
    existing_episodes: dict[str, Any] = history.get("episodes", {})
    recent_slugs = {p.slug for p in posts}
    recovery_posts = _collect_partial_recovery_posts(
        history=history,
        exclude_slugs=recent_slugs,
        active_base_url=active_base_url,
        max_check_attempts=config.max_check_attempts,
        partial_retry_days=config.partial_retry_days,
        now=datetime.now(config.tz),
    )
    summary["partials_queued"] = len(recovery_posts)

    # Prioritize brand-new releases first, then recent episodes, then aged partial recovery
    ordered_posts = [
        *(p for p in posts if p.slug not in existing_episodes),
        *(p for p in posts if p.slug in existing_episodes),
        *recovery_posts,
    ]
    if max_episodes is not None and max_episodes > 0:
        ordered_posts = ordered_posts[:max_episodes]
    logger.info(
        "Found %d recent non-batch episode(s) + %d aged partial recovery candidate(s) "
        "(processing %d, MAX_AGE_DAYS=%d, PARTIAL_RETRY_DAYS=%d, targets=%s, dry_run=%s)",
        summary["episodes_seen"],
        summary["partials_queued"],
        len(ordered_posts),
        config.max_age_days,
        config.partial_retry_days,
        ",".join(config.target_resolutions),
        config.dry_run,
    )

    config.work_dir.mkdir(parents=True, exist_ok=True)
    seen_pd_ids: dict[str, str] = history.setdefault("seen_pd_ids", {})
    halt_all = False
    need_quota_refresh = False
    fast_exit = False

    # Fast-exit guard: if nothing is new or partial and history/domain didn't change,
    # skip rewriting unchanged metadata files to Google Drive (~45s saved per no-op run).
    has_actionable = any(
        not (
            (ep := history.get("episodes", {}).get(post.slug))
            and ep.get("status") in {"complete", "stale"}
        )
        for post in ordered_posts
    )
    if not has_actionable and not dirty and not summary["errors"]:
        summary["episodes_skipped"] = len(ordered_posts)
        fast_exit = True
        logger.info(
            "Fast-exit: 0 new or partial episodes to process (seen=%d, skipped=%d); skipping Drive metadata rewrite.",
            summary["episodes_seen"],
            summary["episodes_skipped"],
        )

    try:
        for post in ([] if fast_exit else ordered_posts):
            if halt_all:
                break

            if _should_stop(deadline_monotonic, summary["files_uploaded"], config.max_files_per_run):
                if summary["files_uploaded"] >= config.max_files_per_run:
                    summary["stopped_by_file_limit"] = True
                    logger.info("Reached MAX_FILES_PER_RUN=%d; stopping cleanly.", config.max_files_per_run)
                else:
                    summary["stopped_by_time_budget"] = True
                    logger.warning(
                        "Reached MAX_RUNTIME_MINUTES=%d; stopping cleanly to save state.",
                        config.max_runtime_minutes,
                    )
                break

            existing = history.get("episodes", {}).get(post.slug)
            if existing and existing.get("status") in {"complete", "stale"}:
                summary["episodes_skipped"] += 1
                continue

            was_existing_partial = bool(existing and existing.get("status") == "partial")
            ts = now_iso(config.tz)
            record = _ensure_episode_record(history, post, timestamp=ts)
            record["last_checked_at"] = ts
            dirty = True

            queues = parse_pixeldrain_queues(
                post.content_html,
                target_resolutions=config.target_resolutions,
            )

            # Fast direct HTTP fetch before launching Playwright Chromium
            if not queues:
                http_html = fetch_page_html_http(
                    post.url,
                    session=session,
                    timeout=config.http_timeout,
                )
                if http_html:
                    queues = parse_pixeldrain_queues(
                        http_html,
                        target_resolutions=config.target_resolutions,
                    )

            # Fallback to Playwright stealth only if both API HTML and direct HTTP had no target links
            if not queues and config.use_playwright_fallback:
                logger.info("No Pixeldrain links in API/HTTP HTML for %s; trying Playwright fallback.", post.slug)
                rendered_html = fetch_page_html_playwright(post.url, timeout=config.http_timeout)
                if rendered_html:
                    queues = parse_pixeldrain_queues(
                        rendered_html,
                        target_resolutions=config.target_resolutions,
                    )

            if config.dry_run:
                queue_desc = {
                    r: [f"{c.pd_id}({c.container.upper()})" for c in cands]
                    for r, cands in queues.items()
                }
                logger.info(
                    "[DRY-RUN] Episode: %s | %s (%s) -> candidates=%s",
                    post.anime,
                    post.episode_label,
                    post.slug,
                    queue_desc,
                )

            had_transient_failure = False
            stopped_mid_episode = False

            for res in config.target_resolutions:
                if halt_all or _should_stop(deadline_monotonic, summary["files_uploaded"], config.max_files_per_run):
                    stopped_mid_episode = True
                    break

                if res in record["files"]:
                    continue

                candidates = queues.get(res, [])
                if not candidates:
                    logger.debug("No %s Pixeldrain candidates for %s", res, post.slug)
                    continue

                # Re-check Drive free space only after a previous upload occurred
                if not config.dry_run and need_quota_refresh:
                    drive_info = _query_drive_quota(rclone, config.rclone_remote, dry_run=False)
                    summary["drive_quota"] = drive_info
                    need_quota_refresh = False
                    if not is_drive_space_sufficient(drive_info, config.min_drive_free_gb):
                        free_gb = (drive_info["free"] or 0) / _GIB
                        warn = (
                            f"Stopping download queue: Drive free space ({free_gb:.2f} GB) "
                            f"< MIN_DRIVE_FREE_GB ({config.min_drive_free_gb:.2f} GB)."
                        )
                        logger.warning("%s", warn)
                        summary["stopped_by_low_drive_space"] = True
                        summary["warnings"].append(warn)
                        halt_all = True
                        stopped_mid_episode = True
                        break

                uploaded_for_res = False
                for cand in candidates:
                    if cand.pd_id in seen_pd_ids:
                        logger.debug("Skipping already-seen pd_id=%s (%s)", cand.pd_id, seen_pd_ids[cand.pd_id])
                        continue

                    try:
                        info = fetch_file_info(
                            cand.pd_id,
                            session=session,
                            fallback_container=cand.container if cand.container in {"mkv", "mp4"} else "mkv",
                            timeout=config.http_timeout,
                        )
                    except PixeldrainTakedownError as exc:
                        summary["dead_links_skipped"] += 1
                        logger.info("DMCA/legal takedown %s (%s %s), trying next fallback: %s", cand.pd_id, post.slug, res, exc)
                        continue
                    except PixeldrainDeadLinkError as exc:
                        summary["dead_links_skipped"] += 1
                        logger.info("Dead link candidate %s (%s %s), trying next fallback: %s", cand.pd_id, post.slug, res, exc)
                        continue
                    except PixeldrainRateLimitError as exc:
                        had_transient_failure = True
                        opened, backoff = breaker.record_rate_limit()
                        summary["rate_limit_hits"] = breaker.total_hits
                        logger.warning("Pixeldrain rate-limit on /info %s: %s", cand.pd_id, exc)
                        if opened:
                            warn = "Pixeldrain circuit breaker opened after 3 consecutive rate-limits; stopping run cleanly."
                            logger.warning("%s", warn)
                            summary["stopped_by_rate_limit"] = True
                            summary["warnings"].append(warn)
                            halt_all = True
                            stopped_mid_episode = True
                            break
                        time.sleep(backoff)
                        continue
                    except PixeldrainError as exc:
                        logger.warning("Skipping candidate %s (%s %s): %s", cand.pd_id, post.slug, res, exc)
                        continue

                    filename = build_output_filename(
                        anime=post.anime,
                        episode_label=post.episode_label,
                        resolution=res,
                        container=info.container,
                    )
                    remote_dest = f"{config.rclone_remote}/{record['folder']}/{filename}"

                    if config.dry_run:
                        logger.info(
                            "[DRY-RUN] Would download pd_id=%s (%s, %s) -> %s",
                            cand.pd_id,
                            info.container.upper(),
                            res,
                            remote_dest,
                        )
                        uploaded_for_res = True
                        summary["files_uploaded"] += 1
                        break

                    local_tmp = config.work_dir / filename
                    abort_res_candidates = False
                    try:
                        size_bytes = download_file(
                            pd_id=cand.pd_id,
                            dest_path=local_tmp,
                            session=session,
                            expected_size=info.size_bytes,
                            timeout=config.download_timeout,
                        )
                        breaker.record_success()
                        rclone.moveto(local_tmp, remote_dest)
                    except PixeldrainTakedownError as exc:
                        summary["dead_links_skipped"] += 1
                        logger.info("DMCA/legal takedown %s (%s %s), falling back: %s", cand.pd_id, post.slug, res, exc)
                        continue
                    except PixeldrainDeadLinkError as exc:
                        summary["dead_links_skipped"] += 1
                        logger.info("Dead download link %s (%s %s), falling back: %s", cand.pd_id, post.slug, res, exc)
                        continue
                    except PixeldrainRateLimitError as exc:
                        had_transient_failure = True
                        opened, backoff = breaker.record_rate_limit()
                        summary["rate_limit_hits"] = breaker.total_hits
                        summary["files_failed"] += 1
                        summary["errors"].append(f"{post.slug}|{res}|{cand.pd_id}: {exc}")
                        logger.warning("Pixeldrain rate-limit on download %s: %s", cand.pd_id, exc)
                        if opened:
                            warn = "Pixeldrain circuit breaker opened after 3 consecutive rate-limits; stopping run cleanly."
                            logger.warning("%s", warn)
                            summary["stopped_by_rate_limit"] = True
                            summary["warnings"].append(warn)
                            halt_all = True
                            stopped_mid_episode = True
                            break
                        time.sleep(backoff)
                        continue
                    except RcloneRateLimitError as exc:
                        had_transient_failure = True
                        abort_res_candidates = True
                        logger.warning(
                            "Drive rate-limit persisted after retries for %s %s pd_id=%s; deferring to next run: %s",
                            post.slug,
                            res,
                            cand.pd_id,
                            exc,
                        )
                        summary["files_failed"] += 1
                        summary["errors"].append(f"{post.slug}|{res}|{cand.pd_id}: {exc}")
                    except RcloneError as exc:
                        had_transient_failure = True
                        abort_res_candidates = True
                        logger.warning(
                            "Failed uploading %s %s pd_id=%s to Drive: %s",
                            post.slug,
                            res,
                            cand.pd_id,
                            exc,
                        )
                        summary["files_failed"] += 1
                        summary["errors"].append(f"{post.slug}|{res}|{cand.pd_id}: {exc}")
                    except (PixeldrainError, OSError) as exc:
                        logger.warning(
                            "Failed %s %s candidate pd_id=%s: %s",
                            post.slug,
                            res,
                            cand.pd_id,
                            exc,
                        )
                        summary["files_failed"] += 1
                        summary["errors"].append(f"{post.slug}|{res}|{cand.pd_id}: {exc}")
                        continue
                    finally:
                        if local_tmp.exists():
                            local_tmp.unlink(missing_ok=True)
                        part_file = local_tmp.with_suffix(local_tmp.suffix + ".part")
                        if part_file.exists():
                            part_file.unlink(missing_ok=True)

                    if abort_res_candidates:
                        break

                    drive_file_id = rclone.get_file_id(remote_dest)
                    done_ts = now_iso(config.tz)
                    record["files"][res] = build_file_entry(
                        filename=filename,
                        container=info.container,
                        pd_id=cand.pd_id,
                        size_bytes=size_bytes,
                        downloaded_at=done_ts,
                        drive_file_id=drive_file_id,
                    )
                    seen_pd_ids[cand.pd_id] = f"{post.slug}:{res}"
                    summary["files_uploaded"] += 1
                    uploaded_for_res = True
                    need_quota_refresh = True
                    dirty = True
                    logger.info(
                        "Uploaded %s (%s, %d bytes, drive_file_id=%s)",
                        remote_dest,
                        info.container.upper(),
                        size_bytes,
                        drive_file_id or "null",
                    )
                    break  # Max 1 successful file per resolution (no _alt2)

                if halt_all:
                    break

                if not uploaded_for_res and candidates:
                    logger.warning("All candidates exhausted for %s [%s]", post.slug, res)

            if not config.dry_run:
                all_done = all(res in record["files"] for res in config.target_resolutions)
                if not all_done and not halt_all and not stopped_mid_episode and not had_transient_failure:
                    record["check_attempts"] = int(record.get("check_attempts") or 0) + 1
                _update_episode_status(
                    record=record,
                    target_resolutions=config.target_resolutions,
                    max_check_attempts=config.max_check_attempts,
                    timestamp=now_iso(config.tz),
                )
                if was_existing_partial and record.get("status") == "complete":
                    summary["partials_recovered"] += 1
    finally:
        summary["finished_at"] = now_iso(config.tz)
        if not config.dry_run and not fast_exit:
            # Refresh quota at the end only when files were uploaded so we save Drive API calls
            if summary["files_uploaded"] > 0:
                drive_info = _query_drive_quota(rclone, config.rclone_remote, dry_run=False)
                summary["drive_quota"] = drive_info
            try:
                upload_history_bundle(
                    rclone=rclone,
                    history=history,
                    last_run=summary,
                    history_remote_path=config.history_remote_path,
                    last_run_remote_path=config.last_run_remote_path,
                    backups_remote_dir=config.backups_remote_dir,
                    index_remote_path=config.index_remote_path,
                    work_dir=config.work_dir,
                    tz=config.tz,
                    target_resolutions=config.target_resolutions,
                    backup_keep_days=config.backup_keep_days,
                    drive_info=drive_info,
                    min_drive_free_gb=config.min_drive_free_gb,
                )
                logger.info("Saved metadata bundle (_meta/* and _INDEX.md) to %s", config.rclone_remote)
            except Exception as exc:
                logger.error("Failed uploading metadata bundle: %s", exc)
                summary["errors"].append(f"save_meta: {exc}")
                return 1
        else:
            logger.info("[DRY-RUN] Skipping metadata upload to %s", config.rclone_remote)

    logger.info(
        "Run finished: seen=%d skipped=%d partials_recovered=%d uploaded=%d failed=%d dead_skipped=%d rate_limits=%d",
        summary["episodes_seen"],
        summary["episodes_skipped"],
        summary["partials_recovered"],
        summary["files_uploaded"],
        summary["files_failed"],
        summary["dead_links_skipped"],
        summary["rate_limit_hits"],
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Anime Auto Uploader (Samehadaku -> Pixeldrain -> GDrive)")
    parser.add_argument("--dry-run", action="store_true", help="Simulate run without uploading or writing history")
    parser.add_argument("--max-episodes", type=int, default=None, help="Limit number of episodes processed (useful for dry-run)")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    _configure_logging(verbose=args.verbose)
    config = Config.from_env()
    if args.dry_run:
        config = Config(**{**config.__dict__, "dry_run": True})
    return run(config, max_episodes=args.max_episodes)


if __name__ == "__main__":
    sys.exit(main())
