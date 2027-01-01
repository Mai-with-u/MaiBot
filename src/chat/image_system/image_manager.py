from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set

import asyncio
import base64
import hashlib
import weakref

from sqlalchemy import update
from sqlmodel import col, select

from src.common.data_models.image_data_model import MaiImage
from src.common.database.database import get_db_session
from src.common.database.database_model import Images, ImageType
from src.common.logger import get_logger
from src.common.paths import get_instance_root
from src.common.utils.image_path import resolve_stored_image_path, serialize_stored_image_path
from src.config.config import config_manager, global_config
from src.config.image_memory import is_image_memory_enabled
from src.prompt.prompt_manager import prompt_manager
from src.services.llm_service import LLMServiceClient

PROJECT_ROOT = get_instance_root()
DATA_DIR = PROJECT_ROOT / "data"
IMAGE_DIR = DATA_DIR / "images"

logger = get_logger("image")


def _ensure_image_dir_exists() -> None:
    """确保图片缓存目录存在。"""
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)


vlm = LLMServiceClient(task_name="vlm", request_type="image")


class ImageDescriptionNotConfiguredError(ValueError):
    """没有配置可生成图片描述的模型。"""


class _DynamicConcurrencyGate:
    """支持运行时读取最新并发上限的异步并发门控。"""

    def __init__(self, limit_getter: Callable[[], int]) -> None:
        self._limit_getter = limit_getter
        self._active = 0
        self._condition: Optional[asyncio.Condition] = None
        self._condition_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_condition(self) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        if self._condition is None or self._condition_loop is not loop:
            self._condition = asyncio.Condition()
            self._condition_loop = loop
        return self._condition

    def _current_limit(self) -> int:
        return max(1, int(self._limit_getter()))

    async def __aenter__(self) -> None:
        condition = self._get_condition()
        async with condition:
            while self._active >= self._current_limit():
                await condition.wait()
            self._active += 1

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        condition = self._get_condition()
        async with condition:
            self._active -= 1
            condition.notify_all()


class ImageManager:
    """图片描述管理器。"""

    def __init__(self) -> None:
        """初始化图片管理器。"""
        _ensure_image_dir_exists()
        self._pending_description_tasks: Dict[str, asyncio.Task[str]] = {}
        self._description_sync_tasks: Set[asyncio.Task[None]] = set()
        self._vlm_semaphore = _DynamicConcurrencyGate(lambda: global_config.visual.vlm_max_concurrency)
        self._save_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()

        logger.info("图片管理器初始化完成")

    async def shutdown(self) -> None:
        """等待描述构建及其派生的记忆同步任务完成。"""
        builds = list(self._pending_description_tasks.values())
        if builds:
            await asyncio.gather(*builds, return_exceptions=True)
        # 构建完成回调会创建同步任务；先让这些回调完成注册。
        await asyncio.sleep(0)
        if self._description_sync_tasks:
            await asyncio.gather(*list(self._description_sync_tasks))

    def _get_image_record(self, image_hash: str) -> Optional[Images]:
        """根据哈希获取图片记录。"""
        with get_db_session() as session:
            statement = select(Images).filter_by(image_hash=image_hash, image_type=ImageType.IMAGE).limit(1)
            record = session.exec(statement).first()
            if record is not None:
                # 返回会话外使用的只读记录，避免在会话关闭后触发属性刷新。
                session.expunge(record)
            return record

    def get_cached_image_description(self, image_hash: str) -> str:
        """读取已完成的 VLM 描述，不触发新的模型调用。"""

        record = self._get_image_record(str(image_hash or "").strip())
        if record is None or not record.vlm_processed:
            return ""
        return str(record.description or "").strip()

    def _normalize_image_registration_fields(self, record: Images) -> bool:
        """Normalize accidental emoji registration fields on image records."""
        if record.image_type != ImageType.IMAGE:
            return False
        if not record.is_registered and record.register_time is None:
            return False

        record.is_registered = False
        record.register_time = None
        return True

    async def get_image_description(
        self,
        *,
        image_hash: Optional[str] = None,
        image_bytes: Optional[bytes] = None,
        wait_for_build: bool = True,
    ) -> str:
        """
        获取图片描述的封装方法

        提供图片字节时先确保文件已保存，再复用数据库中的描述。

        如果不存在，则**保存图片**并**生成描述**后返回

        Args:
            image_hash (Optional[str]): 未提供字节时，用该哈希查询已有描述
            image_bytes (Optional[bytes]): 图片字节。提供时先保存，并复用保存结果里的哈希与描述
            wait_for_build (bool): 未命中缓存时是否同步等待描述构建完成
        Returns:
            return (str): 图片描述，如果发生错误或无法生成描述则返回空字符串
        Raises:
            ValueError: 如果未提供有效的图片哈希值或图片字节数据
            Exception: 在查询数据库、保存图片或生成描述过程中发生的其他异常
        """
        if image_bytes:
            # 描述可以比缓存文件保留更久，命中描述不能跳过文件恢复。
            # 保存失败必须上抛，调用方才能保留原始字节，避免误认为图片已持久化。
            saved_image = await self.ensure_image_saved(image_bytes)
            hash_str = saved_image.file_hash
            if saved_image.vlm_processed and saved_image.description:
                return saved_image.description
        elif image_hash:
            try:
                record = await asyncio.to_thread(self._get_image_record, image_hash)
            except Exception as e:
                logger.error(f"查询图片描述时发生错误: {e}")
                return ""
            if record is None:
                logger.warning("图片哈希值未找到，且未提供图片字节数据，返回无描述")
                return ""
            if record.vlm_processed and record.description:
                return record.description
            return ""
        else:
            raise ValueError("必须提供图片哈希值或图片字节数据")

        if not config_manager.is_vlm_task_configured():
            logger.info("未配置 VLM 模型，跳过图片识别")
            return ""
        if not wait_for_build:
            self._schedule_description_build(hash_str, saved_image.full_path)
            return ""
        logger.info(f"图片描述未找到，哈希值: {hash_str}，准备生成新描述")
        if image_bytes is None:
            raise ValueError("图片字节缺失")
        try:
            image = await self.build_image_description(image_bytes, saved_image=saved_image)
            return image.description
        except Exception as e:
            logger.error(f"生成图片描述时发生错误: {e}")
            return ""

    def _schedule_description_build(self, image_hash: str, file_path: Path) -> None:
        """调度图片描述后台构建任务。

        Args:
            image_hash: 图片哈希值。
            file_path: 已落盘的图片路径。后台任务拿到 VLM 槽位后才读盘。
        """
        if image_hash in self._pending_description_tasks:
            return

        task = asyncio.create_task(self._build_description_in_background(image_hash, file_path))
        self._pending_description_tasks[image_hash] = task
        task.add_done_callback(lambda finished_task: self._finalize_description_build(image_hash, finished_task))

    async def _build_description_in_background(self, image_hash: str, file_path: Path) -> str:
        """在后台构建并缓存图片描述。

        Args:
            image_hash: 图片哈希值。
            file_path: 已落盘的图片路径。

        Returns:
            str: 构建完成后的图片描述；未生成或失败时返回空字符串。
        """
        try:
            logger.debug(f"图片描述后台构建已开始，哈希值: {image_hash}")
            saved_image = await asyncio.to_thread(self.get_image_from_db, image_hash)
            if saved_image is None:
                saved_image = MaiImage(full_path=file_path)
                saved_image.file_hash = image_hash
                saved_image._restore_image_format_from_path()
            async with self._vlm_semaphore:
                image_bytes = await asyncio.to_thread(file_path.read_bytes)
                built_image = await self.build_image_description(
                    image_bytes, saved_image=saved_image, semaphore_held=True,
                )
            logger.debug(f"图片描述后台构建完成，哈希值: {image_hash}")
            return str(built_image.description or "").strip()
        except Exception as exc:
            logger.warning(f"图片描述后台构建失败，哈希值: {image_hash}，错误: {exc}")
            return ""

    def _finalize_description_build(self, image_hash: str, task: asyncio.Task[str]) -> None:
        """回收图片描述后台构建任务。

        Args:
            image_hash: 图片哈希值。
            task: 已完成的后台任务。
        """
        self._pending_description_tasks.pop(image_hash, None)
        try:
            description = task.result()
        except Exception as exc:
            logger.debug(f"图片描述后台任务结束时捕获异常，哈希值: {image_hash}，错误: {exc}")
            return

        async def sync_description_to_memory(desc: str) -> None:
            try:
                from src.services.memory_service import memory_service

                result = await memory_service.image_memory(
                    action="describe",
                    content_hash=image_hash,
                    text=f"[图片：{desc}]",
                )
                if not result.get("success"):
                    raise RuntimeError(str(result.get("error") or "图片描述同步失败"))
            except Exception as exc:
                logger.warning(f"同步图片描述到记忆失败，哈希值: {image_hash}，错误: {exc}")

        if description and is_image_memory_enabled():
            sync_task = asyncio.create_task(
                sync_description_to_memory(description), name=f"A_Memorix.image_description.{image_hash[:12]}"
            )
            self._description_sync_tasks.add(sync_task)
            sync_task.add_done_callback(self._description_sync_tasks.discard)

        try:
            from src.maisaka.visual.chat_history_refresher import log_tracked_image_recognition_completed

            log_tracked_image_recognition_completed(image_hash)
        except Exception as exc:
            logger.debug(f"通知 MaiSaka 图片识别完成状态失败，image_hash={image_hash}: {exc}")

    def get_image_from_db(self, image_hash: str) -> Optional[MaiImage]:
        """
        从数据库中根据图片哈希值获取图片记录

        """
        with get_db_session() as session:
            statement = select(Images).filter_by(image_hash=image_hash, image_type=ImageType.IMAGE).limit(1)
            if record := session.exec(statement).first():
                if record.no_file_flag:
                    logger.warning(f"数据库记录标记为文件不存在，哈希值: {image_hash}")
                    return None
                return MaiImage.from_db_instance(record)
            logger.info(f"未找到哈希值为 {image_hash} 的图片记录")
            return None

    def update_image_description(self, image: MaiImage) -> bool:
        """
        更新图片描述

        Args:
            image (MaiImage): 包含新描述的图片对象，必须包含有效的 file_hash 和 full_path
        Returns:
            return (bool): 更新成功返回 True，失败返回 False
        """
        try:
            with get_db_session() as session:
                statement = select(Images).filter_by(image_hash=image.file_hash, image_type=ImageType.IMAGE).limit(1)
                record = session.exec(statement).first()
                if not record:
                    logger.error(f"未找到哈希值为 {image.file_hash} 的图片记录，无法更新描述")
                    return False
                self._normalize_image_registration_fields(record)
                record.description = image.description
                record.last_used_time = datetime.now()
                record.vlm_processed = image.vlm_processed
                session.add(record)
                logger.info(f"理解图片: {image.description}")
        except Exception as e:
            logger.error(f"更新图片描述时发生错误: {e}")
            return False
        return True

    def _image_save_lock(self, hash_str: str) -> asyncio.Lock:
        save_lock = self._save_locks.get(hash_str)
        if save_lock is None:
            save_lock = asyncio.Lock()
            self._save_locks[hash_str] = save_lock
        return save_lock

    def _touch_existing_image(self, hash_str: str) -> Optional[MaiImage]:
        try:
            with get_db_session() as session:
                statement = select(Images).filter_by(image_hash=hash_str, image_type=ImageType.IMAGE).limit(1)
                record = session.exec(statement).first()
                if record is None:
                    return None
                self._normalize_image_registration_fields(record)
                record_path = resolve_stored_image_path(record.full_path)
                if record.no_file_flag or not record_path.is_file():
                    logger.info(f"图片记录存在但文件缺失，准备重新保存图片文件，哈希值: {hash_str}")
                    return None
                logger.info(f"图片已存在于数据库中，哈希值: {hash_str}")
                record.last_used_time = datetime.now()
                record.query_count += 1
                session.add(record)
                session.flush()
                return MaiImage.from_db_instance(record)
        except Exception as e:
            logger.error(f"查询图片记录时发生错误: {e}")
            raise

    async def ensure_image_saved(self, image_bytes: bytes) -> MaiImage:
        """先保存图片记录，确保后续可以按哈希回填图片内容。"""
        hash_str = await asyncio.to_thread(_sha256_hex, image_bytes)
        save_lock = self._image_save_lock(hash_str)
        async with save_lock:
            existing = await asyncio.to_thread(self._touch_existing_image, hash_str)
            if existing is not None:
                existing.image_bytes = b""
                return existing

            logger.debug(f"图片不存在或文件缺失，准备保存图片文件，哈希值: {hash_str}")
            tmp_file_path = IMAGE_DIR / f"{hash_str}.tmp"
            await asyncio.to_thread(tmp_file_path.write_bytes, image_bytes)
            mai_image = MaiImage(full_path=tmp_file_path, image_bytes=image_bytes)
            try:
                await mai_image.calculate_hash_format()
            except Exception:
                await asyncio.to_thread(tmp_file_path.unlink, missing_ok=True)
                raise
            if not await asyncio.to_thread(self._upsert_saved_image_record, mai_image):
                raise RuntimeError(f"保存图片记录到数据库失败: {hash_str}")
            mai_image.image_bytes = b""
            return mai_image

    def _upsert_saved_image_record(self, image: MaiImage) -> bool:
        """保存图片记录，或在文件被清理后恢复同 hash 记录的文件状态。"""
        try:
            with get_db_session() as session:
                statement = select(Images).filter_by(image_hash=image.file_hash, image_type=ImageType.IMAGE).limit(1)
                record = session.exec(statement).first()
                if record is None:
                    record = image.to_db_instance()
                    record.is_registered = False
                    record.register_time = None
                    record.query_count = 0
                else:
                    self._normalize_image_registration_fields(record)
                    image.description = record.description
                    image.vlm_processed = record.vlm_processed
                    record.full_path = serialize_stored_image_path(image.full_path)

                record.no_file_flag = False
                record.last_used_time = datetime.now()
                session.add(record)
                session.flush()
                logger.info(f"保存图片: ID: {record.id}，路径: {record.full_path}")
        except Exception as e:
            logger.error(f"保存图片记录到数据库时发生错误: {e}")
            return False
        return True

    async def build_image_description(
        self,
        image_bytes: bytes,
        *,
        saved_image: Optional[MaiImage] = None,
        semaphore_held: bool = False,
    ) -> MaiImage:
        """在图片已保存的前提下生成或补齐图片描述。"""
        mai_image = saved_image or await self.ensure_image_saved(image_bytes)
        if not mai_image.image_format:
            await mai_image.calculate_hash_format()
        if mai_image.vlm_processed and mai_image.description:
            return mai_image
        if not config_manager.is_vlm_task_configured():
            logger.info(f"未配置 VLM 模型，跳过图片识别: {mai_image.file_hash}")
            return mai_image

        if semaphore_held:
            desc = await self._describe_image_unlocked(image_bytes, mai_image.image_format)
        else:
            async with self._vlm_semaphore:
                desc = await self._describe_image_unlocked(image_bytes, mai_image.image_format)
        mai_image.description = desc
        mai_image.vlm_processed = True
        if not await asyncio.to_thread(self.update_image_description, mai_image):
            raise RuntimeError(f"更新图片描述失败: {mai_image.file_hash}")
        return mai_image

    def cleanup_legacy_image_registration_records(self) -> None:
        """Clean up legacy image records with mistaken registration fields."""
        try:
            with get_db_session() as session:
                result = session.exec(
                    update(Images)
                    .where(col(Images.image_type) == ImageType.IMAGE)
                    .where((col(Images.is_registered).is_(True)) | (col(Images.register_time).is_not(None)))
                    .values(is_registered=False, register_time=None)
                )
                fixed_counter = result.rowcount or 0
        except Exception as e:
            logger.error(f"Failed to clean image registration state: {e}")
            return

        if fixed_counter:
            logger.info(f"Cleaned mistaken registration state on {fixed_counter} image records")

    async def describe_image(self, image_bytes: bytes, image_format: str, *, prompt_suffix: str = "") -> str:
        """生成描述，不读取或写入聊天图片缓存。"""
        if not config_manager.is_vlm_task_configured():
            raise ImageDescriptionNotConfiguredError("未配置 VLM 图片识别模型")
        async with self._vlm_semaphore:
            return await self._describe_image_unlocked(image_bytes, image_format, prompt_suffix=prompt_suffix)

    async def _describe_image_unlocked(
        self, image_bytes: bytes, image_format: str, *, prompt_suffix: str = "",
    ) -> str:
        prompt_template = await asyncio.to_thread(prompt_manager.get_prompt, "image_description")
        prompt = await prompt_manager.render_prompt(prompt_template)
        image_base64 = (await asyncio.to_thread(base64.b64encode, image_bytes)).decode("utf-8")

        generation_result = await vlm.generate_response_for_image(
            prompt + prompt_suffix,
            image_base64,
            image_format,
        )
        description = generation_result.response
        if not description:
            logger.warning("VLM未能生成图片描述")
        return description or ""


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


image_manager = ImageManager()
