"""Media Storage Cleaner Service.

Manages disk hygiene for the ./media directory:
1. Immediate removal of local media files upon post publication (PUBLISHED) or rejection (REJECTED).
2. Scheduled cleanup (every 48 hours / configurable) of stale unreviewed drafts (>48 hours),
   temporary debug masks/inpaint artifacts, zero-byte files, and orphan files.
3. Preserves database MediaItem records and perceptual hashes so duplicate detection remains 100% intact.
"""

from __future__ import annotations

import asyncio
import datetime
from pathlib import Path
from typing import Dict, List, Optional, Set
from loguru import logger
from sqlalchemy import select

from src.config import Settings, get_settings
from src.database.models import ModerationStatus, MediaItem, Post
from src.database.session import get_db_session

# Patterns of temporary debug / inpainting files generated during testing or watermarking
_TEMP_DEBUG_PREFIXES = (
    "test_",
    "res_",
    "smart_",
    "stroke_",
    "roi_debug",
    "verified_",
)


async def delete_post_media_files(post_id: int) -> int:
    """
    Delete physical media files associated with post_id from disk.
    Leaves database MediaItem records and perceptual hashes intact for deduplication.
    """
    deleted_count = 0
    file_paths: List[Path] = []
    try:
        async with get_db_session() as session:
            stmt = select(MediaItem.file_path).where(MediaItem.post_id == post_id)
            res = await session.execute(stmt)
            file_paths = [Path(fp) for fp in res.scalars().all() if fp]
    except Exception as exc:
        logger.error(f"Error querying media files for post #{post_id}: {exc}")
        return 0

    for file_path in file_paths:
        for attempt in range(3):
            try:
                if file_path.is_file():
                    file_path.unlink(missing_ok=True)
                    deleted_count += 1
                break
            except PermissionError as exc:
                if attempt < 2:
                    await asyncio.sleep(0.25)
                else:
                    logger.warning(f"Could not remove media file {file_path}: {exc}")
            except Exception as exc:
                logger.warning(f"Could not remove media file {file_path}: {exc}")
                break

    if deleted_count > 0:
        logger.info(f"Purged {deleted_count} local media file(s) for post #{post_id} from disk.")

    return deleted_count


class MediaCleanerService:
    """Background service that periodically sweeps and cleans stale and orphan media files."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings: Settings = settings or get_settings()
        self.media_dir: Path = Path(self.settings.MEDIA_DIR)
        self.max_age_hours: int = getattr(self.settings, "MEDIA_CLEANUP_TTL_HOURS", 48)
        self.sweep_interval_hours: int = getattr(self.settings, "MEDIA_CLEANUP_INTERVAL_HOURS", 12)
        self._is_running: bool = False
        self._task: Optional[asyncio.Task] = None

    async def start(self) -> None:
        """Start periodic background media cleaner task."""
        self._is_running = True
        self._task = asyncio.create_task(self._scheduler_loop())
        logger.info(
            f"MediaCleanerService started (TTL: {self.max_age_hours}h, sweep interval: {self.sweep_interval_hours}h)."
        )

    async def stop(self) -> None:
        """Stop background media cleaner task cleanly."""
        self._is_running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("MediaCleanerService stopped.")

    async def run_cleanup(self) -> Dict[str, int]:
        """
        Execute full cleanup pass:
        1. Remove files for already PUBLISHED, REJECTED, or DUPLICATE posts.
        2. Remove files for stale PENDING posts older than max_age_hours.
        3. Remove temporary debug and zero-byte files from media_dir.
        4. Remove unreferenced orphan files in media_dir older than max_age_hours.
        """
        stats = {
            "resolved_posts_files_deleted": 0,
            "stale_pending_files_deleted": 0,
            "temp_debug_files_deleted": 0,
            "orphan_files_deleted": 0,
            "bytes_reclaimed": 0,
        }

        if not self.media_dir.exists():
            return stats

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        cutoff_time = now_utc - datetime.timedelta(hours=self.max_age_hours)

        # 1. Clean resolved posts (PUBLISHED, REJECTED, DUPLICATE)
        try:
            async with get_db_session() as session:
                resolved_stmt = (
                    select(MediaItem.file_path)
                    .join(Post, MediaItem.post_id == Post.id)
                    .where(
                        Post.moderation_status.in_([
                            ModerationStatus.PUBLISHED,
                            ModerationStatus.REJECTED,
                            ModerationStatus.DUPLICATE,
                        ])
                    )
                )
                res = await session.execute(resolved_stmt)
                resolved_paths = res.scalars().all()

                for path_str in resolved_paths:
                    if not path_str:
                        continue
                    p = Path(path_str)
                    if p.is_file():
                        try:
                            fsize = p.stat().st_size
                            p.unlink(missing_ok=True)
                            stats["resolved_posts_files_deleted"] += 1
                            stats["bytes_reclaimed"] += fsize
                        except Exception as e:
                            logger.debug(f"Failed to unlink resolved media file {p}: {e}")
        except Exception as exc:
            logger.warning(f"Error querying resolved posts media for cleanup: {exc}")

        # 2. Clean stale PENDING posts older than max_age_hours
        try:
            async with get_db_session() as session:
                stale_stmt = (
                    select(MediaItem.file_path)
                    .join(Post, MediaItem.post_id == Post.id)
                    .where(
                        Post.moderation_status == ModerationStatus.PENDING,
                        Post.created_at < cutoff_time,
                    )
                )
                res = await session.execute(stale_stmt)
                stale_paths = res.scalars().all()

                for path_str in stale_paths:
                    if not path_str:
                        continue
                    p = Path(path_str)
                    if p.is_file():
                        try:
                            fsize = p.stat().st_size
                            p.unlink(missing_ok=True)
                            stats["stale_pending_files_deleted"] += 1
                            stats["bytes_reclaimed"] += fsize
                        except Exception as e:
                            logger.debug(f"Failed to unlink stale pending media file {p}: {e}")
        except Exception as exc:
            logger.warning(f"Error querying stale pending posts media for cleanup: {exc}")

        # 3. Query active media paths that must be preserved (QUEUED posts or recent PENDING posts)
        active_paths_set: Set[str] = set()
        try:
            async with get_db_session() as session:
                active_stmt = (
                    select(MediaItem.file_path)
                    .join(Post, MediaItem.post_id == Post.id)
                    .where(
                        (Post.moderation_status == ModerationStatus.QUEUED)
                        | (
                            (Post.moderation_status == ModerationStatus.PENDING)
                            & (Post.created_at >= cutoff_time)
                        )
                    )
                )
                res = await session.execute(active_stmt)
                for path_str in res.scalars().all():
                    if path_str:
                        try:
                            active_paths_set.add(Path(path_str).resolve().as_posix())
                        except Exception:
                            pass
        except Exception as exc:
            logger.warning(f"Error querying active media paths: {exc}")

        # 4. Scan media directory for temporary debug files and orphans
        try:
            now_ts = datetime.datetime.now().timestamp()
            cutoff_seconds = self.max_age_hours * 3600

            for entry in self.media_dir.iterdir():
                if not entry.is_file():
                    continue

                fname = entry.name.lower()

                # Clean zero-byte corrupted files
                try:
                    fsize = entry.stat().st_size
                except Exception:
                    fsize = 0

                if fsize == 0:
                    try:
                        entry.unlink(missing_ok=True)
                        stats["temp_debug_files_deleted"] += 1
                        continue
                    except Exception:
                        pass

                # Clean known temporary debug/mask files
                if any(fname.startswith(prefix) for prefix in _TEMP_DEBUG_PREFIXES) or fname.endswith(".tmp"):
                    try:
                        entry.unlink(missing_ok=True)
                        stats["temp_debug_files_deleted"] += 1
                        stats["bytes_reclaimed"] += fsize
                        continue
                    except Exception as e:
                        logger.debug(f"Failed to unlink temp file {entry}: {e}")
                        continue

                # Check if file is an orphan (not referenced in active paths) and older than cutoff
                try:
                    file_mtime = entry.stat().st_mtime
                    file_age = now_ts - file_mtime
                    resolved_posix = entry.resolve().as_posix()

                    if file_age > cutoff_seconds and resolved_posix not in active_paths_set:
                        entry.unlink(missing_ok=True)
                        stats["orphan_files_deleted"] += 1
                        stats["bytes_reclaimed"] += fsize
                except Exception as e:
                    logger.debug(f"Failed checking orphan file {entry}: {e}")

        except Exception as exc:
            logger.warning(f"Error scanning media directory for orphans: {exc}")

        reclaimed_mb = round(stats["bytes_reclaimed"] / (1024 * 1024), 2)
        total_deleted = (
            stats["resolved_posts_files_deleted"]
            + stats["stale_pending_files_deleted"]
            + stats["temp_debug_files_deleted"]
            + stats["orphan_files_deleted"]
        )
        if total_deleted > 0:
            logger.info(
                f"Media storage cleanup complete: purged {total_deleted} file(s), "
                f"reclaimed {reclaimed_mb} MB of disk space. (Details: {stats})"
            )
        else:
            logger.debug("Media storage cleanup complete: 0 stale files found.")

        return stats

    async def _scheduler_loop(self) -> None:
        """Run initial cleanup sweep on startup, then repeat every sweep_interval_hours."""
        # Initial cleanup pass 30 seconds after startup
        try:
            await asyncio.sleep(30)
            await self.run_cleanup()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning(f"Initial media cleanup pass error: {exc}")

        # Periodic loop
        interval_seconds = max(3600, self.sweep_interval_hours * 3600)
        while self._is_running:
            try:
                await asyncio.sleep(interval_seconds)
                if not self._is_running:
                    break
                await self.run_cleanup()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Error in MediaCleanerService loop: {exc}")


_shared_media_cleaner: Optional[MediaCleanerService] = None


def get_media_cleaner_service() -> MediaCleanerService:
    """Return shared singleton MediaCleanerService."""
    global _shared_media_cleaner
    if _shared_media_cleaner is None:
        _shared_media_cleaner = MediaCleanerService()
    return _shared_media_cleaner
