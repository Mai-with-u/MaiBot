"""
系统控制路由

提供系统重启、状态查询等功能
"""

from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Dict, Iterable, List, Literal, Optional, Sequence, Set, Tuple, TypeVar, cast

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, inspect, or_, text
from sqlmodel import col, select

import asyncio
import errno
import hashlib
import mimetypes
import os
import sqlite3
import threading
import time

from src.common.paths import get_instance_root
from src.common.database.database import engine, get_db_session
from src.common.database.database_model import Images, ImageType
from src.common.logger import get_logger
from src.common.update_notice import (
    build_debug_update_notice,
    get_changelog_history,
    get_pending_update_notice,
    mark_update_notice_seen,
)
from src.common.utils.audio_format import detect_audio_format
from src.common.utils.image_path import StoredImagePathError, resolve_stored_image_path, serialize_stored_image_path
from src.common.utils.utils_file import FileUtils
from src.config.config import MMC_VERSION
from src.plugin_runtime.update_compatibility_notice import collect_update_incompatible_plugins
from src.webui.services.voice_playback import silk_to_wav

router = APIRouter(prefix="/system", tags=["system"])
logger = get_logger("webui_system")

_start_time = time.time()
_PROJECT_ROOT = get_instance_root()
_DATA_DIR = _PROJECT_ROOT / "data"
_IMAGE_DIR = _DATA_DIR / "images"
_EMOJI_DIR = _DATA_DIR / "emoji"
_EMOJI_THUMBNAIL_DIR = _DATA_DIR / "emoji_thumbnails"
_LOG_DIR = _PROJECT_ROOT / "logs"
_DATABASE_FILE = _DATA_DIR / "MaiBot.db"
_DATABASE_AUXILIARY_SUFFIXES = ("-wal", "-shm")
_RESTART_EXIT_CODE = 42
_LOCAL_CACHE_STATS_CACHE_TTL_SECONDS = 120
_SQLITE_BUSY_TIMEOUT_SECONDS = 30
_CACHE_IMAGE_EXTENSIONS = {
    ".avif",
    ".bmp",
    ".gif",
    ".jpeg",
    ".jpg",
    ".png",
    ".webp",
}
_DATABASE_CLEANUP_TABLES: dict[str, dict[str, str]] = {
    "llm_usage": {
        "label": "LLM 调用记录",
        "category": "调用与统计",
        "description": "模型调用、Token、耗时和费用记录。",
        "date_column": "timestamp",
    },
    "tool_records": {
        "label": "工具调用记录",
        "category": "调用与统计",
        "description": "内置工具和插件工具的调用过程记录。",
        "date_column": "timestamp",
    },
    "mai_messages": {
        "label": "消息记录",
        "category": "聊天历史",
        "description": "收到的聊天消息与消息元数据。",
        "date_column": "timestamp",
    },
    "chat_history": {
        "label": "聊天摘要历史",
        "category": "聊天历史",
        "description": "聊天片段摘要、主题和关键词记录。",
        "date_column": "end_timestamp",
    },
    "online_time": {
        "label": "在线时长记录",
        "category": "运行统计",
        "description": "运行在线时长统计记录。",
        "date_column": "timestamp",
    },
    "statistics_message_hourly": {
        "label": "消息小时统计",
        "category": "统计缓存",
        "description": "按小时聚合的消息统计缓存。",
        "date_column": "bucket_time",
    },
    "statistics_tool_hourly": {
        "label": "工具小时统计",
        "category": "统计缓存",
        "description": "按小时聚合的工具调用统计缓存。",
        "date_column": "bucket_time",
    },
    "statistics_model_hourly": {
        "label": "模型小时统计",
        "category": "统计缓存",
        "description": "按小时聚合的模型调用统计缓存。",
        "date_column": "bucket_time",
    },
    "maisaka_monitor_events": {
        "label": "MaiSaka 监控事件",
        "category": "调用与统计",
        "description": "思考过程、消息发送与工具执行的监控事件记录。",
        "date_column": "created_at",
    },
    "statistics_usage_hourly": {
        "label": "用量小时统计",
        "category": "统计缓存",
        "description": "按小时全维度汇总的模型用量统计缓存。",
        "date_column": "bucket_time",
    },
    "model_task_usage": {
        "label": "模型任务分钟统计",
        "category": "统计缓存",
        "description": "模型任务的分钟级调用与失败尝试汇总。",
        "date_column": "bucket_time",
    },
}
_CLEANUP_CURSOR_SOURCES: dict[str, tuple[str, ...]] = {
    "mai_messages": ("messages",),
    "statistics_message_hourly": ("messages",),
    "tool_records": ("tool_records",),
    "statistics_tool_hourly": ("tool_records",),
    "llm_usage": ("model_usage", "usage_hourly_v1"),
    "statistics_model_hourly": ("model_usage",),
    "statistics_usage_hourly": ("usage_hourly_v1",),
}
_SOURCE_CLEANUP_CURSOR_TABLES = frozenset({"mai_messages", "tool_records", "llm_usage"})
_PROTECTED_DATA_PATHS = {
    _DATABASE_FILE.resolve(),
    *[Path(f"{_DATABASE_FILE}{suffix}").resolve() for suffix in _DATABASE_AUXILIARY_SUFFIXES],
}
_SPECIAL_CACHE_DIRS = (
    _IMAGE_DIR.resolve(),
    _EMOJI_DIR.resolve(),
    _EMOJI_THUMBNAIL_DIR.resolve(),
)
_restart_task: asyncio.Task[None] | None = None

CacheImageTarget = Literal["images", "emoji"]
DatabaseCleanupMode = Literal["all", "older_than_days"]
MonitorMediaKind = Literal["image", "emoji", "voice"]


class RestartResponse(BaseModel):
    """重启响应"""

    success: bool
    message: str


class StatusResponse(BaseModel):
    """状态响应"""

    running: bool
    uptime: float
    version: str
    start_time: str


class IncompatiblePluginNoticeResponse(BaseModel):
    """主程序更新导致的不兼容插件。"""

    plugin_id: str
    name: str
    installed_version: str
    host_min_version: str
    host_max_version: str
    update_status: Literal["checking", "available", "unavailable", "not_found", "check_failed"]
    update_version: str | None = None


class UpdateNoticeResponse(BaseModel):
    """更新公告响应。"""

    pending: bool
    current_version: str
    from_version: str | None = None
    versions: List[str] = Field(default_factory=list)
    content: str = ""
    incompatible_plugins: List[IncompatiblePluginNoticeResponse] = Field(default_factory=list)


class UpdateNoticeAckResponse(BaseModel):
    """更新公告确认响应。"""

    success: bool
    message: str
    version: str


class UpdateHistoryEntryResponse(BaseModel):
    """单个历史版本的更新记录。"""

    version: str
    title: str
    content: str


class UpdateHistoryResponse(BaseModel):
    """历史版本更新记录响应。"""

    entries: List[UpdateHistoryEntryResponse] = Field(default_factory=list)
    next_offset: int
    has_more: bool


class CacheDirectoryStats(BaseModel):
    """本地缓存目录统计。"""

    key: str
    label: str
    path: str
    exists: bool
    file_count: int
    total_size: int
    db_records: int = 0


class DatabaseFileStats(BaseModel):
    """数据库文件统计。"""

    path: str
    exists: bool
    size: int


class DatabaseTableStats(BaseModel):
    """数据库表统计。"""

    name: str
    rows: int
    size: int = 0
    size_source: Literal["dbstat", "estimated"] = "estimated"
    label: str = ""
    category: str = "其他"
    description: str = ""
    cleanup_supported: bool = False
    cleanup_date_column: str | None = None


class DatabaseStorageStats(BaseModel):
    """数据库存储统计。"""

    files: list[DatabaseFileStats]
    tables: list[DatabaseTableStats]
    total_size: int
    page_size: int = 0
    page_count: int = 0
    freelist_count: int = 0
    free_size: int = 0


class LocalCacheStatsResponse(BaseModel):
    """本地缓存统计响应。"""

    directories: list[CacheDirectoryStats]
    database: DatabaseStorageStats


_TStats = TypeVar("_TStats")
_stats_cache_lock = threading.Lock()
_stats_cache_generation = 0
_local_cache_stats_build_lock = threading.Lock()
_database_stats_build_lock = threading.Lock()
_local_cache_stats_cache: tuple[int, float, LocalCacheStatsResponse] | None = None
_database_stats_cache: tuple[int, float, DatabaseStorageStats] | None = None


class LocalCacheImageItem(BaseModel):
    """本地缓存图片文件条目。"""

    relative_path: str
    file_name: str
    full_path: str
    size: int
    modified_time: float
    format: str
    db_id: int | None = None
    image_hash: str | None = None
    description: str = ""
    is_registered: bool | None = None
    is_banned: bool | None = None
    no_file_flag: bool | None = None


class LocalCacheImageDateGroup(BaseModel):
    """本地缓存图片日期分组。"""

    date: str
    file_count: int
    total_size: int


class LocalCacheImageListResponse(BaseModel):
    """本地缓存图片列表响应。"""

    success: bool
    target: CacheImageTarget
    total: int
    page: int
    page_size: int
    total_size: int
    data: list[LocalCacheImageItem]
    date_groups: list[LocalCacheImageDateGroup] = Field(default_factory=list)


class LocalCacheLogDirectoryItem(BaseModel):
    """本地日志目录条目。"""

    relative_path: str
    name: str
    full_path: str
    depth: int
    file_count: int
    total_size: int
    modified_time: float
    root_files_only: bool = False


class LocalCacheLogDirectoryListResponse(BaseModel):
    """本地日志目录列表响应。"""

    success: bool
    total: int
    data: list[LocalCacheLogDirectoryItem]


class LocalCacheDataEntry(BaseModel):
    """data 目录中的文件或文件夹条目。"""

    relative_path: str
    name: str
    full_path: str
    kind: Literal["file", "directory"]
    file_count: int
    total_size: int
    modified_time: float
    protected: bool = False
    protection_reason: str | None = None


class LocalCacheDataEntriesResponse(BaseModel):
    """data 目录浏览响应。"""

    success: bool
    root_path: str
    relative_path: str
    current_path: str
    parent_path: str | None = None
    file_count: int
    total_size: int
    total: int
    data: list[LocalCacheDataEntry]


class LocalCacheCleanupRequest(BaseModel):
    """本地缓存清理请求。"""

    target: Literal["images", "emoji", "log_files", "database_logs"]
    tables: list[str] = Field(default_factory=list)
    database_mode: DatabaseCleanupMode = "all"
    older_than_days: int | None = Field(default=None, ge=1)
    vacuum_after_cleanup: bool = True


class DatabaseCleanupPreviewRequest(BaseModel):
    """数据库清理预览请求。"""

    tables: List[str]
    database_mode: DatabaseCleanupMode = "all"
    older_than_days: Optional[int] = Field(default=None, ge=1)


class DatabaseCleanupPreviewResponse(BaseModel):
    """数据库清理预览响应。"""

    total_records: int
    per_table: Dict[str, int]


class LocalCacheCleanupResponse(BaseModel):
    """本地缓存清理响应。"""

    success: bool
    message: str
    target: str
    removed_files: int = 0
    removed_bytes: int = 0
    removed_records: int = 0
    removed_by_table: Dict[str, int] = Field(default_factory=dict)
    vacuumed: bool = False
    database_size_before: int | None = None
    database_size_after: int | None = None
    reclaimed_bytes: int = 0


class LocalCacheDatabaseVacuumResponse(BaseModel):
    """数据库 VACUUM 维护响应。"""

    success: bool
    message: str
    database_size_before: int
    database_size_after: int
    reclaimed_bytes: int
    checkpoint_busy: int = 0
    checkpoint_log: int = 0
    checkpointed: int = 0


class LocalCacheImageDeleteRequest(BaseModel):
    """本地缓存单张图片删除请求。"""

    target: CacheImageTarget
    relative_path: str


class LocalCacheImageBulkDeleteRequest(BaseModel):
    """本地缓存图片批量删除请求。"""

    target: CacheImageTarget
    mode: Literal["date_range", "older_than_recent_days"]
    start_date: str | None = None
    end_date: str | None = None
    keep_recent_days: Literal[1, 7, 30] | None = None


class LocalCacheLogDirectoryDeleteRequest(BaseModel):
    """本地日志目录清理请求。"""

    relative_path: str


class LocalCacheDataEntryDeleteRequest(BaseModel):
    """data 目录条目删除请求。"""

    relative_path: str


def _get_path_summary(path: Path) -> tuple[int, int, float]:
    if not path.exists():
        return 0, 0, 0.0
    if path.is_file():
        try:
            file_stat = path.stat()
        except FileNotFoundError:
            return 0, 0, 0.0
        except OSError as exc:
            logger.warning(f"读取文件信息失败: {path}, error={exc}")
            return 0, 0, 0.0
        return 1, file_stat.st_size, file_stat.st_mtime

    file_count = 0
    total_size = 0
    modified_time = 0.0
    stack: list[Path] = [path]
    while stack:
        current_dir = stack.pop()
        try:
            with os.scandir(current_dir) as dir_entries:
                for entry in dir_entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        file_stat = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        # 目录扫描后文件可能被缓存清理任务删除，正常跳过。
                        continue
                    except OSError as exc:
                        logger.warning(f"读取目录文件信息失败: {entry.path}, error={exc}")
                        continue
                    file_count += 1
                    total_size += file_stat.st_size
                    modified_time = max(modified_time, file_stat.st_mtime)
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning(f"扫描目录失败: {current_dir}, error={exc}")
    return file_count, total_size, modified_time


def _is_cache_image_file(path: Path) -> bool:
    return path.suffix.lower() in _CACHE_IMAGE_EXTENSIONS


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def _resolve_data_path(relative_path: str = "") -> Path:
    root_path = _DATA_DIR.resolve()
    try:
        target_path = (root_path / relative_path).resolve()
        target_path.relative_to(root_path)
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="无效的 data 路径") from exc
    if not target_path.exists():
        raise HTTPException(status_code=404, detail="未找到指定 data 条目")
    return target_path


def _get_data_path_protection_reason(path: Path) -> str | None:
    resolved_path = path.resolve()
    if resolved_path == _DATA_DIR.resolve():
        return "data 根目录不能删除"
    if resolved_path in _PROTECTED_DATA_PATHS:
        return "当前正在使用的主数据库文件不能在这里删除"
    for cache_dir in _SPECIAL_CACHE_DIRS:
        if _is_relative_to(resolved_path, cache_dir):
            return "图片、表情和缩略图缓存请使用上方专用清理入口，以同步数据库记录"
    return None


def _build_data_entry(path: Path, root_path: Path) -> LocalCacheDataEntry:
    resolved_path = path.resolve()
    file_count, total_size, modified_time = _get_path_summary(path)
    protection_reason = _get_data_path_protection_reason(resolved_path)
    return LocalCacheDataEntry(
        relative_path=resolved_path.relative_to(root_path).as_posix(),
        name=path.name,
        full_path=str(resolved_path),
        kind="directory" if path.is_dir() else "file",
        file_count=file_count,
        total_size=total_size,
        modified_time=modified_time,
        protected=protection_reason is not None,
        protection_reason=protection_reason,
    )


def _build_data_entries_response(relative_path: str) -> LocalCacheDataEntriesResponse:
    root_path = _DATA_DIR.resolve()
    current_path = _resolve_data_path(relative_path)
    if not current_path.is_dir():
        raise HTTPException(status_code=400, detail="只能浏览 data 目录中的文件夹")

    entries: list[LocalCacheDataEntry] = []
    for child in current_path.iterdir():
        try:
            entries.append(_build_data_entry(child, root_path))
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning(f"读取 data 条目信息失败: {child}, error={exc}")

    file_count = sum(entry.file_count for entry in entries)
    total_size = sum(entry.total_size for entry in entries)
    current_relative_path = "" if current_path == root_path else current_path.relative_to(root_path).as_posix()
    parent_path = None
    if current_path != root_path:
        parent_path = "" if current_path.parent == root_path else current_path.parent.relative_to(root_path).as_posix()

    return LocalCacheDataEntriesResponse(
        success=True,
        root_path=str(root_path),
        relative_path=current_relative_path,
        current_path=str(current_path),
        parent_path=parent_path,
        file_count=file_count,
        total_size=total_size,
        total=len(entries),
        data=sorted(entries, key=lambda item: (item.kind != "directory", -item.total_size, item.name.lower())),
    )


def _get_cache_image_target(target: CacheImageTarget) -> tuple[Path, ImageType, str]:
    if target == "images":
        return _IMAGE_DIR, ImageType.IMAGE, "图片"
    return _EMOJI_DIR, ImageType.EMOJI, "表情包"


def _resolve_cache_image_file(target: CacheImageTarget, relative_path: str, *, must_exist: bool = True) -> Path:
    root_dir, _, label = _get_cache_image_target(target)
    root_path = root_dir.resolve()

    try:
        file_path = (root_path / relative_path).resolve()
        file_path.relative_to(root_path)
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"无效的{label}路径") from exc

    if must_exist and not file_path.is_file():
        raise HTTPException(status_code=404, detail=f"未找到指定{label}文件")
    if not _is_cache_image_file(file_path):
        raise HTTPException(status_code=400, detail="只能浏览图片缓存文件")
    return file_path


def _resolve_monitor_media_file(media_kind: MonitorMediaKind, media_hash: str) -> Path:
    """根据监控事件中的媒体 hash 解析当前实例的原件。"""

    normalized_hash = media_hash.strip()
    if not normalized_hash:
        raise HTTPException(status_code=400, detail="媒体 hash 不能为空")

    if media_kind == "voice":
        try:
            voice_path = FileUtils.get_file_path_by_hash(normalized_hash).resolve(strict=True)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="未找到语音原件") from exc
        if not voice_path.is_relative_to(_DATA_DIR / "voices") or not voice_path.is_file():
            raise HTTPException(status_code=404, detail="未找到语音原件")
        return voice_path

    image_type = ImageType.IMAGE if media_kind == "image" else ImageType.EMOJI
    label = "图片" if media_kind == "image" else "表情包"
    with get_db_session(auto_commit=False) as session:
        statement = select(Images).filter_by(image_hash=normalized_hash, image_type=image_type).limit(1)
        image_record = session.exec(statement).first()

    if image_record is None:
        raise HTTPException(status_code=404, detail=f"未找到指定{label}记录")

    try:
        file_path = resolve_stored_image_path(image_record.full_path)
    except (OSError, RuntimeError, StoredImagePathError) as exc:
        raise HTTPException(status_code=404, detail=f"无法解析指定{label}文件") from exc

    if not file_path.is_file():
        raise HTTPException(status_code=404, detail=f"未找到指定{label}文件")
    return file_path


@dataclass(frozen=True, slots=True)
class _ScannedImageEntry:
    relative_path: str
    file_name: str
    full_path: str
    size: int
    modified_time: float
    file_format: str


def _candidate_stored_image_paths(resolved_path: Path) -> set[str]:
    resolved = resolved_path.resolve()
    candidates = {str(resolved_path), resolved_path.as_posix(), str(resolved), resolved.as_posix()}
    for candidate_path in (resolved_path, resolved):
        try:
            stored = serialize_stored_image_path(candidate_path)
        except StoredImagePathError:
            continue
        candidates.add(stored)
        candidates.add(f"./{stored}")
        backslash = stored.replace("/", "\\")
        candidates.add(backslash)
        candidates.add(f".\\{backslash}")
    return candidates


def _scan_cache_image_entries(target: CacheImageTarget) -> list[_ScannedImageEntry]:
    root_dir, _, _ = _get_cache_image_target(target)
    if not root_dir.exists() or not root_dir.is_dir():
        return []

    root_path = root_dir.resolve()
    entries: list[_ScannedImageEntry] = []
    stack: list[tuple[str, str]] = [(str(root_path), "")]

    while stack:
        current_dir, rel_prefix = stack.pop()
        try:
            with os.scandir(current_dir) as dir_entries:
                for entry in dir_entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append((entry.path, f"{rel_prefix}{entry.name}/"))
                            continue
                        name = entry.name
                        dot_index = name.rfind(".")
                        suffix = name[dot_index:].lower() if dot_index != -1 else ""
                        if suffix not in _CACHE_IMAGE_EXTENSIONS:
                            continue

                        if entry.is_symlink():
                            resolved = Path(entry.path).resolve()
                            if not resolved.is_file():
                                continue
                            rel_path = resolved.relative_to(root_path).as_posix()
                            full_path_str = str(resolved)
                            file_stat = resolved.stat()
                        else:
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            rel_path = f"{rel_prefix}{name}"
                            full_path_str = entry.path
                            file_stat = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    except (OSError, RuntimeError, ValueError) as exc:
                        logger.warning(f"读取缓存图片信息失败: {entry.path}, error={exc}")
                        continue

                    entries.append(
                        _ScannedImageEntry(
                            relative_path=rel_path,
                            file_name=name,
                            full_path=full_path_str,
                            size=file_stat.st_size,
                            modified_time=file_stat.st_mtime,
                            file_format=suffix.lstrip(".") or "unknown",
                        )
                    )
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning(f"扫描缓存图片目录失败: {current_dir}, error={exc}")

    entries.sort(key=lambda item: item.modified_time, reverse=True)
    return entries


def _load_page_image_records(
    image_type: ImageType,
    page_paths: Sequence[Path],
) -> dict[Path, tuple[Optional[int], str, str, bool, bool, bool]]:
    """仅查询当前分页文件关联的数据库记录元数据，避免全库 ORM 加载。"""
    if not page_paths:
        return {}

    normalized_page_paths = {path.resolve() for path in page_paths}
    candidate_paths: set[str] = set()
    for path in normalized_page_paths:
        candidate_paths.update(_candidate_stored_image_paths(path))

    records_by_path: dict[Path, tuple[Optional[int], str, str, bool, bool, bool]] = {}

    def collect_rows(rows: Sequence[Any], target_paths: Optional[set[Path]] = None) -> None:
        for row_id, image_hash, description, is_registered, is_banned, no_file_flag, full_path in rows:
            try:
                record_path = resolve_stored_image_path(full_path)
            except (OSError, RuntimeError, StoredImagePathError):
                continue
            if target_paths is not None and record_path not in target_paths:
                continue
            records_by_path.setdefault(
                record_path,
                (row_id, image_hash, description, is_registered, is_banned, no_file_flag),
            )

    base_stmt = cast(Any, select)(
        col(Images.id),
        col(Images.image_hash),
        col(Images.description),
        col(Images.is_registered),
        col(Images.is_banned),
        col(Images.no_file_flag),
        col(Images.full_path),
    ).where(col(Images.image_type) == image_type)
    with get_db_session(auto_commit=False) as session:
        if candidate_paths and len(candidate_paths) <= 800:
            rows = session.exec(
                base_stmt.where(col(Images.full_path).in_(candidate_paths))
            ).all()
            collect_rows(rows)
            missing_paths = normalized_page_paths - set(records_by_path)
            if missing_paths:
                fallback_rows = session.exec(base_stmt).all()
                collect_rows(fallback_rows, target_paths=missing_paths)
        else:
            fallback_rows = session.exec(base_stmt).all()
            collect_rows(fallback_rows, target_paths=normalized_page_paths)

    return records_by_path


def _parse_date_filter(value: str | None, field_name: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"{field_name} 必须是 YYYY-MM-DD 格式") from exc


def _parse_date_range(start_date: str | None, end_date: str | None) -> tuple[datetime | None, datetime | None]:
    start = _parse_date_filter(start_date, "start_date")
    end = _parse_date_filter(end_date, "end_date")
    if start is not None and end is not None and start > end:
        raise HTTPException(status_code=400, detail="开始日期不能晚于结束日期")
    return start, end


def _filter_scanned_entries_by_date(
    entries: Sequence[_ScannedImageEntry],
    start: datetime | None,
    end: datetime | None,
) -> list[_ScannedImageEntry]:
    if start is None and end is None:
        return list(entries)
    start_date_val = start.date() if start is not None else None
    end_date_val = end.date() if end is not None else None
    filtered: list[_ScannedImageEntry] = []
    for entry in entries:
        entry_date = datetime.fromtimestamp(entry.modified_time).date()
        if start_date_val is not None and entry_date < start_date_val:
            continue
        if end_date_val is not None and entry_date > end_date_val:
            continue
        filtered.append(entry)
    return filtered


def _build_cache_image_date_groups_from_entries(entries: Sequence[_ScannedImageEntry]) -> list[LocalCacheImageDateGroup]:
    groups: dict[str, LocalCacheImageDateGroup] = {}
    for entry in entries:
        date_key = datetime.fromtimestamp(entry.modified_time).date().isoformat()
        group = groups.get(date_key)
        if group is None:
            groups[date_key] = LocalCacheImageDateGroup(date=date_key, file_count=1, total_size=entry.size)
        else:
            group.file_count += 1
            group.total_size += entry.size
    return sorted(groups.values(), key=lambda group: group.date, reverse=True)


def _accumulate_walk_file(file_path: Path) -> tuple[int, int, float]:
    try:
        file_stat = file_path.stat()
    except FileNotFoundError:
        return 0, 0, 0.0
    except OSError as exc:
        logger.warning(f"读取缓存文件信息失败: {file_path}, error={exc}")
        return 0, 0, 0.0
    return 1, file_stat.st_size, file_stat.st_mtime


def _build_log_directory_items() -> list[LocalCacheLogDirectoryItem]:
    if not _LOG_DIR.exists() or not _LOG_DIR.is_dir():
        return []

    root_path = _LOG_DIR.resolve()
    directory_stats: dict[Path, tuple[int, int, float]] = {}
    root_direct = (0, 0, 0.0)
    try:
        walker = os.walk(root_path, topdown=False, followlinks=False)
    except (OSError, RuntimeError) as exc:
        logger.warning(f"遍历日志目录失败: {root_path}, error={exc}")
        return []

    for dirpath, dirnames, filenames in walker:
        directory = Path(dirpath)
        file_count = 0
        total_size = 0
        modified_time = 0.0
        for filename in filenames:
            count, size, modified = _accumulate_walk_file(directory / filename)
            file_count += count
            total_size += size
            modified_time = max(modified_time, modified)
        direct_count, direct_size, direct_modified = file_count, total_size, modified_time
        for dirname in dirnames:
            child_count, child_size, child_modified = directory_stats.get(directory / dirname, (0, 0, 0.0))
            file_count += child_count
            total_size += child_size
            modified_time = max(modified_time, child_modified)
        directory_stats[directory] = (file_count, total_size, modified_time)
        if directory == root_path:
            root_direct = (direct_count, direct_size, direct_modified)

    items: list[LocalCacheLogDirectoryItem] = []
    root_file_count, root_total_size, root_modified_time = root_direct
    if root_file_count > 0:
        items.append(
            LocalCacheLogDirectoryItem(
                relative_path="",
                name="根目录文件",
                full_path=str(root_path),
                depth=0,
                file_count=root_file_count,
                total_size=root_total_size,
                modified_time=root_modified_time,
                root_files_only=True,
            )
        )

    for directory, (file_count, total_size, modified_time) in directory_stats.items():
        if directory == root_path:
            continue
        try:
            resolved_path = directory.resolve()
            relative_path = resolved_path.relative_to(root_path).as_posix()
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning(f"读取日志目录信息失败: {directory}, error={exc}")
            continue
        items.append(
            LocalCacheLogDirectoryItem(
                relative_path=relative_path,
                name=directory.name,
                full_path=str(resolved_path),
                depth=len(Path(relative_path).parts),
                file_count=file_count,
                total_size=total_size,
                modified_time=modified_time,
            )
        )

    return sorted(items, key=lambda item: (not item.root_files_only, item.relative_path))


def _resolve_log_directory(relative_path: str) -> Path:
    root_path = _LOG_DIR.resolve()
    try:
        target_path = (root_path / relative_path).resolve()
        target_path.relative_to(root_path)
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="无效的日志目录路径") from exc

    if target_path == root_path:
        return target_path
    if not target_path.is_dir():
        raise HTTPException(status_code=404, detail="未找到指定日志目录")
    return target_path


def _get_image_record_count(image_type: ImageType) -> int:
    with get_db_session(auto_commit=False) as session:
        statement = select(func.count()).select_from(Images).where(col(Images.image_type) == image_type)
        return int(session.exec(statement).one())


def _build_directory_stats(
    key: str,
    label: str,
    path: Path,
    image_type: ImageType | None = None,
    extra_paths: tuple[Path, ...] = (),
) -> CacheDirectoryStats:
    file_count, total_size, _ = _get_path_summary(path)
    exists = path.exists()
    for extra_path in extra_paths:
        extra_file_count, extra_total_size, _ = _get_path_summary(extra_path)
        file_count += extra_file_count
        total_size += extra_total_size
        exists = exists or extra_path.exists()

    return CacheDirectoryStats(
        key=key,
        label=label,
        path=str(path),
        exists=exists,
        file_count=file_count,
        total_size=total_size,
        db_records=_get_image_record_count(image_type) if image_type is not None else 0,
    )


def _get_database_files() -> list[DatabaseFileStats]:
    db_paths = [_DATABASE_FILE, *[Path(f"{_DATABASE_FILE}{suffix}") for suffix in _DATABASE_AUXILIARY_SUFFIXES]]
    result: list[DatabaseFileStats] = []
    for db_path in db_paths:
        exists = db_path.exists()
        size = 0
        if exists:
            try:
                size = db_path.stat().st_size
            except FileNotFoundError:
                exists = False
            except OSError as exc:
                logger.warning(f"读取数据库文件大小失败: {db_path}, error={exc}")
        result.append(DatabaseFileStats(path=str(db_path), exists=exists, size=size))
    return result


def _get_database_total_size() -> int:
    return sum(file.size for file in _get_database_files())


def _get_database_page_stats() -> tuple[int, int, int]:
    if not _DATABASE_FILE.exists():
        return 0, 0, 0

    try:
        with closing(sqlite3.connect(_DATABASE_FILE, timeout=_SQLITE_BUSY_TIMEOUT_SECONDS)) as connection:
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_SECONDS * 1000}")
            page_size = int(connection.execute("PRAGMA page_size").fetchone()[0] or 0)
            page_count = int(connection.execute("PRAGMA page_count").fetchone()[0] or 0)
            freelist_count = int(connection.execute("PRAGMA freelist_count").fetchone()[0] or 0)
    except sqlite3.Error as exc:
        logger.warning(f"读取数据库分页统计失败: {exc}")
        return 0, 0, 0
    return page_size, page_count, freelist_count


def _quote_sqlite_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _get_table_indexes(connection, table_name: str) -> list[str]:
    quoted_table_name = _quote_sqlite_identifier(table_name)
    indexes = []
    for row in connection.execute(text(f"PRAGMA index_list({quoted_table_name})")).fetchall():
        if len(row) > 1 and row[1]:
            indexes.append(str(row[1]))
    return indexes


def _get_dbstat_table_sizes(connection, table_names: list[str]) -> dict[str, int] | None:
    try:
        connection.execute(text("CREATE VIRTUAL TABLE IF NOT EXISTS temp.local_cache_dbstat USING dbstat(main)"))
        rows = connection.execute(
            text("SELECT name, SUM(pgsize) AS size FROM temp.local_cache_dbstat GROUP BY name")
        ).fetchall()
    except Exception as exc:
        logger.debug(f"当前 SQLite 环境不支持 dbstat，数据库表大小将使用估算值: {exc}")
        return None

    object_sizes = {str(row[0]): int(row[1] or 0) for row in rows}
    table_sizes: dict[str, int] = {}
    for table_name in table_names:
        table_size = object_sizes.get(table_name, 0)
        for index_name in _get_table_indexes(connection, table_name):
            table_size += object_sizes.get(index_name, 0)
        table_sizes[table_name] = table_size
    return table_sizes


def _estimate_table_data_size(connection, inspector, table_name: str, rows: int) -> int:
    if rows <= 0:
        return 0

    columns = inspector.get_columns(table_name)
    if not columns:
        return 0

    quoted_table_name = _quote_sqlite_identifier(table_name)
    sample_limit = min(rows, 200)
    column_expressions = [
        f"COALESCE(LENGTH(CAST({_quote_sqlite_identifier(column['name'])} AS BLOB)), 0)" for column in columns
    ]
    expression = " + ".join(column_expressions)
    sample_size, sample_rows = connection.execute(
        text(
            f"SELECT COALESCE(SUM({expression}), 0), COUNT(*) "
            f"FROM (SELECT * FROM {quoted_table_name} LIMIT {sample_limit})"
        )
    ).one()
    if int(sample_rows or 0) == 0:
        return 0
    return int(int(sample_size or 0) * rows / int(sample_rows))


def _get_database_table_stats() -> list[DatabaseTableStats]:
    inspector = inspect(engine)
    table_names = inspector.get_table_names()
    table_stats: list[DatabaseTableStats] = []
    with engine.connect() as connection:
        dbstat_sizes = _get_dbstat_table_sizes(connection, table_names)
        for table_name in table_names:
            quoted_table_name = _quote_sqlite_identifier(table_name)
            rows = connection.execute(text(f"SELECT COUNT(*) FROM {quoted_table_name}")).scalar_one()
            row_count = int(rows)
            if dbstat_sizes is None:
                size = _estimate_table_data_size(connection, inspector, table_name, row_count)
                size_source: Literal["dbstat", "estimated"] = "estimated"
            else:
                size = dbstat_sizes.get(table_name, 0)
                size_source = "dbstat"
            cleanup_config = _DATABASE_CLEANUP_TABLES.get(table_name)
            table_stats.append(
                DatabaseTableStats(
                    name=table_name,
                    rows=row_count,
                    size=size,
                    size_source=size_source,
                    label=cleanup_config["label"] if cleanup_config is not None else table_name,
                    category=cleanup_config["category"] if cleanup_config is not None else "其他",
                    description=cleanup_config["description"] if cleanup_config is not None else "",
                    cleanup_supported=cleanup_config is not None,
                    cleanup_date_column=cleanup_config["date_column"] if cleanup_config is not None else None,
                )
            )
    return sorted(table_stats, key=lambda item: item.name)


def _build_database_stats(include_tables: bool = True) -> DatabaseStorageStats:
    files = _get_database_files()
    page_size, page_count, freelist_count = _get_database_page_stats()
    return DatabaseStorageStats(
        files=files,
        tables=_get_database_table_stats() if include_tables else [],
        total_size=sum(file.size for file in files),
        page_size=page_size,
        page_count=page_count,
        freelist_count=freelist_count,
        free_size=page_size * freelist_count,
    )


def _build_local_cache_stats_response() -> LocalCacheStatsResponse:
    return LocalCacheStatsResponse(
        directories=[
            _build_directory_stats("images", "图片缓存", _IMAGE_DIR, ImageType.IMAGE),
            _build_directory_stats(
                "emoji",
                "表情包缓存",
                _EMOJI_DIR,
                ImageType.EMOJI,
                extra_paths=(_EMOJI_THUMBNAIL_DIR,),
            ),
            _build_directory_stats("logs", "日志文件", _LOG_DIR),
        ],
        database=_build_database_stats(include_tables=False),
    )


def _read_cached_stats(entry: tuple[int, float, _TStats] | None) -> _TStats | None:
    if entry is None:
        return None
    cached_generation, expires_at, response = entry
    if cached_generation != _stats_cache_generation or time.monotonic() >= expires_at:
        return None
    return response


def _get_or_build_local_cache_stats() -> LocalCacheStatsResponse:
    global _local_cache_stats_cache

    with _stats_cache_lock:
        cached = _read_cached_stats(_local_cache_stats_cache)
        if cached is not None:
            return cached

    with _local_cache_stats_build_lock:
        with _stats_cache_lock:
            cached = _read_cached_stats(_local_cache_stats_cache)
            if cached is not None:
                return cached
            build_generation = _stats_cache_generation

        response = _build_local_cache_stats_response()
        with _stats_cache_lock:
            if build_generation == _stats_cache_generation:
                _local_cache_stats_cache = (
                    build_generation,
                    time.monotonic() + _LOCAL_CACHE_STATS_CACHE_TTL_SECONDS,
                    response,
                )
        return response


def _get_or_build_database_stats() -> DatabaseStorageStats:
    global _database_stats_cache

    with _stats_cache_lock:
        cached = _read_cached_stats(_database_stats_cache)
        if cached is not None:
            return cached

    with _database_stats_build_lock:
        with _stats_cache_lock:
            cached = _read_cached_stats(_database_stats_cache)
            if cached is not None:
                return cached
            build_generation = _stats_cache_generation

        response = _build_database_stats(True)
        with _stats_cache_lock:
            if build_generation == _stats_cache_generation:
                _database_stats_cache = (
                    build_generation,
                    time.monotonic() + _LOCAL_CACHE_STATS_CACHE_TTL_SECONDS,
                    response,
                )
        return response


def _invalidate_local_cache_stats_cache() -> None:
    global _database_stats_cache, _local_cache_stats_cache, _stats_cache_generation

    with _stats_cache_lock:
        _stats_cache_generation += 1
        _local_cache_stats_cache = None
        _database_stats_cache = None


def _build_local_cache_image_list_response(
    target: CacheImageTarget,
    page: int,
    page_size: int,
    start_date: str | None,
    end_date: str | None,
) -> LocalCacheImageListResponse:
    start_dt, end_dt = _parse_date_range(start_date, end_date)
    all_entries = _scan_cache_image_entries(target)
    date_groups = _build_cache_image_date_groups_from_entries(all_entries)
    filtered_entries = _filter_scanned_entries_by_date(all_entries, start_dt, end_dt)
    start_idx = (page - 1) * page_size
    end_idx = start_idx + page_size
    page_entries = filtered_entries[start_idx:end_idx]

    _, image_type, _ = _get_cache_image_target(target)
    page_resolved_paths = [Path(entry.full_path).resolve() for entry in page_entries]
    records_by_path = _load_page_image_records(image_type, page_resolved_paths)
    page_items: list[LocalCacheImageItem] = []
    for entry, resolved_path in zip(page_entries, page_resolved_paths, strict=True):
        record = records_by_path.get(resolved_path)
        page_items.append(
            LocalCacheImageItem(
                relative_path=entry.relative_path,
                file_name=entry.file_name,
                full_path=str(resolved_path),
                size=entry.size,
                modified_time=entry.modified_time,
                format=entry.file_format,
                db_id=record[0] if record is not None else None,
                image_hash=record[1] if record is not None else None,
                description=record[2] if record is not None else "",
                is_registered=record[3] if record is not None else None,
                is_banned=record[4] if record is not None else None,
                no_file_flag=record[5] if record is not None else None,
            )
        )

    return LocalCacheImageListResponse(
        success=True,
        target=target,
        total=len(filtered_entries),
        page=page,
        page_size=page_size,
        total_size=sum(entry.size for entry in filtered_entries),
        data=page_items,
        date_groups=date_groups,
    )


def _delete_local_cache_image_response(request: LocalCacheImageDeleteRequest) -> LocalCacheCleanupResponse:
    file_path = _resolve_cache_image_file(request.target, request.relative_path)
    removed_files, removed_bytes, removed_records = _delete_cache_images(request.target, {file_path})
    _, _, label = _get_cache_image_target(request.target)
    return LocalCacheCleanupResponse(
        success=True,
        message=f"{label}缓存文件已删除",
        target=request.target,
        removed_files=removed_files,
        removed_bytes=removed_bytes,
        removed_records=removed_records,
    )


def _delete_local_cache_images_bulk_response(request: LocalCacheImageBulkDeleteRequest) -> LocalCacheCleanupResponse:
    if request.mode == "date_range":
        if not request.start_date and not request.end_date:
            raise HTTPException(status_code=400, detail="请至少选择开始日期或结束日期")
        start_dt, end_dt = _parse_date_range(request.start_date, request.end_date)
        entries = _filter_scanned_entries_by_date(_scan_cache_image_entries(request.target), start_dt, end_dt)
        message = "指定日期区间缓存已删除"
    else:
        if request.keep_recent_days is None:
            raise HTTPException(status_code=400, detail="请选择要保留的最近天数")
        cutoff_time = time.time() - request.keep_recent_days * 24 * 60 * 60
        entries = [entry for entry in _scan_cache_image_entries(request.target) if entry.modified_time < cutoff_time]
        message = f"最近 {request.keep_recent_days} 天以外的缓存已删除"

    selected_paths = {Path(entry.full_path).resolve() for entry in entries}
    removed_files, removed_bytes, removed_records = _delete_cache_images(request.target, selected_paths)
    return LocalCacheCleanupResponse(
        success=True,
        message=message,
        target=request.target,
        removed_files=removed_files,
        removed_bytes=removed_bytes,
        removed_records=removed_records,
    )


def _build_local_cache_log_directory_list_response() -> LocalCacheLogDirectoryListResponse:
    items = _build_log_directory_items()
    return LocalCacheLogDirectoryListResponse(success=True, total=len(items), data=items)


def _delete_local_cache_log_directory_response(
    request: LocalCacheLogDirectoryDeleteRequest,
) -> LocalCacheCleanupResponse:
    log_path = _resolve_log_directory(request.relative_path)
    failures: List[str] = []
    if log_path == _LOG_DIR.resolve():
        files = (path for path in log_path.iterdir() if path.is_file()) if log_path.is_dir() else ()
        removed_files, removed_bytes = _remove_files(files, failures)
        message = "日志根目录文件已清理"
    else:
        removed_files, removed_bytes = _remove_directory_contents(log_path, failures)
        message = f"日志目录 {request.relative_path} 已清理"
    _report_cleanup_failures(failures, removed_files)

    return LocalCacheCleanupResponse(
        success=True,
        message=message,
        target="log_files",
        removed_files=removed_files,
        removed_bytes=removed_bytes,
    )


def _delete_data_entry_response(request: LocalCacheDataEntryDeleteRequest) -> LocalCacheCleanupResponse:
    target_path = _resolve_data_path(request.relative_path)
    protection_reason = _get_data_path_protection_reason(target_path)
    if protection_reason is not None:
        raise HTTPException(status_code=400, detail=protection_reason)

    if target_path.is_file():
        try:
            file_size = target_path.stat().st_size
            target_path.unlink()
        except OSError as exc:
            logger.warning(f"删除 data 文件失败: {target_path}, error={exc}")
            raise HTTPException(status_code=500, detail="删除 data 文件失败") from exc
        return LocalCacheCleanupResponse(
            success=True,
            message="data 文件已删除",
            target="data",
            removed_files=1,
            removed_bytes=file_size,
        )

    if not target_path.is_dir():
        raise HTTPException(status_code=400, detail="只能删除 data 目录中的文件或文件夹")

    failures: List[str] = []
    removed_files, removed_bytes = _remove_directory_contents(target_path, failures)
    _report_cleanup_failures(failures, removed_files)
    try:
        target_path.rmdir()
    except OSError as exc:
        logger.warning(f"删除 data 文件夹失败: {target_path}, error={exc}")
        raise HTTPException(status_code=500, detail="删除 data 文件夹失败，可能仍有文件被占用") from exc

    return LocalCacheCleanupResponse(
        success=True,
        message="data 文件夹已删除",
        target="data",
        removed_files=removed_files,
        removed_bytes=removed_bytes,
    )


def _checkpoint_database() -> tuple[int, int, int]:
    if not _DATABASE_FILE.exists():
        return 0, 0, 0

    try:
        with closing(sqlite3.connect(_DATABASE_FILE, timeout=_SQLITE_BUSY_TIMEOUT_SECONDS)) as connection:
            connection.isolation_level = None
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_SECONDS * 1000}")
            row = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.Error as exc:
        logger.warning(f"数据库 WAL checkpoint 失败: {exc}")
        return 0, 0, 0

    if row is None:
        return 0, 0, 0
    return int(row[0] or 0), int(row[1] or 0), int(row[2] or 0)


def _vacuum_database_response() -> LocalCacheDatabaseVacuumResponse:
    if not _DATABASE_FILE.exists():
        raise HTTPException(status_code=404, detail="数据库文件不存在")

    before_size = _get_database_total_size()
    _checkpoint_database()

    try:
        with closing(sqlite3.connect(_DATABASE_FILE, timeout=_SQLITE_BUSY_TIMEOUT_SECONDS)) as connection:
            connection.isolation_level = None
            connection.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_SECONDS * 1000}")
            connection.execute("VACUUM")
    except sqlite3.Error as exc:
        logger.warning(f"数据库 VACUUM 失败: {exc}")
        raise HTTPException(status_code=500, detail=f"数据库 VACUUM 失败: {exc}") from exc

    checkpoint_busy, checkpoint_log, checkpointed = _checkpoint_database()
    after_size = _get_database_total_size()
    return LocalCacheDatabaseVacuumResponse(
        success=True,
        message="数据库 VACUUM 已完成",
        database_size_before=before_size,
        database_size_after=after_size,
        reclaimed_bytes=max(0, before_size - after_size),
        checkpoint_busy=checkpoint_busy,
        checkpoint_log=checkpoint_log,
        checkpointed=checkpointed,
    )


def _cleanup_local_cache_response(request: LocalCacheCleanupRequest) -> LocalCacheCleanupResponse:
    if request.target in ("images", "emoji"):
        _, _, label = _get_cache_image_target(request.target)
        removed_files, removed_bytes, removed_records = _delete_cache_images(request.target)
        return LocalCacheCleanupResponse(
            success=True,
            message=f"{label}缓存已清理",
            target=request.target,
            removed_files=removed_files,
            removed_bytes=removed_bytes,
            removed_records=removed_records,
        )

    if request.target == "log_files":
        failures: List[str] = []
        removed_files, removed_bytes = _remove_directory_contents(_LOG_DIR, failures)
        _report_cleanup_failures(failures, removed_files)
        return LocalCacheCleanupResponse(
            success=True,
            message="日志文件已清理",
            target=request.target,
            removed_files=removed_files,
            removed_bytes=removed_bytes,
        )

    if not request.tables:
        raise HTTPException(status_code=400, detail="请至少选择一个要清理的数据库表")

    removed_records, removed_by_table = _delete_database_records(
        list(request.tables), request.database_mode, request.older_than_days
    )
    maintenance_result = None
    if request.vacuum_after_cleanup and removed_records > 0:
        maintenance_result = _vacuum_database_response()

    return LocalCacheCleanupResponse(
        success=True,
        message="数据库记录已清理",
        target=request.target,
        removed_records=removed_records,
        removed_by_table=removed_by_table,
        vacuumed=maintenance_result is not None,
        database_size_before=maintenance_result.database_size_before if maintenance_result is not None else None,
        database_size_after=maintenance_result.database_size_after if maintenance_result is not None else None,
        reclaimed_bytes=maintenance_result.reclaimed_bytes if maintenance_result is not None else 0,
    )


def _remove_files(paths: Iterable[Path], failures: List[str]) -> Tuple[int, int]:
    removed_files = 0
    removed_bytes = 0
    for file_path in paths:
        try:
            file_size = file_path.lstat().st_size
            file_path.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning(f"删除缓存文件失败: {file_path}, error={exc}")
            failures.append(f"{file_path.name} 删除失败，{exc}")
            continue
        removed_files += 1
        removed_bytes += file_size
    return removed_files, removed_bytes


def _remove_directory_contents(directory: Path, failures: List[str]) -> Tuple[int, int]:
    def report_error(exc: OSError) -> None:
        if isinstance(exc, FileNotFoundError):
            return
        logger.warning(f"清理缓存目录失败: {exc}")
        failures.append(f"清理目录失败，{exc}")

    removed_files = removed_bytes = 0
    for root, _, names in os.walk(directory, topdown=False, onerror=report_error):
        folder = Path(root)
        count, size = _remove_files((folder / name for name in names), failures)
        removed_files += count
        removed_bytes += size
        if folder != directory:
            try:
                folder.rmdir()
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY or not failures:
                    report_error(exc)
    return removed_files, removed_bytes


def _report_cleanup_failures(failures: List[str], removed_files: int, removed_records: int = 0) -> None:
    if failures:
        raise HTTPException(
            status_code=500,
            detail=f"已删除 {removed_files} 个文件、{removed_records} 条记录，{len(failures)} 项失败。{failures[0]}",
        )


def _remove_empty_parent_dirs(start_dir: Path, stop_dir: Path) -> None:
    stop_path = stop_dir.resolve()
    current_dir = start_dir.resolve()

    while current_dir != stop_path:
        try:
            current_dir.relative_to(stop_path)
            current_dir.rmdir()
        except OSError:
            break
        except ValueError:
            break
        current_dir = current_dir.parent


def _delete_image_records(
    target: CacheImageTarget, selected: Optional[Set[Path]], failures: List[str]
) -> Tuple[int, Set[str]]:
    """一次查询、一次事务清理已无原件的记录，提交后同步主循环中的表情目录。"""
    root_dir, image_type, _ = _get_cache_image_target(target)
    root = root_dir.resolve()
    selected_resolved = {selected_path.resolve() for selected_path in selected} if selected is not None else None
    removed_records = 0
    removed_hashes: Set[str] = set()
    with get_db_session() as session:
        statement = select(Images).where(col(Images.image_type) == image_type)
        if selected_resolved is not None and len(selected_resolved) <= 200:
            if not selected_resolved:
                return 0, set()
            candidate_paths: set[str] = set()
            lower_candidates: set[str] = set()
            name_filters: list[Any] = []
            seen_names: set[str] = set()
            for selected_path in selected_resolved:
                variants = _candidate_stored_image_paths(selected_path)
                candidate_paths.update(variants)
                lower_candidates.update(variant.lower() for variant in variants)
                lower_name = selected_path.name.lower()
                if lower_name and lower_name not in seen_names:
                    seen_names.add(lower_name)
                    name_filters.extend(
                        [
                            func.lower(col(Images.full_path)) == lower_name,
                            func.lower(col(Images.full_path)).endswith(f"/{lower_name}", autoescape=True, escape="!"),
                            func.lower(col(Images.full_path)).endswith(f"\\{lower_name}", autoescape=True, escape="!"),
                        ]
                    )
            total_params = len(candidate_paths) + len(lower_candidates) + len(name_filters)
            if candidate_paths and total_params <= 800:
                statement = statement.where(
                    or_(
                        col(Images.full_path).in_(candidate_paths),
                        func.lower(col(Images.full_path)).in_(lower_candidates),
                        *name_filters,
                    )
                )
        for record in session.exec(statement).all():
            try:
                path = resolve_stored_image_path(record.full_path)
                if not path.is_relative_to(root) or (selected_resolved is not None and path not in selected_resolved):
                    continue
                try:
                    path.stat()
                except FileNotFoundError:
                    session.delete(record)
                    removed_records += 1
                    if record.image_hash:
                        removed_hashes.add(record.image_hash)
            except (OSError, RuntimeError, StoredImagePathError) as exc:
                logger.warning(f"检查缓存原件失败: {record.full_path}, error={exc}")
                failures.append(f"记录 {record.id} 的原件检查失败，{exc}")

    if image_type == ImageType.EMOJI and removed_hashes:
        from src.webui.routers.emoji.routes import _remove_emojis_from_memory

        _remove_emojis_from_memory(removed_hashes)
    return removed_records, removed_hashes


def _delete_cache_images(
    target: CacheImageTarget, selected: Optional[Set[Path]] = None
) -> Tuple[int, int, int]:
    """单张和批量删除只处理所选路径，清空目录时一并清理已缺失的原件记录。"""
    root_dir, image_type, _ = _get_cache_image_target(target)
    failures: List[str] = []
    if selected is None:
        removed_files, removed_bytes = _remove_directory_contents(root_dir, failures)
    else:
        if not selected:
            return 0, 0, 0
        removed_files, removed_bytes = _remove_files(selected, failures)
        for directory in {path.parent for path in selected}:
            _remove_empty_parent_dirs(directory, root_dir)

    removed_records, removed_hashes = _delete_image_records(target, selected, failures)
    if image_type == ImageType.EMOJI:
        if selected is None and not failures:
            thumbnail_files, thumbnail_bytes = _remove_directory_contents(_EMOJI_THUMBNAIL_DIR, failures)
        else:
            thumbnails = (_EMOJI_THUMBNAIL_DIR / f"{image_hash}.webp" for image_hash in removed_hashes)
            thumbnail_files, thumbnail_bytes = _remove_files(thumbnails, failures)
        removed_files += thumbnail_files
        removed_bytes += thumbnail_bytes
    _report_cleanup_failures(failures, removed_files, removed_records)
    return removed_files, removed_bytes, removed_records


def _delete_cache_image_items(
    target: CacheImageTarget, items: List[LocalCacheImageItem]
) -> Tuple[int, int, int]:
    paths = {_resolve_cache_image_file(target, item.relative_path, must_exist=False) for item in items}
    return _delete_cache_images(target, paths)


def _reject_invalid_cleanup_tables(table_names: list[str]) -> None:
    invalid_tables = set(table_names) - set(_DATABASE_CLEANUP_TABLES)
    if invalid_tables:
        raise HTTPException(status_code=400, detail=f"不支持清理这些表: {', '.join(sorted(invalid_tables))}")


def _database_cleanup_cutoff(
    table_names: list[str],
    mode: DatabaseCleanupMode,
    older_than_days: int | None,
) -> datetime | None:
    _reject_invalid_cleanup_tables(table_names)
    if mode != "older_than_days":
        return None
    if older_than_days is None:
        raise HTTPException(status_code=400, detail="按时间清理时必须设置保留天数")
    return datetime.now() - timedelta(days=older_than_days)


def _count_database_cleanup_records(
    table_names: list[str],
    mode: DatabaseCleanupMode,
    older_than_days: int | None,
) -> tuple[int, dict[str, int]]:
    cutoff_time = _database_cleanup_cutoff(table_names, mode, older_than_days)
    per_table: dict[str, int] = {}
    existing_tables = set(inspect(engine).get_table_names())
    with engine.connect() as connection:
        for table_name in table_names:
            if table_name not in existing_tables:
                continue
            quoted_table_name = _quote_sqlite_identifier(table_name)
            if cutoff_time is None:
                count = connection.execute(text(f"SELECT COUNT(*) FROM {quoted_table_name}")).scalar_one()
            else:
                date_column = _DATABASE_CLEANUP_TABLES[table_name]["date_column"]
                quoted_date_column = _quote_sqlite_identifier(date_column)
                count = connection.execute(
                    text(f"SELECT COUNT(*) FROM {quoted_table_name} WHERE {quoted_date_column} < :cutoff_time"),
                    {"cutoff_time": cutoff_time},
                ).scalar_one()
            per_table[table_name] = int(count)
    return sum(per_table.values()), per_table


def _sync_cleanup_aggregation_cursors(
    connection: Any,
    *,
    table_name: str,
    quoted_table_name: str,
    cutoff_time: datetime | None,
) -> None:
    cursor_sources = _CLEANUP_CURSOR_SOURCES.get(table_name)
    if not cursor_sources:
        return

    if cutoff_time is None:
        for source_name in cursor_sources:
            connection.execute(
                text(
                    "UPDATE statistics_aggregation_cursors "
                    "SET last_processed_id = 0, updated_at = CURRENT_TIMESTAMP "
                    "WHERE source_name = :source_name"
                ),
                {"source_name": source_name},
            )
        return

    # 仅源表按天数部分清理时需按最新最大 ID 钳制游标；小时统计表只删旧桶，不回退或删除游标。
    if table_name not in _SOURCE_CLEANUP_CURSOR_TABLES:
        return
    max_id = int(
        connection.execute(text(f"SELECT COALESCE(MAX(id), 0) FROM {quoted_table_name}")).scalar_one() or 0
    )
    for source_name in cursor_sources:
        connection.execute(
            text(
                "UPDATE statistics_aggregation_cursors "
                "SET last_processed_id = MIN(last_processed_id, :max_id), "
                "    updated_at = CURRENT_TIMESTAMP "
                "WHERE source_name = :source_name"
            ),
            {"max_id": max_id, "source_name": source_name},
        )


def _delete_database_records(
    table_names: list[str],
    mode: DatabaseCleanupMode,
    older_than_days: int | None,
) -> tuple[int, dict[str, int]]:
    cutoff_time = _database_cleanup_cutoff(table_names, mode, older_than_days)

    removed_records = 0
    per_table_counts: dict[str, int] = {}
    existing_tables = set(inspect(engine).get_table_names())
    has_cursors_table = "statistics_aggregation_cursors" in existing_tables
    with engine.begin() as connection:
        for table_name in table_names:
            if table_name not in existing_tables:
                continue

            quoted_table_name = _quote_sqlite_identifier(table_name)
            if cutoff_time is None:
                result = connection.execute(text(f"DELETE FROM {quoted_table_name}"))
            else:
                date_column = _DATABASE_CLEANUP_TABLES[table_name]["date_column"]
                quoted_date_column = _quote_sqlite_identifier(date_column)
                result = connection.execute(
                    text(f"DELETE FROM {quoted_table_name} WHERE {quoted_date_column} < :cutoff_time"),
                    {"cutoff_time": cutoff_time},
                )
            removed = int(result.rowcount or 0)
            per_table_counts[table_name] = removed
            removed_records += removed
            if has_cursors_table:
                _sync_cleanup_aggregation_cursors(
                    connection,
                    table_name=table_name,
                    quoted_table_name=quoted_table_name,
                    cutoff_time=cutoff_time,
                )
    return removed_records, per_table_counts


async def _stop_runtime_before_restart() -> None:
    """WebUI 重启前调用统一的 MainSystem.shutdown() 停机。"""
    from src.main import MainSystem, get_active_main_system

    system = get_active_main_system() or MainSystem()
    await system.shutdown(reason="webui_restart")


async def _delayed_restart() -> None:
    await asyncio.sleep(0.5)  # 延迟 0.5 秒，确保响应已发送
    logger.info("WebUI 请求重启，正在停止运行时")
    from src.common.logger import shutdown_logging
    from src.common.runtime_loop import get_main_loop
    from src.main import get_active_main_system

    active_system = get_active_main_system()
    if active_system is not None:
        active_system.requested_exit_code = _RESTART_EXIT_CODE

    async def _shutdown_and_exit() -> None:
        try:
            await _stop_runtime_before_restart()
        except Exception as exc:
            logger.error(f"WebUI 重启前清理运行时失败，将继续退出以触发外部 runner 重启: {exc}", exc_info=True)
        finally:
            logger.info(f"WebUI 请求重启，退出代码 {_RESTART_EXIT_CODE}")
            shutdown_logging()
            os._exit(_RESTART_EXIT_CODE)

    main_loop = get_main_loop()
    if main_loop is not None and not main_loop.is_closed() and main_loop is not asyncio.get_running_loop():
        asyncio.run_coroutine_threadsafe(_shutdown_and_exit(), main_loop)
        return
    await _shutdown_and_exit()


def schedule_restart() -> None:
    """创建后台重启任务；需要在运行中的事件循环内调用。"""
    global _restart_task

    # 创建后台任务执行重启；退出码 42 是外部 runner 约定的重启状态码。
    if _restart_task is None or _restart_task.done():
        _restart_task = asyncio.create_task(_delayed_restart())


@router.post("/restart", response_model=RestartResponse)
async def restart_maibot():
    """
    重启麦麦主程序

    请求重启当前进程，配置更改将在重启后生效。
    注意：此操作会使麦麦暂时离线。
    """
    # 记录重启操作
    logger.info("WebUI 触发重启操作")

    schedule_restart()

    # 立即返回成功响应
    return RestartResponse(success=True, message="麦麦正在重启中...")


@router.get("/status", response_model=StatusResponse)
def get_maibot_status():
    """
    获取麦麦运行状态

    返回麦麦的运行状态、运行时长和版本信息。
    """
    uptime = time.time() - _start_time

    # 尝试获取版本信息（需要根据实际情况调整）
    version = MMC_VERSION  # 可以从配置或常量中读取

    return StatusResponse(
        running=True, uptime=uptime, version=version, start_time=datetime.fromtimestamp(_start_time).isoformat()
    )


def _load_update_notice(force: bool):
    notice = get_pending_update_notice("webui", current_version=MMC_VERSION)
    if notice is None and force:
        notice = build_debug_update_notice(MMC_VERSION)
    return notice


@router.get("/update-notice", response_model=UpdateNoticeResponse)
async def get_update_notice(force: bool = False) -> UpdateNoticeResponse:
    """获取当前 WebUI 是否需要弹出更新公告。"""

    notice = await asyncio.to_thread(_load_update_notice, force)
    if notice is None:
        return UpdateNoticeResponse(pending=False, current_version=MMC_VERSION)
    incompatible_plugins = await collect_update_incompatible_plugins(
        notice.from_version,
        notice.current_version,
    )
    return UpdateNoticeResponse(
        pending=True,
        current_version=notice.current_version,
        from_version=notice.from_version,
        versions=notice.versions,
        content=notice.content,
        incompatible_plugins=[
            IncompatiblePluginNoticeResponse(**asdict(plugin)) for plugin in incompatible_plugins
        ],
    )


@router.post("/update-notice/ack", response_model=UpdateNoticeAckResponse)
def ack_update_notice() -> UpdateNoticeAckResponse:
    """确认当前版本的 WebUI 更新公告已展示。"""

    mark_update_notice_seen("webui", current_version=MMC_VERSION)
    return UpdateNoticeAckResponse(success=True, message="更新公告已确认", version=MMC_VERSION)


@router.get("/update-history", response_model=UpdateHistoryResponse)
def get_update_history(
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=10)] = 3,
    before_version: str | None = None,
    section: Literal["webui"] | None = None,
) -> UpdateHistoryResponse:
    """按需读取历史版本更新记录。"""

    entries = get_changelog_history(
        MMC_VERSION,
        limit=limit + 1,
        offset=offset,
        before_version=before_version,
        section_heading=section,
    )
    visible_entries = entries[:limit]
    return UpdateHistoryResponse(
        entries=[
            UpdateHistoryEntryResponse(
                version=entry.version,
                title=entry.title,
                content=entry.markdown,
            )
            for entry in visible_entries
        ],
        next_offset=offset + len(visible_entries),
        has_more=len(entries) > limit,
    )


@router.get("/local-cache", response_model=LocalCacheStatsResponse)
def get_local_cache_stats() -> LocalCacheStatsResponse:
    """获取本地存储概览，数据库表详情会按需单独加载以加快首屏速度。"""
    return _get_or_build_local_cache_stats()


@router.get("/local-cache/database", response_model=DatabaseStorageStats)
def get_local_cache_database_stats() -> DatabaseStorageStats:
    """获取数据库文件、分页空闲空间和表级存储详情。"""
    return _get_or_build_database_stats()


@router.post("/local-cache/database/vacuum", response_model=LocalCacheDatabaseVacuumResponse)
def vacuum_local_cache_database() -> LocalCacheDatabaseVacuumResponse:
    """执行 SQLite VACUUM，释放删除记录后留下的空闲页。"""
    response = _vacuum_database_response()
    _invalidate_local_cache_stats_cache()
    return response


@router.get("/local-cache/data-entries", response_model=LocalCacheDataEntriesResponse)
def list_local_cache_data_entries(
    relative_path: Annotated[str, Query(description="相对于 data 目录的文件夹路径")] = "",
) -> LocalCacheDataEntriesResponse:
    """浏览 data 目录下的文件和文件夹，按需统计当前层级。"""
    return _build_data_entries_response(relative_path)


@router.delete("/local-cache/data-entries", response_model=LocalCacheCleanupResponse)
def delete_local_cache_data_entry(request: LocalCacheDataEntryDeleteRequest) -> LocalCacheCleanupResponse:
    """删除 data 目录中的非受保护文件或文件夹。"""
    try:
        return _delete_data_entry_response(request)
    finally:
        _invalidate_local_cache_stats_cache()


@router.get("/local-cache/images", response_model=LocalCacheImageListResponse)
def list_local_cache_images(
    target: Annotated[CacheImageTarget, Query(description="缓存类型：images 或 emoji")],
    page: Annotated[int, Query(ge=1, description="页码")] = 1,
    page_size: Annotated[int, Query(ge=1, le=200, description="每页数量")] = 40,
    start_date: Annotated[str | None, Query(description="开始日期，格式 YYYY-MM-DD")] = None,
    end_date: Annotated[str | None, Query(description="结束日期，格式 YYYY-MM-DD")] = None,
) -> LocalCacheImageListResponse:
    """分页列出 images 或 emoji 本地缓存中的图片文件。"""
    return _build_local_cache_image_list_response(
        target,
        page,
        page_size,
        start_date,
        end_date,
    )


@router.get("/local-cache/images/preview", response_model=None)
def preview_local_cache_image(
    target: Annotated[CacheImageTarget, Query(description="缓存类型：images 或 emoji")],
    relative_path: Annotated[str, Query(description="相对于缓存目录的图片路径")],
) -> FileResponse:
    """返回本地缓存图片文件预览。"""
    file_path = _resolve_cache_image_file(target, relative_path)
    media_type = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
    return FileResponse(file_path, media_type=media_type, filename=file_path.name)


@router.get("/maisaka-monitor/media/{media_kind}/{media_hash}", response_model=None)
def get_maisaka_monitor_media(media_kind: MonitorMediaKind, media_hash: str, playback: bool = False) -> Response:
    """默认返回原件。播放器按需请求 SILK 的 WAV 副本，旧版 .bin 语音同样按文件头识别。"""

    file_path = _resolve_monitor_media_file(media_kind, media_hash)
    if media_kind != "voice":
        media_type = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
        return FileResponse(file_path, media_type=media_type, filename=file_path.name)

    with file_path.open("rb") as audio:
        extension, media_type = detect_audio_format(audio.read(16))
        if not playback or extension != "silk":
            return FileResponse(file_path, media_type=media_type, filename=file_path.name)
        audio.seek(0)
        data = audio.read()
    if hashlib.sha256(data).hexdigest() != media_hash.strip():
        logger.error(f"回放语音与记录的哈希不一致: hash={media_hash}")
        raise HTTPException(status_code=422, detail="语音文件与记录不一致")
    try:
        wav = silk_to_wav(data)
    except ValueError as exc:
        logger.warning(f"回放语音解码失败: hash={media_hash}, error={exc}")
        raise HTTPException(status_code=422, detail="SILK 语音解码失败") from exc
    return Response(wav, media_type="audio/wav")


@router.delete("/local-cache/images", response_model=LocalCacheCleanupResponse)
def delete_local_cache_image(request: LocalCacheImageDeleteRequest) -> LocalCacheCleanupResponse:
    """删除 images 或 emoji 缓存中的单个图片文件。"""
    try:
        return _delete_local_cache_image_response(request)
    finally:
        _invalidate_local_cache_stats_cache()


@router.delete("/local-cache/images/bulk", response_model=LocalCacheCleanupResponse)
def delete_local_cache_images_bulk(request: LocalCacheImageBulkDeleteRequest) -> LocalCacheCleanupResponse:
    """按日期范围批量删除 images 或 emoji 缓存。"""
    try:
        return _delete_local_cache_images_bulk_response(request)
    finally:
        _invalidate_local_cache_stats_cache()


@router.get("/local-cache/log-directories", response_model=LocalCacheLogDirectoryListResponse)
def list_local_cache_log_directories() -> LocalCacheLogDirectoryListResponse:
    """列出 logs 目录下可分别清理的日志目录。"""
    return _build_local_cache_log_directory_list_response()


@router.delete("/local-cache/log-directories", response_model=LocalCacheCleanupResponse)
def delete_local_cache_log_directory(request: LocalCacheLogDirectoryDeleteRequest) -> LocalCacheCleanupResponse:
    """清理 logs 下的指定目录，空路径仅清理 logs 根目录下的文件。"""
    try:
        return _delete_local_cache_log_directory_response(request)
    finally:
        _invalidate_local_cache_stats_cache()


@router.post("/local-cache/database/cleanup-preview", response_model=DatabaseCleanupPreviewResponse)
def preview_local_cache_database_cleanup(
    request: DatabaseCleanupPreviewRequest,
) -> DatabaseCleanupPreviewResponse:
    """预览所选数据库表在当前清理条件下将删除的记录数。"""
    total_records, per_table = _count_database_cleanup_records(
        list(request.tables),
        request.database_mode,
        request.older_than_days,
    )
    return DatabaseCleanupPreviewResponse(total_records=total_records, per_table=per_table)


@router.post("/local-cache/cleanup", response_model=LocalCacheCleanupResponse)
def cleanup_local_cache(request: LocalCacheCleanupRequest) -> LocalCacheCleanupResponse:
    """清理指定的本地缓存区域。"""
    try:
        return _cleanup_local_cache_response(request)
    finally:
        _invalidate_local_cache_stats_cache()


# 可选：添加更多系统控制功能


@router.post("/reload-config")
async def reload_config():
    """在主循环重载主程序和模型配置，等待各组件完成更新。"""
    from src.common.runtime_loop import run_on_main_loop
    from src.config.config import config_manager

    if not await run_on_main_loop(config_manager.reload_config()):
        raise HTTPException(status_code=500, detail="配置重载失败，请检查主程序日志")
    return {"success": True, "message": "配置已重载"}
