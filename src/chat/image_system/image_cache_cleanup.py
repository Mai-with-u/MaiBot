"""图片缓存自动清理任务。"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol, Sequence

from sqlalchemy import delete, update
from sqlmodel import col, select

import asyncio

from src.common.paths import get_instance_root
from src.common.database.database import get_db_session
from src.common.database.database_model import Images, ImageType
from src.common.logger import get_logger
from src.common.utils.image_path import StoredImagePathError, resolve_stored_image_path

logger = get_logger("image_cache_cleanup")

PROJECT_ROOT = get_instance_root()
IMAGE_DIR = PROJECT_ROOT / "data" / "images"
_CACHE_IMAGE_EXTENSIONS = {
    ".avif",
    ".bmp",
    ".gif",
    ".jpeg",
    ".jpg",
    ".png",
    ".webp",
}
_DISABLED_POLL_SECONDS = 300
_CLEANUP_BATCH_SIZE = 1000
_WRITE_CHUNK_SIZE = 500


class ImageCacheCleanupConfigLike(Protocol):
    enabled: bool
    check_interval_hours: float
    image_file_retention_days: int
    no_file_result_retention_days: int


@dataclass(frozen=True, slots=True)
class _ImageCleanupRow:
    id: int
    full_path: str
    no_file_flag: bool
    last_used_time: datetime | None
    record_time: datetime | None


@dataclass
class ImageCacheCleanupResult:
    removed_files: int = 0
    removed_bytes: int = 0
    marked_no_file_records: int = 0
    removed_orphan_files: int = 0
    removed_orphan_bytes: int = 0
    removed_records: int = 0
    restored_file_flags: int = 0
    skipped_outside_cache_files: int = 0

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


def _interval_seconds(config: ImageCacheCleanupConfigLike) -> float:
    return max(float(config.check_interval_hours or 0) * 3600.0, 60.0)


def _row_reference_time(row: _ImageCleanupRow, fallback: datetime) -> datetime:
    return row.last_used_time or row.record_time or fallback


def _resolve_path(path_text: str | None) -> Path | None:
    if not path_text:
        return None
    try:
        return resolve_stored_image_path(path_text)
    except (OSError, RuntimeError, StoredImagePathError):
        return None


def _is_cache_image_path(path: Path | None, image_root: Path) -> bool:
    if path is None or path.suffix.lower() not in _CACHE_IMAGE_EXTENSIONS:
        return False
    try:
        path.relative_to(image_root)
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def _load_image_cleanup_rows() -> list[_ImageCleanupRow]:
    """短投影读取全部普通图片记录，查询完毕立即归还数据库连接。"""
    with get_db_session(auto_commit=False) as session:
        statement = select(
            col(Images.id),
            col(Images.full_path),
            col(Images.no_file_flag),
            col(Images.last_used_time),
            col(Images.record_time),
        ).where(col(Images.image_type) == ImageType.IMAGE)
        return [
            _ImageCleanupRow(
                id=int(row_id),
                full_path=full_path,
                no_file_flag=bool(no_file_flag),
                last_used_time=last_used_time,
                record_time=record_time,
            )
            for row_id, full_path, no_file_flag, last_used_time, record_time in session.exec(statement).all()
            if row_id is not None
        ]


def _cleanup_orphan_image_files(
    *,
    tracked_cache_paths: set[Path],
    image_root: Path,
    cutoff_time: datetime,
    batch_size: int,
    result: ImageCacheCleanupResult,
) -> None:
    if not IMAGE_DIR.exists() or not IMAGE_DIR.is_dir():
        return

    cutoff_timestamp = cutoff_time.timestamp()
    for file_path in IMAGE_DIR.rglob("*"):
        if result.removed_orphan_files >= batch_size:
            break
        if not file_path.is_file() or file_path.suffix.lower() not in _CACHE_IMAGE_EXTENSIONS:
            continue

        try:
            resolved_path = file_path.resolve()
            resolved_path.relative_to(image_root)
            file_stat = file_path.stat()
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning(f"读取孤立图片缓存文件失败: {file_path}, error={exc}")
            continue

        if resolved_path in tracked_cache_paths or file_stat.st_mtime > cutoff_timestamp:
            continue

        try:
            file_path.unlink()
        except OSError as exc:
            logger.warning(f"清理孤立图片缓存文件失败: {file_path}, error={exc}")
            continue

        result.removed_orphan_files += 1
        result.removed_orphan_bytes += file_stat.st_size


def _apply_cleanup_mutations(
    *,
    mark_no_file_ids: Sequence[int],
    restore_file_ids: Sequence[int],
    delete_record_ids: Sequence[int],
) -> None:
    """短事务批量提交图片缓存状态更新与过期无文件记录删除。"""
    if not mark_no_file_ids and not restore_file_ids and not delete_record_ids:
        return

    with get_db_session() as session:
        for start in range(0, len(mark_no_file_ids), _WRITE_CHUNK_SIZE):
            chunk = mark_no_file_ids[start : start + _WRITE_CHUNK_SIZE]
            session.execute(
                update(Images)
                .where(col(Images.image_type) == ImageType.IMAGE, col(Images.id).in_(chunk))
                .values(no_file_flag=True)
            )
        for start in range(0, len(restore_file_ids), _WRITE_CHUNK_SIZE):
            chunk = restore_file_ids[start : start + _WRITE_CHUNK_SIZE]
            session.execute(
                update(Images)
                .where(col(Images.image_type) == ImageType.IMAGE, col(Images.id).in_(chunk))
                .values(no_file_flag=False)
            )
        for start in range(0, len(delete_record_ids), _WRITE_CHUNK_SIZE):
            chunk = delete_record_ids[start : start + _WRITE_CHUNK_SIZE]
            session.execute(
                delete(Images).where(col(Images.image_type) == ImageType.IMAGE, col(Images.id).in_(chunk))
            )


def run_image_cache_cleanup(config: ImageCacheCleanupConfigLike) -> ImageCacheCleanupResult:
    """执行一次图片缓存清理：短投影读取 → 释池后单次 resolve 清理文件 → 短批写提交。"""
    now = datetime.now()
    file_cutoff = now - timedelta(days=max(1, int(config.image_file_retention_days or 1)))
    result_cutoff = now - timedelta(days=max(1, int(config.no_file_result_retention_days or 1)))
    rows = _load_image_cleanup_rows()

    result = ImageCacheCleanupResult()
    image_root = IMAGE_DIR.resolve()
    tracked_cache_paths: set[Path] = set()
    mark_no_file_ids: list[int] = []
    restore_file_ids: list[int] = []
    delete_record_ids: list[int] = []
    tracked_batch = 0
    result_batch = 0

    for row in rows:
        resolved_path = _resolve_path(row.full_path)
        is_cache_path = _is_cache_image_path(resolved_path, image_root)
        if is_cache_path and resolved_path is not None:
            tracked_cache_paths.add(resolved_path)

        file_exists = resolved_path is not None and resolved_path.is_file()
        if file_exists:
            if row.no_file_flag:
                if result_batch < _CLEANUP_BATCH_SIZE:
                    restore_file_ids.append(row.id)
                    result.restored_file_flags += 1
                    result_batch += 1
                continue

            if tracked_batch >= _CLEANUP_BATCH_SIZE or _row_reference_time(row, now) > file_cutoff:
                continue
            if not is_cache_path or resolved_path is None:
                result.skipped_outside_cache_files += 1
                logger.debug(f"跳过不在图片缓存目录内的图片文件清理: {row.full_path}")
                continue
            try:
                file_size = resolved_path.stat().st_size
                resolved_path.unlink()
            except OSError as exc:
                logger.warning(f"清理图片缓存文件失败: {resolved_path}, error={exc}")
                continue

            mark_no_file_ids.append(row.id)
            result.removed_files += 1
            result.removed_bytes += file_size
            result.marked_no_file_records += 1
            tracked_batch += 1
            continue

        if not row.no_file_flag:
            if tracked_batch < _CLEANUP_BATCH_SIZE or result_batch < _CLEANUP_BATCH_SIZE:
                mark_no_file_ids.append(row.id)
                result.marked_no_file_records += 1
                tracked_batch += 1
                result_batch += 1
            continue

        if result_batch < _CLEANUP_BATCH_SIZE and _row_reference_time(row, now) <= result_cutoff:
            delete_record_ids.append(row.id)
            result.removed_records += 1
            result_batch += 1

    _cleanup_orphan_image_files(
        tracked_cache_paths=tracked_cache_paths,
        image_root=image_root,
        cutoff_time=file_cutoff,
        batch_size=_CLEANUP_BATCH_SIZE,
        result=result,
    )
    _apply_cleanup_mutations(
        mark_no_file_ids=mark_no_file_ids,
        restore_file_ids=restore_file_ids,
        delete_record_ids=delete_record_ids,
    )

    if result.changed or result.skipped_outside_cache_files:
        logger.info(
            "图片缓存自动清理完成："
            f"删除文件 {result.removed_files} 个/{result.removed_bytes} 字节，"
            f"删除孤立文件 {result.removed_orphan_files} 个/{result.removed_orphan_bytes} 字节，"
            f"标记无文件记录 {result.marked_no_file_records} 条，"
            f"删除识别结果 {result.removed_records} 条，"
            f"恢复文件状态 {result.restored_file_flags} 条，"
            f"跳过缓存目录外文件 {result.skipped_outside_cache_files} 个"
        )
    return result


async def periodic_image_cache_cleanup() -> None:
    """按配置周期执行图片缓存清理。"""
    from src.config.config import global_config

    while True:
        config = global_config.visual.image_cache_cleanup
        interval_seconds = _interval_seconds(config)

        if config.enabled:
            try:
                await asyncio.to_thread(run_image_cache_cleanup, config)
            except Exception as exc:
                logger.error(f"图片缓存自动清理失败: {exc}", exc_info=True)

        await asyncio.sleep(interval_seconds if config.enabled else _DISABLED_POLL_SECONDS)
