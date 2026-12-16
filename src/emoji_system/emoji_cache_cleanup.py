"""表情包缓存自动清理任务。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Protocol, Sequence, Set

from sqlalchemy import delete, update
from sqlmodel import col, select

import asyncio

from src.common.database.database import get_db_session
from src.common.database.database_model import Images, ImageType
from src.common.logger import get_logger
from src.common.paths import get_instance_root
from src.common.utils.image_path import StoredImagePathError, resolve_stored_image_path

logger = get_logger("emoji_cache_cleanup")

PROJECT_ROOT = get_instance_root()
EMOJI_DIR = PROJECT_ROOT / "data" / "emoji"
_CACHE_EMOJI_EXTENSIONS = {
    ".avif",
    ".bmp",
    ".gif",
    ".jpeg",
    ".jpg",
    ".mpo",
    ".png",
    ".webp",
}
_DISABLED_POLL_SECONDS = 300
_CLEANUP_BATCH_SIZE = 1000
_WRITE_CHUNK_SIZE = 500


class EmojiCacheCleanupConfigLike(Protocol):
    enabled: bool
    check_interval_hours: float
    emoji_file_retention_days: int
    no_file_record_retention_days: int


@dataclass(frozen=True, slots=True)
class _EmojiCleanupRow:
    id: int
    full_path: str
    is_registered: bool
    is_banned: bool
    no_file_flag: bool
    file_missing_since: datetime | None
    last_used_time: datetime | None
    register_time: datetime | None
    record_time: datetime | None


@dataclass
class EmojiCacheCleanupResult:
    removed_files: int = 0
    removed_bytes: int = 0
    marked_no_file_records: int = 0
    removed_orphan_files: int = 0
    removed_orphan_bytes: int = 0
    removed_records: int = 0
    restored_file_flags: int = 0
    skipped_registered_files: int = 0

    @property
    def changed(self) -> bool:
        return any(
            (
                self.removed_files,
                self.removed_bytes,
                self.marked_no_file_records,
                self.removed_orphan_files,
                self.removed_orphan_bytes,
                self.removed_records,
                self.restored_file_flags,
            )
        )


def _interval_seconds(config: EmojiCacheCleanupConfigLike) -> float:
    return max(float(config.check_interval_hours or 0) * 3600.0, 60.0)


def _row_reference_time(row: _EmojiCleanupRow, fallback: datetime) -> datetime:
    return row.last_used_time or row.register_time or row.record_time or fallback


def _resolve_path(path_text: str | None) -> Path | None:
    if not path_text:
        return None
    try:
        return resolve_stored_image_path(path_text)
    except (OSError, RuntimeError, StoredImagePathError):
        return None


def _is_cache_emoji_path(path: Path | None, emoji_root: Path) -> bool:
    if path is None or path.suffix.lower() not in _CACHE_EMOJI_EXTENSIONS:
        return False
    try:
        path.relative_to(emoji_root)
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def _load_emoji_cleanup_rows() -> list[_EmojiCleanupRow]:
    """短投影读取全部表情包记录，查询完毕立即归还数据库连接。"""
    with get_db_session(auto_commit=False) as session:
        statement = select(
            col(Images.id),
            col(Images.full_path),
            col(Images.is_registered),
            col(Images.is_banned),
            col(Images.no_file_flag),
            col(Images.file_missing_since),
            col(Images.last_used_time),
            col(Images.register_time),
            col(Images.record_time),
        ).where(col(Images.image_type) == ImageType.EMOJI)
        return [
            _EmojiCleanupRow(
                id=int(row_id),
                full_path=full_path,
                is_registered=bool(is_registered),
                is_banned=bool(is_banned),
                no_file_flag=bool(no_file_flag),
                file_missing_since=file_missing_since,
                last_used_time=last_used_time,
                register_time=register_time,
                record_time=record_time,
            )
            for (
                row_id,
                full_path,
                is_registered,
                is_banned,
                no_file_flag,
                file_missing_since,
                last_used_time,
                register_time,
                record_time,
            ) in session.exec(statement).all()
            if row_id is not None
        ]


def _apply_emoji_cleanup_mutations(
    *,
    mark_no_file_ids: Sequence[int],
    restore_file_ids: Sequence[int],
    expired_ids: Sequence[int],
    now: datetime,
    record_cutoff: datetime,
    result: EmojiCacheCleanupResult,
) -> None:
    """短事务批量提交表情包缓存状态更新与过期无文件记录删除。"""
    if not mark_no_file_ids and not restore_file_ids and not expired_ids:
        return

    with get_db_session() as session:
        for start in range(0, len(mark_no_file_ids), _WRITE_CHUNK_SIZE):
            chunk = mark_no_file_ids[start : start + _WRITE_CHUNK_SIZE]
            session.execute(
                update(Images)
                .where(
                    col(Images.id).in_(chunk),
                    col(Images.image_type) == ImageType.EMOJI,
                    col(Images.is_registered).is_(False),
                )
                .values(no_file_flag=True, file_missing_since=now)
            )
        for start in range(0, len(restore_file_ids), _WRITE_CHUNK_SIZE):
            chunk = restore_file_ids[start : start + _WRITE_CHUNK_SIZE]
            session.execute(
                update(Images)
                .where(
                    col(Images.id).in_(chunk),
                    col(Images.image_type) == ImageType.EMOJI,
                    col(Images.is_registered).is_(False),
                )
                .values(no_file_flag=False, file_missing_since=None)
            )
        for start in range(0, len(expired_ids), _WRITE_CHUNK_SIZE):
            chunk = expired_ids[start : start + _WRITE_CHUNK_SIZE]
            # 扫描过程中可能有用户禁用、注册或恢复表情，删除时再次核对状态。
            removed = session.exec(
                delete(Images).where(
                    col(Images.id).in_(chunk),
                    col(Images.image_type) == ImageType.EMOJI,
                    col(Images.is_registered).is_(False),
                    col(Images.is_banned).is_(False),
                    col(Images.no_file_flag).is_(True),
                    col(Images.file_missing_since) <= record_cutoff,
                )
            )
            result.removed_records += removed.rowcount


def _cleanup_unregistered_emojis(
    *,
    result: EmojiCacheCleanupResult,
    now: datetime,
    file_cutoff: datetime,
    record_cutoff: datetime,
    batch_size: int,
    emoji_root: Path,
) -> tuple[Set[Path], Set[Path]]:
    rows = _load_emoji_cleanup_rows()
    processed_records = 0
    mark_no_file_ids: List[int] = []
    restore_file_ids: List[int] = []
    expired_ids: List[int] = []
    registered_paths: Set[Path] = set()
    tracked_paths: Set[Path] = set()
    unregistered_items: List[tuple[_EmojiCleanupRow, Path | None, Path | None]] = []

    for row in rows:
        resolved_path = _resolve_path(row.full_path)
        cache_path = resolved_path if _is_cache_emoji_path(resolved_path, emoji_root) else None
        if cache_path is not None:
            tracked_paths.add(cache_path)
            if row.is_registered:
                registered_paths.add(cache_path)
        if not row.is_registered:
            unregistered_items.append((row, resolved_path, cache_path))

    for row, resolved_path, cache_path in unregistered_items:
        if processed_records >= batch_size:
            break

        file_exists = resolved_path is not None and resolved_path.is_file()
        if not file_exists:
            if not row.no_file_flag or row.file_missing_since is None:
                mark_no_file_ids.append(row.id)
                result.marked_no_file_records += 1
                processed_records += 1
            elif not row.is_banned and row.file_missing_since <= record_cutoff:
                expired_ids.append(row.id)
                processed_records += 1
            continue

        if row.no_file_flag:
            restore_file_ids.append(row.id)
            result.restored_file_flags += 1
            processed_records += 1
            continue

        if _row_reference_time(row, now) > file_cutoff:
            continue
        if cache_path is None:
            logger.warning(f"跳过不在表情包缓存目录内的文件清理: {row.full_path}")
            continue
        if cache_path in registered_paths:
            result.skipped_registered_files += 1
            continue

        try:
            file_size = cache_path.stat().st_size
            cache_path.unlink()
        except OSError as exc:
            logger.warning(f"清理表情包缓存文件失败: {cache_path}, error={exc}")
            continue

        mark_no_file_ids.append(row.id)
        result.removed_files += 1
        result.removed_bytes += file_size
        result.marked_no_file_records += 1
        processed_records += 1

    _apply_emoji_cleanup_mutations(
        mark_no_file_ids=mark_no_file_ids,
        restore_file_ids=restore_file_ids,
        expired_ids=expired_ids,
        now=now,
        record_cutoff=record_cutoff,
        result=result,
    )
    return registered_paths, tracked_paths


def _cleanup_orphan_emoji_files(
    *,
    result: EmojiCacheCleanupResult,
    registered_paths: Set[Path],
    tracked_paths: Set[Path],
    cutoff_time: datetime,
    batch_size: int,
    emoji_root: Path,
) -> None:
    if not EMOJI_DIR.exists() or not EMOJI_DIR.is_dir():
        return

    cutoff_timestamp = cutoff_time.timestamp()

    for file_path in EMOJI_DIR.rglob("*"):
        if result.removed_orphan_files >= batch_size:
            break
        if not file_path.is_file() or file_path.suffix.lower() not in _CACHE_EMOJI_EXTENSIONS:
            continue

        try:
            resolved_path = file_path.resolve()
            resolved_path.relative_to(emoji_root)
            file_stat = file_path.stat()
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning(f"读取孤立表情包缓存文件失败: {file_path}, error={exc}")
            continue

        if resolved_path in registered_paths:
            result.skipped_registered_files += 1
            continue
        if resolved_path in tracked_paths or file_stat.st_mtime > cutoff_timestamp:
            continue

        try:
            file_path.unlink()
        except OSError as exc:
            logger.warning(f"清理孤立表情包缓存文件失败: {file_path}, error={exc}")
            continue

        result.removed_orphan_files += 1
        result.removed_orphan_bytes += file_stat.st_size


def run_emoji_cache_cleanup(config: EmojiCacheCleanupConfigLike) -> EmojiCacheCleanupResult:
    """清理未注册表情：短投影读取 → 释池后单次 resolve 清理文件 → 短批写提交。"""
    now = datetime.now()
    file_cutoff = now - timedelta(days=max(1, int(config.emoji_file_retention_days or 1)))
    record_cutoff = now - timedelta(days=max(1, int(config.no_file_record_retention_days or 1)))
    emoji_root = EMOJI_DIR.resolve()
    result = EmojiCacheCleanupResult()
    registered_paths, tracked_paths = _cleanup_unregistered_emojis(
        result=result,
        now=now,
        file_cutoff=file_cutoff,
        record_cutoff=record_cutoff,
        batch_size=_CLEANUP_BATCH_SIZE,
        emoji_root=emoji_root,
    )
    _cleanup_orphan_emoji_files(
        result=result,
        registered_paths=registered_paths,
        tracked_paths=tracked_paths,
        cutoff_time=file_cutoff,
        batch_size=_CLEANUP_BATCH_SIZE,
        emoji_root=emoji_root,
    )

    if result.changed:
        logger.info(
            "表情包缓存自动清理完成："
            f"删除未注册文件 {result.removed_files} 个/{result.removed_bytes} 字节，"
            f"删除孤立文件 {result.removed_orphan_files} 个/{result.removed_orphan_bytes} 字节，"
            f"标记无文件记录 {result.marked_no_file_records} 条，"
            f"删除未注册无文件记录 {result.removed_records} 条，"
            f"恢复文件状态 {result.restored_file_flags} 条，"
            f"跳过已注册表情 {result.skipped_registered_files} 个"
        )
    return result


async def periodic_emoji_cache_cleanup() -> None:
    """按配置周期执行表情包缓存清理。"""
    from src.config.config import global_config

    while True:
        config = global_config.emoji.cache_cleanup
        interval_seconds = _interval_seconds(config)

        if config.enabled:
            try:
                await asyncio.to_thread(run_emoji_cache_cleanup, config)
            except Exception as exc:
                logger.error(f"表情包缓存自动清理失败: {exc}", exc_info=True)

        await asyncio.sleep(interval_seconds if config.enabled else _DISABLED_POLL_SECONDS)
