from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from time import perf_counter
from typing import Any, Deque, Dict, Iterable, List, Literal, Optional, Sequence, Set, Tuple

import asyncio
import hashlib
import heapq
import random
import re
import weakref

from rapidfuzz.distance import Levenshtein
from sqlmodel import col, select, update

from src.common.paths import get_instance_root
from src.common.data_models.image_data_model import MaiEmoji
from src.common.data_models.llm_service_data_models import LLMImageOptions
from src.common.database.database import get_db_session
from src.common.database.database_model import Images, ImageType
from src.common.logger import get_logger
from src.common.utils.image_path import resolve_stored_image_path, serialize_stored_image_path
from src.common.utils.utils_image import ImageUtils
from src.config.config import config_manager, global_config
from src.plugin_runtime.hook_schema_utils import build_object_schema
from src.plugin_runtime.host.hook_dispatcher import HookAbortedError
from src.plugin_runtime.host.hook_spec_registry import HookSpec, HookSpecRegistry
from src.prompt.prompt_manager import prompt_manager
from src.services.llm_service import LLMServiceClient

logger = get_logger("emoji")

PROJECT_ROOT = get_instance_root()
DATA_DIR = PROJECT_ROOT / "data"
EmojiDescription = Tuple[str, List[str]]
EmojiRegisterStatus = Literal["registered", "skipped", "failed"]
EMOJI_DIR = DATA_DIR / "emoji"  # 表情包存储目录


@dataclass
class EmojiMaintenanceResult:
    """单轮表情包库维护结果。"""

    scanned_candidates: int = 0
    registered_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    removed_count: int = 0
    available_count: int = 0
    index_backfill_ok: bool = True
MAX_EMOJI_FOR_PROMPT = 20  # 最大允许的表情包描述数量于图片替换的 prompt 中
RECENT_EMOJI_WINDOW = 2
MIN_EMOTION_SIMILARITY = 0.5
BYTES_PER_MIB = 1024 * 1024


def register_emoji_hook_specs(registry: HookSpecRegistry) -> list[HookSpec]:
    """注册表情包系统内置 Hook 规格。

    Args:
        registry: 目标 Hook 规格注册中心。

    Returns:
        List[HookSpec]: 实际注册的 Hook 规格列表。
    """

    emoji_schema = {
        "type": "object",
        "description": "当前表情包的序列化信息，主要包含 file_hash、description、emotions 等字段。",
    }
    return registry.register_hook_specs(
        [
            HookSpec(
                name="emoji.receive.before_cache",
                description="聊天表情未命中缓存且即将写入时触发，可跳过该表情的缓存和内置识别。",
                parameters_schema=build_object_schema(
                    {
                        "emoji_hash": {"type": "string", "description": "表情包的 SHA-256 哈希。"},
                        "binary_data_base64": {"type": "string", "description": "原始表情包的 Base64 数据。"},
                        "session_id": {"type": "string", "description": "来源聊天会话 ID。"},
                    },
                    required=["emoji_hash", "binary_data_base64", "session_id"],
                ),
                default_timeout_ms=5000,
                allow_abort=True,
                allow_kwargs_mutation=False,
            ),
            HookSpec(
                name="emoji.maintenance.before_register",
                description="定时维护尝试注册候选表情前触发，可跳过当前候选并继续扫描。",
                parameters_schema=build_object_schema(
                    {
                        "file_name": {"type": "string", "description": "候选表情包文件名。"},
                        "file_size": {"type": "integer", "description": "候选文件的字节数。"},
                    },
                    required=["file_name", "file_size"],
                ),
                default_timeout_ms=5000,
                allow_abort=True,
                allow_kwargs_mutation=False,
            ),
            HookSpec(
                name="emoji.register.after_build_description",
                description="视觉模型生成表情包描述后触发，可改写描述或中止本次描述生成。",
                parameters_schema=build_object_schema(
                    {
                        "emoji": emoji_schema,
                        "description": {"type": "string", "description": "当前生成出的表情包描述。"},
                        "image_format": {"type": "string", "description": "表情图片格式。"},
                    },
                    required=["emoji", "description", "image_format"],
                ),
                default_timeout_ms=5000,
                allow_abort=True,
                allow_kwargs_mutation=True,
            ),
        ]
    )


def _get_runtime_manager() -> Any:
    """获取插件运行时管理器。

    Returns:
        Any: 插件运行时管理器单例。
    """

    from src.plugin_runtime.integration import get_plugin_runtime_manager

    return get_plugin_runtime_manager()


def _serialize_emoji_for_hook(emoji: Optional[MaiEmoji]) -> Optional[dict[str, Any]]:
    """将表情包对象序列化为 Hook 可传输载荷。

    Args:
        emoji: 待序列化的表情包对象。

    Returns:
        Optional[Dict[str, Any]]: 序列化后的字典；当表情为空时返回 ``None``。
    """

    if emoji is None:
        return None

    return {
        "file_hash": str(emoji.file_hash or "").strip(),
        "file_name": emoji.file_name,
        "full_path": str(emoji.full_path),
        "description": emoji.description,
        "emotions": [str(item).strip() for item in _normalize_emoji_tag_text(emoji.description)],
        "query_count": int(emoji.query_count),
    }


def _normalize_emoji_tag_text(raw_values: Any) -> list[str]:
    """将文本或标签列表转为去重的情绪标签列表。"""
    if isinstance(raw_values, str):
        if not raw_values:
            return []
        parts = re.split(r"[,，、;；\r\n\t]+", raw_values.strip())
        normalized_tags = [str(part).strip() for part in parts if str(part).strip()]
    elif isinstance(raw_values, list):
        normalized_tags: list[str] = []
        for value in raw_values:
            normalized_tags.extend(_normalize_emoji_tag_text(value))
    else:
        return []

    deduped_tags: list[str] = []
    seen: set[str] = set()
    for tag in normalized_tags:
        normalized_tag = tag.strip()
        if not normalized_tag:
            continue
        lowered = normalized_tag.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        deduped_tags.append(normalized_tag)
    return deduped_tags


def _get_emoji_emotions(emoji: MaiEmoji) -> list[str]:
    """获取表情包情绪标签。"""
    return _normalize_emoji_tag_text(emoji.description)


def _ensure_directories() -> None:
    """确保表情包相关目录存在"""
    EMOJI_DIR.mkdir(parents=True, exist_ok=True)


def _is_available_emoji_record(record: Images) -> bool:
    """判断数据库记录对应的表情包文件当前是否可用。"""
    if record.no_file_flag:
        return False

    record_path = resolve_stored_image_path(record.full_path)
    return record_path.exists() and record_path.is_file()


def _known_emoji_paths() -> set[Path]:
    """读取已处理表情的路径并核对文件是否存在。"""
    with get_db_session(auto_commit=False) as session:
        paths = session.exec(
            select(Images.full_path).where(
                col(Images.image_type) == ImageType.EMOJI,
                col(Images.is_registered) | col(Images.is_banned) | col(Images.vlm_processed),
            )
        ).all()
    return {path for raw_path in paths if (path := _resolve_existing_emoji_path(raw_path))}


def _resolve_existing_emoji_path(raw_path: str | Path | None) -> Optional[Path]:
    """将表情包路径归一化；路径为空或不存在时返回 ``None``。"""
    if not raw_path:
        return None

    record_path = resolve_stored_image_path(raw_path)
    if not record_path.exists() or not record_path.is_file():
        return None
    return record_path


def _get_max_collected_emoji_bytes() -> int:
    """获取收集表情包的最大字节数；配置为 0 时不限制。"""

    max_size_mb = float(global_config.emoji.max_emoji_size_mb)
    if max_size_mb <= 0:
        return 0
    return int(max_size_mb * BYTES_PER_MIB)


def _is_collected_emoji_size_allowed(size_bytes: int) -> bool:
    """判断待收集表情包是否超过配置的大小上限。"""

    max_size_bytes = _get_max_collected_emoji_bytes()
    return max_size_bytes <= 0 or size_bytes <= max_size_bytes


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


emoji_manager_vlm = LLMServiceClient(task_name="vlm", request_type="emoji.see")


class EmojiManager:
    """
    表情包管理器
    """

    def __init__(self) -> None:
        """初始化表情包管理器。"""
        _ensure_directories()

        self._emoji_by_hash: Dict[str, MaiEmoji] = {}
        self._catalog_version: int = 0
        self._hash_publish_versions: Dict[str, int] = {}
        # 按成功发送顺序记录；重复发送也占一次，最近一次使用重新开始冷却。
        self.recent_emoji_hashes: Deque[str] = deque(maxlen=RECENT_EMOJI_WINDOW)
        self._maintenance_wakeup_event: asyncio.Event = asyncio.Event()
        self._maintenance_loop: Optional[asyncio.AbstractEventLoop] = None
        self._maintenance_lock: Optional[asyncio.Lock] = None
        self._maintenance_lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self._pending_description_tasks: Dict[str, asyncio.Task[Optional[EmojiDescription]]] = {}
        self._emoji_save_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._reload_callback_registered: bool = False

        config_manager.register_reload_callback(self.reload_runtime_config)
        self._reload_callback_registered = True

        logger.info("启动表情包管理器")

    @property
    def emojis(self) -> list[MaiEmoji]:
        """当前可发送表情包列表（由哈希目录派生）。"""
        return list(self._emoji_by_hash.values())

    @property
    def _emoji_num(self) -> int:
        return len(self._emoji_by_hash)

    def _get_maintenance_lock(self) -> asyncio.Lock:
        running_loop = asyncio.get_running_loop()
        if self._maintenance_lock is None or self._maintenance_lock_loop is not running_loop:
            self._maintenance_lock = asyncio.Lock()
            self._maintenance_lock_loop = running_loop
        return self._maintenance_lock

    def _signal_maintenance_wakeup(self) -> None:
        loop = self._maintenance_loop
        if loop is not None and not loop.is_closed():
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is not loop:
                loop.call_soon_threadsafe(self._maintenance_wakeup_event.set)
                return
        self._maintenance_wakeup_event.set()

    def reload_runtime_config(self) -> None:
        """响应配置热重载，重置维护循环等待时间以应用最新配置。"""
        self._signal_maintenance_wakeup()
        if global_config.emoji.check_interval <= 0:
            logger.info("[配置热重载] Emoji 模块配置已更新，自动定时检查已关闭")
        else:
            logger.info("[配置热重载] Emoji 模块配置已更新，将按新的检查间隔等待后执行维护")

    def shutdown(self) -> None:
        """清理 EmojiManager 生命周期资源。"""
        if not self._reload_callback_registered:
            return
        config_manager.unregister_reload_callback(self.reload_runtime_config)
        self._reload_callback_registered = False
        self._signal_maintenance_wakeup()
        logger.info("[关闭] Emoji 模块已注销配置热重载回调")

    def _cache_normalized_emotions(self, emoji: MaiEmoji) -> None:
        """预计算小写情绪标签，查询时不再对每个表情做正则切分。"""
        emoji.normalized_emotions = [tag.lower() for tag in _normalize_emoji_tag_text(emoji.description)]

    def _emoji_save_lock(self, hash_str: str) -> asyncio.Lock:
        save_lock = self._emoji_save_locks.get(hash_str)
        if save_lock is None:
            save_lock = asyncio.Lock()
            self._emoji_save_locks[hash_str] = save_lock
        return save_lock

    async def get_emoji_description(
        self,
        *,
        emoji_bytes: Optional[bytes] = None,
        emoji_hash: Optional[str] = None,
        session_id: str = "",
        wait_for_build: bool = True,
    ) -> Optional[EmojiDescription]:
        """
        根据表情包哈希获取表情包描述和情感列表的封装方法

        Args:
            emoji_bytes (Optional[bytes]): 表情包的字节数据，如果提供了字节数据但数据库中没有找到对应记录，则会尝试构建表情包描述
            emoji_hash (Optional[str]): 表情包的哈希值，如果提供了哈希值则优先使用哈希值查找表情包描述
            wait_for_build (bool): 未命中缓存时是否同步等待描述构建完成
        Returns:
            return (Optional[Tuple[str, List[str]]]): 如果找到对应的表情包，则返回包含描述和情感标签的元组；若没找到，则尝试构建表情包描述并返回，如果构建失败则返回 None
        Raises:
            ValueError: 如果既没有提供表情包字节数据，也没有提供表情包哈希值，则抛出异常
            Exception: 如果在缓存表情包的过程中发生错误，则抛出异常
        """
        # 先查找
        if emoji_hash is None:
            if emoji_bytes is None:
                raise ValueError("获取表情包描述失败: 既没有提供表情包字节数据，也没有提供表情包哈希值")
            emoji_hash = await asyncio.to_thread(_sha256_hex, emoji_bytes)

        if emoji_bytes and not _is_collected_emoji_size_allowed(len(emoji_bytes)):
            # 超限时仍可复用已知描述，跳过原件收集和缺失文件回填。
            logger.info(f"表情包超过收集上限，跳过缓存: hash={emoji_hash} bytes={len(emoji_bytes)}")
            emoji_bytes = None

        if emoji := self.get_emoji_by_hash(emoji_hash):
            if emoji_bytes and await asyncio.to_thread(_resolve_existing_emoji_path, emoji.full_path) is None:
                restored_emoji = await self.ensure_emoji_saved(emoji_bytes, emoji_hash=emoji_hash)
                emoji.full_path = restored_emoji.full_path
                emoji.file_name = restored_emoji.file_name
                self.publish_registered_emoji(emoji)
            return emoji.description, _normalize_emoji_tag_text(emoji.description)
        cached = await asyncio.to_thread(self._read_emoji_description_record, emoji_hash)
        if cached is not None:
            cached_description, no_file_flag, file_exists = cached
            if emoji_bytes and (no_file_flag or not file_exists):
                await self.ensure_emoji_saved(emoji_bytes, emoji_hash=emoji_hash)
            return cached_description, _normalize_emoji_tag_text(cached_description)

        # 如果提供了字节数据但数据库中没有找到，尝试构建
        if not emoji_bytes:
            return None
        hook_result = await _get_runtime_manager().invoke_hook(
            "emoji.receive.before_cache",
            emoji_hash=emoji_hash,
            binary_data_base64=await asyncio.to_thread(ImageUtils.image_bytes_to_base64, emoji_bytes),
            session_id=session_id,
        )
        if hook_result.aborted:
            logger.info(f"插件跳过聊天表情缓存: {emoji_hash} {HookAbortedError(hook_result)}")
            return None
        saved_emoji = await self.ensure_emoji_saved(emoji_bytes, emoji_hash=emoji_hash)
        if not config_manager.is_vlm_task_configured():
            logger.info("未配置 VLM 模型，跳过表情包识别、打标签和审核")
            return None
        if not wait_for_build:
            self._schedule_description_build(saved_emoji, session_id=session_id)
            return None
        return await self._build_and_cache_emoji_description(saved_emoji, session_id=session_id)

    async def ensure_emoji_saved(
        self,
        emoji_bytes: bytes,
        *,
        emoji_hash: Optional[str] = None,
    ) -> MaiEmoji:
        """先缓存表情包文件与数据库记录，确保后续可按 hash 回填。"""
        if not _is_collected_emoji_size_allowed(len(emoji_bytes)):
            max_size_mb = global_config.emoji.max_emoji_size_mb
            raise ValueError(f"表情包大小超过收集上限 {max_size_mb:g} MB，跳过缓存")

        hash_str = emoji_hash or await asyncio.to_thread(_sha256_hex, emoji_bytes)

        save_lock = self._emoji_save_lock(hash_str)
        async with save_lock:
            return await self._ensure_emoji_saved_locked(emoji_bytes, hash_str)

    def _read_emoji_description_record(self, emoji_hash: str) -> Optional[tuple[str, bool, bool]]:
        with get_db_session(auto_commit=False) as session:
            statement = select(Images).filter_by(image_hash=emoji_hash, image_type=ImageType.EMOJI).limit(1)
            result = session.exec(statement).first()
            if result is None:
                return None
            file_exists = _resolve_existing_emoji_path(result.full_path) is not None
            return result.description or "", bool(result.no_file_flag), file_exists

    def _load_saved_emoji(self, hash_str: str) -> Optional[MaiEmoji]:
        try:
            with get_db_session(auto_commit=False) as session:
                statement = select(Images).filter_by(image_hash=hash_str, image_type=ImageType.EMOJI).limit(1)
                record = session.exec(statement).first()
                if record is None:
                    return None
                if record.no_file_flag or _resolve_existing_emoji_path(record.full_path) is None:
                    return None
                return MaiEmoji.from_db_instance(record)
        except Exception as e:
            logger.error(f"缓存表情包前查询数据库时出错: {e}")
            raise

    def _upsert_unregistered_emoji(self, emoji: MaiEmoji) -> None:
        try:
            with get_db_session() as session:
                statement = select(Images).filter_by(image_hash=emoji.file_hash, image_type=ImageType.EMOJI).limit(1)
                if existing_record := session.exec(statement).first():
                    existing_record.full_path = serialize_stored_image_path(emoji.full_path)
                    existing_record.mark_file_present()
                    session.add(existing_record)
                else:
                    image_record = emoji.to_db_instance()
                    image_record.is_registered = False
                    image_record.is_banned = False
                    image_record.mark_file_present()
                    image_record.query_count = 0
                    session.add(image_record)
        except Exception as e:
            logger.error(f"缓存表情包记录到数据库时出错: {e}")
            raise

    async def _ensure_emoji_saved_locked(self, emoji_bytes: bytes, hash_str: str) -> MaiEmoji:
        """按 hash 串行化缓存写入，避免同一临时文件被并发消费。"""
        existing = await asyncio.to_thread(self._load_saved_emoji, hash_str)
        if existing is not None:
            return existing

        logger.info(f"表情包不存在于数据库中，准备缓存新表情包，哈希值: {hash_str}")
        tmp_file_path = EMOJI_DIR / f"{hash_str}.tmp"

        def write_emoji_file() -> MaiEmoji:
            tmp_file_path.write_bytes(emoji_bytes)
            return MaiEmoji(full_path=tmp_file_path, image_bytes=emoji_bytes)

        emoji = await asyncio.to_thread(write_emoji_file)
        try:
            await emoji.calculate_hash_format()
        except Exception as exc:
            # 格式识别失败的临时文件不能进入数据库，也不能留给维护任务反复注册。
            await asyncio.to_thread(tmp_file_path.unlink, missing_ok=True)
            raise ValueError(f"表情包格式识别失败，无法缓存: {tmp_file_path}") from exc

        await asyncio.to_thread(self._upsert_unregistered_emoji, emoji)
        emoji.image_bytes = None
        return emoji

    def _schedule_description_build(self, emoji: MaiEmoji, *, session_id: str) -> None:
        """按哈希合并后台识别任务，复用已缓存的表情包。"""
        emoji_hash = emoji.file_hash
        if emoji_hash in self._pending_description_tasks:
            return

        task = asyncio.create_task(self._build_and_cache_emoji_description(emoji, session_id=session_id))
        self._pending_description_tasks[emoji_hash] = task
        task.add_done_callback(lambda finished_task: self._finalize_description_build(emoji_hash, finished_task))

    def _finalize_description_build(self, emoji_hash: str, task: asyncio.Task[Optional[EmojiDescription]]) -> None:
        """回收表情包描述后台构建任务。"""
        del self._pending_description_tasks[emoji_hash]
        if task.cancelled():
            return
        try:
            task.result()
        except Exception:
            logger.exception("表情包描述后台构建失败，哈希值: %s", emoji_hash)

    async def _build_and_cache_emoji_description(
        self, emoji: MaiEmoji, *, session_id: str
    ) -> Optional[EmojiDescription]:
        """构建并缓存表情包描述和情绪标签。"""
        success, emoji = await self.build_emoji_description(emoji, session_id=session_id)
        if not success:
            return None
        await asyncio.to_thread(self._persist_cached_emoji_description, emoji)
        return emoji.description, emoji.emotion

    def _persist_cached_emoji_description(self, emoji: MaiEmoji) -> None:
        with get_db_session() as session:
            statement = select(Images).filter_by(image_hash=emoji.file_hash, image_type=ImageType.EMOJI).limit(1)
            if image_record := session.exec(statement).first():
                image_record.full_path = serialize_stored_image_path(emoji.full_path)
                image_record.description = emoji.description
                image_record.mark_file_present()
                session.add(image_record)

    def _scan_registered_emojis(self) -> Tuple[Dict[str, MaiEmoji], int, int, float, float]:
        """扫描已注册且未禁用的表情包，清理破损记录并返回新的哈希目录。"""
        _ensure_directories()
        started_at = perf_counter()
        catalog: Dict[str, MaiEmoji] = {}
        removed_record_count = 0
        with get_db_session(auto_commit=False) as session:
            # 在数据库中筛选，避免为普通图片和未启用表情构造 ORM 对象。
            # 保留 no_file_flag 记录，让下方清理逻辑继续移除破损注册记录。
            statement = select(Images).filter_by(
                image_type=ImageType.EMOJI,
                is_registered=True,
                is_banned=False,
            )
            results = session.exec(statement).all()
            query_elapsed = perf_counter() - started_at
            build_started_at = perf_counter()
            for record in results:
                try:
                    if record.no_file_flag or _resolve_existing_emoji_path(record.full_path) is None:
                        logger.warning(
                            f"[数据库] 已注册表情包缺少实际文件，删除破损注册记录: "
                            f"id={record.id}, path={record.full_path}"
                        )
                        session.delete(record)
                        removed_record_count += 1
                        continue
                    emoji = MaiEmoji.from_db_instance(record)
                    self._cache_normalized_emotions(emoji)
                    if emoji.file_hash:
                        catalog[emoji.file_hash] = emoji
                except Exception as e:
                    logger.error(
                        f"[数据库] 加载表情包记录时出错，将删除异常记录: {e}\n"
                        f"记录ID: {record.id}, 路径: {record.full_path}"
                    )
                    session.delete(record)
                    removed_record_count += 1
            build_elapsed = perf_counter() - build_started_at
            if removed_record_count > 0:
                session.commit()
        return catalog, removed_record_count, len(results), query_elapsed, build_elapsed

    def load_emojis_from_db(self) -> None:
        """
        从数据库加载已注册的表情包

        Raises:
            Exception: 如果加载过程中发生不可恢复错误，则抛出异常
        """
        started_at = perf_counter()
        logger.debug("[数据库] 开始加载已注册且未禁用的表情包记录...")
        try:
            catalog, removed_record_count, candidate_count, query_elapsed, build_elapsed = (
                self._scan_registered_emojis()
            )
            self._emoji_by_hash = catalog
            total_elapsed = perf_counter() - started_at
            finalize_elapsed = max(0.0, total_elapsed - query_elapsed - build_elapsed)
            logger.info(
                f"[数据库] 成功加载 {self._emoji_num} 个已注册表情包，"
                f"清理破损注册记录 {removed_record_count} 条，候选记录={candidate_count}，"
                f"查询={query_elapsed:.3f}s，"
                f"校验构建={build_elapsed:.3f}s，"
                f"事务收尾={finalize_elapsed:.3f}s，"
                f"总耗时={total_elapsed:.3f}s"
            )
        except Exception as e:
            logger.critical(f"[数据库] 加载表情包记录时发生不可恢复错误: {e}")
            self._emoji_by_hash = {}
            raise e

    def register_emoji_to_db(self, emoji: MaiEmoji, *, replace_hash: Optional[str] = None) -> EmojiRegisterStatus:
        # sourcery skip: extract-method
        """Register an emoji in the database without moving its source file."""
        if not emoji or not isinstance(emoji, MaiEmoji):
            logger.error("[register_emoji] Invalid emoji object")
            return "failed"
        if not emoji.full_path.exists():
            logger.error(f"[register_emoji] Emoji file does not exist: {emoji.full_path}")
            return "failed"

        try:
            with get_db_session() as session:
                statement = select(Images).filter_by(image_hash=emoji.file_hash, image_type=ImageType.EMOJI).limit(1)
                existing_record = session.exec(statement).first()
                if existing_record:
                    if existing_record.is_banned:
                        logger.info(f"[register_emoji] Emoji is banned, skipping: {emoji.file_hash}")
                        return "skipped"
                    if existing_record.is_registered and _is_available_emoji_record(existing_record):
                        # logger.info(f"[register_emoji] Emoji already registered, skipping: {emoji.file_hash}")
                        return "skipped"

                    normalized_description = str(emoji.description or existing_record.description or "").strip()
                    normalized_emotions = _normalize_emoji_tag_text(normalized_description)
                    register_time = existing_record.register_time or datetime.now()

                    existing_record.full_path = serialize_stored_image_path(emoji.full_path)
                    existing_record.description = normalized_description
                    existing_record.query_count = max(int(existing_record.query_count), int(emoji.query_count))
                    existing_record.last_used_time = emoji.last_used_time or existing_record.last_used_time
                    existing_record.is_registered = True
                    existing_record.is_banned = False
                    existing_record.mark_file_present()
                    existing_record.register_time = register_time
                    session.add(existing_record)

                    emoji.description = normalized_description
                    emoji.emotion = normalized_emotions
                    self._cache_normalized_emotions(emoji)
                    emoji.query_count = existing_record.query_count
                    emoji.last_used_time = existing_record.last_used_time
                    emoji.register_time = register_time

                else:
                    image_record = emoji.to_db_instance()
                    image_record.is_registered = True
                    image_record.is_banned = False
                    image_record.mark_file_present()
                    image_record.register_time = datetime.now()
                    session.add(image_record)
                    session.flush()
                    emoji.register_time = image_record.register_time

                if replace_hash is not None:
                    # 模型决策期间可能有人锁定旧表情。换入和换出必须同时提交。
                    removed = session.exec(
                        update(Images)
                        .where(
                            col(Images.image_hash) == replace_hash,
                            col(Images.image_type) == ImageType.EMOJI,
                            col(Images.is_registered).is_(True),
                            col(Images.is_locked).is_(False),
                        )
                        .values(is_registered=False)
                    )
                    if removed.rowcount != 1:
                        session.rollback()
                        return "skipped"
        except Exception as e:
            logger.error(f"[register_emoji] Failed to write database record: {e}")
            return "failed"

        logger.info(f"[register_emoji] 表情包已注册: {emoji.file_hash}")
        return "registered"

    def delete_emoji(self, emoji: MaiEmoji, keep_desc: bool = True) -> bool:
        """
        删除表情包的文件和数据库记录

        Args:
            emoji (MaiEmoji): 需要删除的表情包对象
            keep_desc (bool): 默认为 True，删除原件后取消注册并保留描述缓存。
                传入 False 会同时删除数据库记录。
        Returns:
            return (bool): 删除是否成功
        """
        # 删除文件
        file_to_delete = emoji.full_path
        try:
            file_to_delete.unlink()
            logger.info(f"[删除表情包] 成功删除表情包文件: {emoji.file_name}")
        except FileNotFoundError:
            logger.warning(f"[删除表情包] 表情包文件 {emoji.file_name} 不存在，跳过文件删除")
        except Exception as e:
            logger.error(f"[删除表情包] 删除表情包文件时出错: {e}")
            return False

        # 删除数据库记录
        try:
            with get_db_session() as session:
                statement = select(Images).filter_by(image_hash=emoji.file_hash, image_type=ImageType.EMOJI).limit(1)
                if image_record := session.exec(statement).first():
                    if keep_desc:
                        image_record.is_registered = False
                        image_record.mark_file_missing(datetime.now())
                        session.add(image_record)
                        logger.info(f"[删除表情包] 成功修改数据库中的表情包记录: {emoji.file_name}")
                    else:
                        session.delete(image_record)
                        logger.info(f"[删除表情包] 成功删除数据库中的表情包记录: {emoji.file_name}")
                else:
                    logger.warning(f"[删除表情包] 数据库中未找到表情包记录: {emoji.file_name}")
        except Exception as e:
            logger.error(f"[删除表情包] 删除数据库记录时出错: {e}")
            # 如果数据库记录删除失败，但文件可能已删除，记录一个警告
            if file_to_delete.exists():
                logger.warning(f"[删除表情包] 数据库记录修改失败，但文件仍存在: {emoji.file_name}")
            return False

        return True

    def update_emoji_usage(self, emoji: MaiEmoji) -> bool:
        # sourcery skip: extract-method
        """
        更新表情包的使用情况，更新查询次数和上次使用时间

        Args:
            emoji (MaiEmoji): 使用的表情包对象
        Returns:
            return (bool): 更新是否成功
        """
        if not emoji or not emoji.file_hash:
            logger.error("[更新表情包使用] 无效的表情包对象")
            return False

        return self.update_emoji_usage_by_hash(emoji.file_hash, emoji=emoji)

    def update_emoji_usage_by_hash(
        self,
        emoji_hash: str,
        *,
        emoji: Optional[MaiEmoji] = None,
        log_missing: bool = True,
    ) -> bool:
        """按表情包哈希记录一次真实发送使用。"""

        normalized_hash = emoji_hash.strip()
        if not normalized_hash:
            logger.error("[更新表情包使用] 无效的表情包哈希")
            return False

        try:
            with get_db_session() as session:
                statement = select(Images).filter_by(image_hash=normalized_hash, image_type=ImageType.EMOJI).limit(1)
                if image_record := session.exec(statement).first():
                    current_time = datetime.now()
                    image_record.query_count += 1
                    image_record.last_used_time = current_time
                    if emoji is None:
                        emoji = self._emoji_by_hash.get(normalized_hash)
                    if emoji is not None:
                        emoji.query_count = image_record.query_count
                        emoji.last_used_time = current_time
                    session.add(image_record)
                    # logger.info(f"[记录表情包使用] 成功记录表情包使用: {normalized_hash}")
                else:
                    if log_missing:
                        logger.error(f"[记录表情包使用] 未找到表情包记录: {normalized_hash}")
                    return False
        except Exception as e:
            logger.error(f"[记录表情包使用] 记录使用时出错: {e}")
            return False
        self.recent_emoji_hashes.append(normalized_hash)
        return True

    def get_emoji_by_hash(self, emoji_hash: str) -> Optional[MaiEmoji]:
        """
        根据哈希值从已注册表情包内存列表获取表情包对象

        Args:
            emoji_hash (str): 表情包的哈希值
        Returns:
            return (Optional[MaiEmoji]): 返回已注册表情包对象，如果未找到则返回 None
        """
        emoji = self._emoji_by_hash.get(emoji_hash)
        if emoji is None:
            logger.debug(f"[获取表情包] 已注册表情包内存列表未命中，哈希值: {emoji_hash}")
            return None
        return emoji

    def publish_registered_emojis(self, emojis: Sequence[MaiEmoji]) -> None:
        """在主循环中批量更新刚提交的可发送表情并刷新哈希目录。"""
        incoming_by_hash: Dict[str, MaiEmoji] = {}
        for emoji in emojis:
            if not emoji or not emoji.file_hash:
                continue
            emoji.image_bytes = None
            self._cache_normalized_emotions(emoji)
            incoming_by_hash[emoji.file_hash] = emoji
        if not incoming_by_hash:
            return
        updated = dict(self._emoji_by_hash)
        updated.update(incoming_by_hash)
        self._emoji_by_hash = updated
        self._catalog_version += 1
        for file_hash in incoming_by_hash:
            self._hash_publish_versions[file_hash] = self._catalog_version

    def publish_registered_emoji(self, emoji: MaiEmoji) -> None:
        """在主循环中更新刚提交的可发送表情。"""
        self.publish_registered_emojis([emoji])

    def remove_emojis_by_hash(self, emoji_hashes: Iterable[str]) -> None:
        """在主循环中按哈希批量移除可发送表情。"""
        targets = {str(h).strip() for h in emoji_hashes if str(h).strip()}
        if not targets:
            return
        self._emoji_by_hash = {
            file_hash: item
            for file_hash, item in self._emoji_by_hash.items()
            if file_hash not in targets
        }
        self._catalog_version += 1
        for file_hash in targets:
            self._hash_publish_versions.pop(file_hash, None)

    def get_emoji_by_hash_from_db(self, emoji_hash: str) -> Optional[MaiEmoji]:
        """
        根据哈希值从数据库获取表情包对象

        Args:
            emoji_hash (str): 表情包的哈希值
        Returns:
            return (Optional[MaiEmoji]): 返回表情包对象，如果未找到则返回 None
        """
        try:
            with get_db_session(auto_commit=False) as session:
                statement = (
                    select(Images)
                    .filter_by(image_hash=emoji_hash, image_type=ImageType.EMOJI, is_banned=False)
                    .limit(1)
                )
                if image_record := session.exec(statement).first():
                    if image_record.no_file_flag:
                        logger.warning(f"[数据库] 表情包记录 {emoji_hash} 标记为文件不存在，无法获取表情包对象")
                        return None
                    return MaiEmoji.from_db_instance(image_record)
                logger.info(f"[数据库] 未找到哈希值为 {emoji_hash} 的表情包记录")
                return None
        except Exception as e:
            logger.error(f"[数据库] 获取表情包时出错: {e}")
            return None

    async def get_emoji_for_emotion(self, emotion_label: str) -> Optional[MaiEmoji]:
        """
        根据文本情感标签获取合适的表情包

        Args:
            emotion_label (str): 文本的情感标签
        Returns:
            return (Optional[MaiEmoji]): 返回表情包对象，如果未找到则返回 None
        """
        if not self.emojis:
            logger.warning("[获取表情包] 表情包列表为空")
            return None

        emoji_similarities = await asyncio.to_thread(self._calculate_emotion_similarity_list, emotion_label)
        # 从达到最低相似度的表情包中取分数最高的 10 个参与随机选择
        eligible_emojis = (item for item in emoji_similarities if item[1] >= MIN_EMOTION_SIMILARITY)
        top_emojis = heapq.nlargest(10, eligible_emojis, key=lambda item: item[1])
        if not top_emojis:
            logger.info("[获取表情包] 未找到匹配的表情包")
            return None

        selected_emoji, similarity = random.choice(top_emojis)
        logger.info(
            f"[获取表情包] 为[{emotion_label}]选中表情包: "
            f"{selected_emoji.file_name}({','.join(_get_emoji_emotions(selected_emoji))})，相似度: {similarity:.4f}",
        )
        return selected_emoji

    async def replace_an_emoji_by_llm(self, new_emoji: MaiEmoji, *, session_id: str = "") -> bool:
        """
        使用 LLM 决策替换一个表情包

        **不校验是否开启表情包偷取**

        Args:
            new_emoji (MaiEmoji): 新添加的表情包对象
        Returns:
            return (bool): 是否成功替换了一个表情包
        """
        # sourcery skip: use-getitem-for-re-match-groups
        def eligible_hashes() -> Set[str]:
            with get_db_session(auto_commit=False) as session:
                statement = select(Images.image_hash).filter_by(
                    image_type=ImageType.EMOJI, is_registered=True, is_locked=False, is_banned=False,
                )
                return set(session.exec(statement).all())

        eligible = await asyncio.to_thread(eligible_hashes)
        eligible.discard(new_emoji.file_hash)
        candidates = [emoji for emoji in self.emojis if emoji.file_hash in eligible]
        if not candidates:
            return False
        probabilities = [1 / (emoji.query_count + 1) for emoji in candidates]
        selected_emojis = random.choices(
            candidates, weights=probabilities, k=min(MAX_EMOJI_FOR_PROMPT, len(candidates))
        )
        emoji_info_list: list[str] = []
        for i, emoji in enumerate(selected_emojis):
            time_str = emoji.register_time.strftime("%Y-%m-%d %H:%M:%S") if emoji.register_time else "未知时间"
            emoji_info = (
                f"编号: {i + 1}\n描述: {emoji.description}\n使用次数: {emoji.query_count}\n添加时间: {time_str}\n"
            )
            emoji_info_list.append(emoji_info)

        emoji_replace_prompt_template = await asyncio.to_thread(prompt_manager.get_prompt, "emoji_replace")
        emoji_replace_prompt_template.add_context("nickname", global_config.bot.nickname)
        emoji_replace_prompt_template.add_context("emoji_num", str(self._emoji_num))
        emoji_replace_prompt_template.add_context("emoji_num_max", str(global_config.emoji.max_reg_num))
        emoji_replace_prompt_template.add_context("emoji_list", "\n".join(emoji_info_list))
        emoji_replace_prompt_template.add_context("description", new_emoji.description or "无描述")
        emoji_replace_prompt = await prompt_manager.render_prompt(emoji_replace_prompt_template)

        # 替换决策只使用文字描述，由 planner 任务统一处理。
        replacement_client = LLMServiceClient(task_name="planner", request_type="emoji")
        decision_result = await replacement_client.generate_response(
            emoji_replace_prompt,
            session_id=session_id,
        )
        decision = decision_result.response
        logger.info(f"[决策] 结果: {decision}")

        # 解析决策结果；兼容旧 prompt 的“删除编号X”，实际动作只取消注册。
        skip_decisions = ("不取消注册", "不删除", "do not unregister", "do not delete", "解除しない", "削除しない")
        if any(skip_text in decision for skip_text in skip_decisions):
            logger.info("[决策] 不取消注册任何表情包")
            return False
        try:
            match = re.search(
                r"(?:取消注册|删除)编号(\d+)|(?:unregister|delete)\s+number\s+(\d+)|番号(\d+)を(?:解除|削除)",
                decision,
                re.IGNORECASE,
            )
        except Exception as e:
            logger.error(f"[决策] 解析决策结果时出错: {e}")
            return False
        if match:
            matched_number = next(group for group in match.groups() if group)
            emoji_index = int(matched_number) - 1  # 转换为0-based索引
            # 检查索引是否有效
            if 0 <= emoji_index < len(selected_emojis):
                emoji_to_unregister = selected_emojis[emoji_index]
                logger.info(f"[决策] 取消注册表情包: {emoji_to_unregister.description}")
                register_status = await asyncio.to_thread(
                    self.register_emoji_to_db, new_emoji, replace_hash=emoji_to_unregister.file_hash
                )
                if register_status == "registered":
                    from .semantic_match import schedule_emoji_index

                    new_emoji.image_bytes = None
                    self._cache_normalized_emotions(new_emoji)
                    updated = {
                        file_hash: item
                        for file_hash, item in self._emoji_by_hash.items()
                        if file_hash != emoji_to_unregister.file_hash
                    }
                    if new_emoji.file_hash:
                        updated[new_emoji.file_hash] = new_emoji
                    self._emoji_by_hash = updated
                    self._catalog_version += 1
                    if new_emoji.file_hash:
                        self._hash_publish_versions[new_emoji.file_hash] = self._catalog_version
                    schedule_emoji_index(new_emoji.file_hash)
                    logger.info(f"[register_emoji] 成功替换并注册新表情包: {new_emoji.description}")
                    return True
            else:
                logger.error(f"[决策] 无效的表情包编号: {emoji_index + 1}")
        else:
            logger.error("[决策] 未能解析取消注册编号")
        return False

    async def review_emoji_for_registration(self, target_emoji: MaiEmoji, *, session_id: str = "") -> bool:
        """注册前审核表情包内容，审核关闭时直接通过。"""
        if not global_config.emoji.content_filtration:
            return True
        if not config_manager.is_vlm_task_configured():
            logger.warning(f"[表情包审查] 已启用内容过滤但未配置 VLM 模型，拒绝注册: {target_emoji.file_name}")
            return False

        image_format = target_emoji.image_format
        image_bytes = target_emoji.image_bytes or await asyncio.to_thread(
            target_emoji.read_image_bytes, target_emoji.full_path
        )
        image_base64 = ImageUtils.image_bytes_to_base64(image_bytes)
        try:
            review_prompt_template = prompt_manager.get_prompt("emoji_content_filtration")
            review_prompt = await prompt_manager.render_prompt(review_prompt_template)
            filtration_result = await emoji_manager_vlm.generate_response_for_image(
                review_prompt,
                image_base64,
                image_format,
                session_id=session_id,
            )
            llm_response = filtration_result.response
        except Exception as e:
            logger.error(f"[表情包审查] 调用视觉模型审查表情包时出错: {e}")
            return False

        if "否" in llm_response:
            logger.warning(f"[表情包审查] 表情包内容不符合要求，拒绝注册: {target_emoji.file_name}")
            return False
        return True

    async def build_emoji_description(self, target_emoji: MaiEmoji, *, session_id: str = "") -> tuple[bool, MaiEmoji]:
        """
        构建表情包描述

        Args:
            target_emoji (MaiEmoji): 目标表情包对象
        Returns:
            return (Tuple[bool, MaiEmoji]): 返回是否成功构建描述，及表情包对象
        """
        if not config_manager.is_vlm_task_configured():
            logger.info(
                f"[构建描述] 未配置 VLM 模型，跳过表情包识别和打标签: {target_emoji.file_name}"
            )
            return False, target_emoji

        try:
            description = await self.analyze_emoji_image(target_emoji, "emoji_content_analysis", session_id=session_id)
        except Exception as e:
            logger.error(f"[构建描述] 调用视觉模型生成表情包描述时出错: {e}")
            return False, target_emoji

        if not description:
            logger.warning(f"[构建描述] 视觉模型返回空描述，跳过注册: {target_emoji.file_name}")
            return False, target_emoji

        normalized_description = str(description).strip()
        if not normalized_description:
            logger.warning(f"[构建描述] 视觉模型返回空标签，跳过注册: {target_emoji.file_name}")
            return False, target_emoji
        hook_result = await _get_runtime_manager().invoke_hook(
            "emoji.register.after_build_description",
            emoji=_serialize_emoji_for_hook(target_emoji),
            description=normalized_description,
            image_format=target_emoji.image_format,
        )
        if hook_result.aborted:
            logger.info(f"[构建描述] 表情包中止注册: {target_emoji.file_name} {HookAbortedError(hook_result)}")
            return False, target_emoji

        normalized_description = str(hook_result.kwargs.get("description", description) or "").strip()
        if not normalized_description:
            logger.warning(f"[构建描述] Hook 返回空描述，拒绝注册: {target_emoji.file_name}")
            return False, target_emoji

        normalized_emotions = _normalize_emoji_tag_text(normalized_description)
        if not normalized_emotions:
            logger.warning(f"[构建描述] Hook 返回标签为空，拒绝注册: {target_emoji.file_name}")
            return False, target_emoji

        target_emoji.description = ",".join(normalized_emotions)
        target_emoji.emotion = normalized_emotions
        self._cache_normalized_emotions(target_emoji)
        logger.info(f"理解表情包情绪: {target_emoji.description}")
        return True, target_emoji

    async def analyze_emoji_image(self, emoji: MaiEmoji, prompt_name: str, *, session_id: str = "") -> str:
        """为描述与分组标签共用静态图和 GIF 抽帧流程。"""
        if not emoji.file_hash or not emoji.image_format:
            await emoji.calculate_hash_format()
        image_format = emoji.image_format
        image_bytes = emoji.image_bytes or await asyncio.to_thread(emoji.read_image_bytes, emoji.full_path)
        return await self.analyze_emoji_bytes(image_bytes, image_format, prompt_name, session_id=session_id)

    async def analyze_emoji_bytes(
        self, image_bytes: bytes, image_format: str, prompt_name: str, *, session_id: str = "", model_name: Optional[str] = None,
    ) -> str:
        """使用同一视觉流程识别已保存或待上传的表情。"""
        if image_format == "gif":
            image_bytes = await asyncio.to_thread(ImageUtils.gif_2_static_image, image_bytes)
        template = prompt_manager.get_prompt(prompt_name)
        template.add_context("image_type", "GIF" if image_format == "gif" else "STATIC")
        prompt = await prompt_manager.render_prompt(template)
        image_base64 = await asyncio.to_thread(ImageUtils.image_bytes_to_base64, image_bytes)
        result = await emoji_manager_vlm.generate_response_for_image(
            prompt, image_base64, "jpg" if image_format == "gif" else image_format,
            options=LLMImageOptions(model_name=model_name), session_id=session_id,
        )
        return result.response

    def _mark_emoji_vlm_processed(self, target_emoji: MaiEmoji) -> None:
        """记录表情包已经过 VLM 处理，避免自动维护任务反复消耗识别额度。"""
        if not target_emoji.file_hash:
            return

        try:
            with get_db_session() as session:
                statement = select(Images).filter_by(
                    image_hash=target_emoji.file_hash,
                    image_type=ImageType.EMOJI,
                ).limit(1)
                image_record = session.exec(statement).first()
                if image_record is None:
                    image_record = target_emoji.to_db_instance()
                    image_record.is_registered = False
                    image_record.is_banned = False
                    image_record.query_count = 0
                    image_record.register_time = None
                    image_record.last_used_time = None

                image_record.full_path = serialize_stored_image_path(target_emoji.full_path)
                if target_emoji.description:
                    image_record.description = target_emoji.description
                image_record.mark_file_present()
                image_record.vlm_processed = True
                session.add(image_record)
        except Exception as exc:
            logger.error(f"[register_emoji] 标记表情包 VLM 处理状态失败: {exc}")

    async def run_emoji_maintenance_once(
        self,
        *,
        scan_new: Optional[bool] = None,
        check_integrity: bool = True,
        max_candidates: int = 1,
        raise_on_error: bool = False,
        is_periodic: bool = False,
    ) -> EmojiMaintenanceResult:
        """执行单轮表情包目录扫描、完整性校验与语义索引补算。"""
        from .semantic_match import backfill_emoji_index

        async with self._get_maintenance_lock():
            if is_periodic and global_config.emoji.check_interval <= 0:
                return EmojiMaintenanceResult(available_count=self._emoji_num)
            result = EmojiMaintenanceResult()
            await asyncio.to_thread(_ensure_directories)

            should_scan_new = bool(global_config.emoji.steal_emoji) if scan_new is None else scan_new
            if (
                should_scan_new
                and max_candidates > 0
                and (
                    self._emoji_num < global_config.emoji.max_reg_num
                    or (self._emoji_num >= global_config.emoji.max_reg_num and global_config.emoji.do_replace)
                )
            ):
                known_paths = await asyncio.to_thread(self._collect_maintenance_known_paths)
                logger.info("[emoji_maintenance] Scanning data/emoji for new emojis...")
                processed = 0
                for emoji_file, file_size in await asyncio.to_thread(self._list_maintenance_candidates, known_paths):
                    if processed >= max_candidates:
                        break
                    if not (
                        self._emoji_num < global_config.emoji.max_reg_num
                        or (self._emoji_num >= global_config.emoji.max_reg_num and global_config.emoji.do_replace)
                    ):
                        break
                    if not _is_collected_emoji_size_allowed(file_size):
                        logger.info(
                            f"[emoji_maintenance] Emoji file exceeds size limit "
                            f"{global_config.emoji.max_emoji_size_mb:g} MB, skipping: {emoji_file.name}"
                        )
                        continue
                    hook_result = await _get_runtime_manager().invoke_hook(
                        "emoji.maintenance.before_register",
                        file_name=emoji_file.name,
                        file_size=file_size,
                    )
                    if hook_result.aborted:
                        logger.info(f"插件跳过自动注册表情: {emoji_file.name} {HookAbortedError(hook_result)}")
                        continue
                    processed += 1
                    result.scanned_candidates += 1
                    try:
                        register_status = await self.register_emoji_by_filename(emoji_file)
                    except Exception as e:
                        logger.error(f"[emoji_maintenance] Failed to process {emoji_file.name}: {e}")
                        register_status = "failed"
                    if register_status == "registered":
                        result.registered_count += 1
                    elif register_status == "skipped":
                        result.skipped_count += 1
                        logger.debug(f"[emoji_maintenance] Emoji already registered, keep file: {emoji_file.name}")
                    else:
                        result.failed_count += 1
                        logger.debug(f"[emoji_maintenance] Emoji not registered, keep file: {emoji_file.name}")
                        if max_candidates == 1:
                            # 拒绝替换或处理失败也结束本轮，避免积压文件连续触发模型请求。
                            break

            if check_integrity:
                try:
                    logger.info("[完整性检查] 开始检查表情包文件和注册记录一致性...")
                    # 扫描在工作线程执行，若期间主循环发布/移除了表情，则重扫避免旧快照覆盖。
                    installed = False
                    for _attempt in range(3):
                        version_before = self._catalog_version
                        catalog, removed_count, _, _, _ = await asyncio.to_thread(self._scan_registered_emojis)
                        result.removed_count += removed_count
                        if self._catalog_version == version_before:
                            self._emoji_by_hash = catalog
                            self._catalog_version += 1
                            installed = True
                            break
                    if not installed:
                        reconciled_count = await self._reconcile_deleted_emojis_from_db()
                        message = "表情目录在扫描期间持续变更，本轮跳过覆盖内存目录，请稍后重试"
                        logger.warning(f"[完整性检查] {message}（已同步清理失效内存条目 {reconciled_count} 个）")
                        if raise_on_error:
                            raise RuntimeError(
                                f"{message}（已提交：新注册 {result.registered_count} 个，"
                                f"清理失效记录 {result.removed_count} 条）"
                            )
                    logger.info(
                        f"[完整性检查] 表情包完整性检查完成，删除数据库记录 {result.removed_count} 条，"
                        f"当前可发送表情包 {self._emoji_num} 个"
                    )
                except Exception as e:
                    logger.error(f"[emoji_maintenance] Maintenance task failed: {e}")
                    if raise_on_error:
                        if "已提交：" not in str(e):
                            raise RuntimeError(
                                f"{e}（已提交：新注册 {result.registered_count} 个，"
                                f"清理失效记录 {result.removed_count} 条）"
                            ) from e
                        raise

            result.available_count = self._emoji_num
            try:
                await backfill_emoji_index()
            except Exception:
                result.index_backfill_ok = False
                logger.exception("补算表情包向量索引失败")
            return result

    def _load_active_registered_hashes(self) -> Set[str]:
        """读取数据库中仍有效（已注册、未禁用且文件可用）的表情哈希集合。"""
        active_hashes: Set[str] = set()
        with get_db_session(auto_commit=False) as session:
            statement = select(Images.image_hash, Images.full_path).filter_by(
                image_type=ImageType.EMOJI,
                is_registered=True,
                is_banned=False,
                no_file_flag=False,
            )
            for file_hash, raw_path in session.exec(statement).all():
                if not file_hash:
                    continue
                try:
                    if _resolve_existing_emoji_path(raw_path) is not None:
                        active_hashes.add(str(file_hash))
                except Exception as exc:
                    logger.warning(f"[完整性检查] 跳过路径解析失败的表情记录 hash={file_hash}: {exc}")
        return active_hashes

    async def _reconcile_deleted_emojis_from_db(self) -> int:
        """重试耗尽时，仅移除数据库中已失效且未在核对期间被重新发布的内存条目。"""
        if not self._emoji_by_hash:
            return 0
        snapshot_items = dict(self._emoji_by_hash)
        snapshot_versions = {file_hash: self._hash_publish_versions.get(file_hash, 0) for file_hash in snapshot_items}
        active_hashes = await asyncio.to_thread(self._load_active_registered_hashes)
        stale_hashes = {
            file_hash
            for file_hash in snapshot_items
            if file_hash not in active_hashes
            and self._emoji_by_hash.get(file_hash) is snapshot_items[file_hash]
            and self._hash_publish_versions.get(file_hash, 0) == snapshot_versions[file_hash]
        }
        if not stale_hashes:
            return 0
        self._emoji_by_hash = {
            file_hash: item for file_hash, item in self._emoji_by_hash.items() if file_hash not in stale_hashes
        }
        self._catalog_version += 1
        for file_hash in stale_hashes:
            self._hash_publish_versions.pop(file_hash, None)
        return len(stale_hashes)

    async def periodic_emoji_maintenance(self) -> None:
        """Run emoji maintenance tasks periodically."""
        from .semantic_match import backfill_emoji_index

        self._maintenance_loop = asyncio.get_running_loop()
        try:
            try:
                await backfill_emoji_index()
            except Exception:
                logger.exception("启动时补算表情包向量索引失败")
            while True:
                interval_minutes = global_config.emoji.check_interval
                if interval_minutes <= 0:
                    await self._maintenance_wakeup_event.wait()
                    self._maintenance_wakeup_event.clear()
                    continue
                wait_seconds = max(interval_minutes * 60, 60)
                try:
                    await asyncio.wait_for(self._maintenance_wakeup_event.wait(), timeout=wait_seconds)
                    self._maintenance_wakeup_event.clear()
                    continue
                except asyncio.TimeoutError:
                    self._maintenance_wakeup_event.clear()

                await self.run_emoji_maintenance_once(max_candidates=1, is_periodic=True)
        finally:
            if self._maintenance_loop is asyncio.get_running_loop():
                self._maintenance_loop = None

    def _collect_maintenance_known_paths(self) -> set[Path]:
        return _known_emoji_paths()

    def _list_maintenance_candidates(self, known_paths: set[Path]) -> list[tuple[Path, int]]:
        # .tmp 由缓存流程管理，可能尚未完成写入或格式识别。
        candidates: list[tuple[Path, int]] = []
        if not EMOJI_DIR.exists():
            return candidates
        for emoji_file in EMOJI_DIR.iterdir():
            if emoji_file.suffix.lower() == ".tmp" or not emoji_file.is_file():
                continue
            resolved_file = emoji_file.absolute().resolve()
            if resolved_file in known_paths:
                continue
            candidates.append((emoji_file, emoji_file.stat().st_size))
        return candidates

    def _prepare_registration_emoji(self, filename: Path | str) -> Optional[MaiEmoji]:
        file_full_path = Path(filename).absolute().resolve()
        if not file_full_path.exists():
            logger.error(f"[register_emoji] Emoji file does not exist: {file_full_path}")
            return None
        try:
            return MaiEmoji(full_path=file_full_path)
        except Exception as exc:
            logger.error(f"[register_emoji] Failed to create emoji object: {exc}")
            return None

    def _load_registration_record(self, file_hash: str) -> Optional[Images]:
        try:
            with get_db_session(auto_commit=False) as session:
                statement = select(Images).filter_by(image_hash=file_hash, image_type=ImageType.EMOJI).limit(1)
                record = session.exec(statement).first()
                if record is not None:
                    session.expunge(record)
                return record
        except Exception as exc:
            logger.error(f"[register_emoji] Failed to query database: {exc}")
            raise

    async def register_emoji_by_filename(self, filename: Path | str) -> EmojiRegisterStatus:
        """Register an emoji file from ``data/emoji`` without moving or deleting it."""
        target_emoji = await asyncio.to_thread(self._prepare_registration_emoji, filename)
        if target_emoji is None:
            return "failed"

        try:
            await target_emoji.calculate_hash_format()
        except Exception as exc:
            logger.error(f"[register_emoji] Failed to calculate hash and format: {target_emoji.full_path}: {exc}")
            return "failed"
        file_full_path = target_emoji.full_path

        try:
            existing_record = await asyncio.to_thread(self._load_registration_record, target_emoji.file_hash)
        except Exception:
            return "failed"

        if existing_record is not None:
            if existing_record.is_banned:
                logger.info(f"[register_emoji] Emoji is banned, skipping: {target_emoji.file_name}")
                return "skipped"

            if existing_record.is_registered and _is_available_emoji_record(existing_record):
                logger.info(f"[register_emoji] Emoji already registered, skipping: {target_emoji.file_name}")
                return "skipped"

            cached_description = str(existing_record.description or "").strip()
            if cached_description:
                normalized_emotions = _normalize_emoji_tag_text(cached_description)
                target_emoji.description = ",".join(normalized_emotions)
                target_emoji.emotion = normalized_emotions
                self._cache_normalized_emotions(target_emoji)
                target_emoji.query_count = existing_record.query_count
                target_emoji.last_used_time = existing_record.last_used_time
                target_emoji.register_time = existing_record.register_time

        if existing_emoji := self.get_emoji_by_hash(target_emoji.file_hash):
            logger.info(f"[register_emoji] Emoji already loaded in memory, skipping: {existing_emoji.file_name}")
            return "skipped"

        if not target_emoji.description:
            desc_success, target_emoji = await self.build_emoji_description(target_emoji)
            await asyncio.to_thread(self._mark_emoji_vlm_processed, target_emoji)
            if not desc_success:
                logger.error(f"[register_emoji] Failed to build emoji description: {file_full_path}")
                return "failed"

        if not await self.review_emoji_for_registration(target_emoji):
            await asyncio.to_thread(self._mark_emoji_vlm_processed, target_emoji)
            logger.error(f"[register_emoji] Emoji did not pass content review: {file_full_path}")
            return "failed"

        if self._emoji_num >= global_config.emoji.max_reg_num and global_config.emoji.do_replace:
            # 已有描述的候选也需要记录处理状态，避免拒绝替换后被维护任务反复选中。
            await asyncio.to_thread(self._mark_emoji_vlm_processed, target_emoji)
            logger.warning(
                f"[register_emoji] Emoji limit {global_config.emoji.max_reg_num} reached, trying replacement"
            )
            replaced = await self.replace_an_emoji_by_llm(target_emoji)
            if not replaced:
                logger.error("[register_emoji] Failed to replace existing emoji")
                return "failed"
            return "registered"

        register_status = await asyncio.to_thread(self.register_emoji_to_db, target_emoji)
        if register_status == "registered":
            from .semantic_match import schedule_emoji_index

            self.publish_registered_emoji(target_emoji)
            schedule_emoji_index(target_emoji.file_hash)
            logger.info(f"[register_emoji] Registered new emoji: {target_emoji.file_name}")
        elif register_status == "failed":
            logger.error(f"[register_emoji] Failed to register emoji in database: {file_full_path}")
        else:
            logger.info(f"[register_emoji] Emoji already registered, skipping: {target_emoji.file_name}")
        return register_status

    def _calculate_emotion_similarity_list(self, text_emotion: str) -> list[tuple[MaiEmoji, float]]:
        """
        计算文本情感标签与所有表情包情感标签的相似度列表

        Args:
            text_emotion (str): 文本的情感标签
        Returns:
        return (List[Tuple[MaiEmoji, float]]): 返回表情包对象及其相似度的列表
        """
        normalized_text_emotion = str(text_emotion or "").strip().lower()
        if not normalized_text_emotion:
            return []

        similarity_list: list[tuple[MaiEmoji, float]] = []
        for emoji in self.emojis:
            candidate_emotions = emoji.normalized_emotions
            if not candidate_emotions:
                continue

            emotion_similarities = [
                1 - Levenshtein.distance(normalized_text_emotion, emotion) / max(
                    len(normalized_text_emotion),
                    len(emotion),
                )
                for emotion in candidate_emotions
                if emotion
            ]
            if not emotion_similarities:
                continue
            # 计算该表情包与输入标签的最接近匹配度
            similarity_list.append((emoji, max(emotion_similarities)))
        return similarity_list


emoji_manager = EmojiManager()
