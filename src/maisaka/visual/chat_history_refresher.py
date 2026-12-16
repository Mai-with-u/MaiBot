"""Maisaka 聊天历史视觉占位刷新器。"""

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from sqlmodel import col, select

import asyncio
import time
import weakref

from src.chat.message_receive.message import SessionMessage
from src.common.data_models.message_component_data_model import EmojiComponent, ForwardNodeComponent, ImageComponent
from src.common.database.database import get_db_session
from src.common.database.database_model import Images, ImageType
from src.common.logger import get_logger
from src.config.config import config_manager

from src.maisaka.context.message_adapter import build_visible_text_from_sequence
from src.maisaka.context.messages import ContentContextMessage, InternalContextMessage, LLMContextMessage, SessionBackedMessage

logger = get_logger("maisaka_chat_history_visual_refresher")

BuildHistoryMessage = Callable[[SessionMessage, str], Optional[LLMContextMessage]]
BuildVisibleText = Callable[[SessionMessage, str], str]

_PLANNER_PENDING_IMAGE_HASHES: set[str] = set()
MONITOR_IMAGE_REFRESH_TTL_SECONDS = 600
_image_recognition_waiters: list[asyncio.Event] = []


@dataclass(slots=True)
class _ImageRecordView:
    description: str
    vlm_processed: bool
    no_file_flag: bool


@dataclass(slots=True)
class _MonitorImageRefreshEntry:
    runtime_ref: weakref.ReferenceType[Any]
    message_ref: Optional[weakref.ReferenceType[Any]]
    message_id: str
    session_id: str
    created_at: float


_MONITOR_PENDING_IMAGE_REFRESHERS: dict[str, list[_MonitorImageRefreshEntry]] = {}


async def refresh_chat_history_visual_placeholders(
    *,
    chat_history: list[LLMContextMessage],
    build_history_message: BuildHistoryMessage,
    build_visible_text: BuildVisibleText,
) -> int:
    """在进入新一轮规划前，尝试用已完成的识图结果刷新历史占位。"""

    # 多条历史可能共享原消息或同一张图。工作线程只接收哈希，组件在主循环中更新。
    images: List[ImageComponent] = []
    emojis: List[EmojiComponent] = []
    for message in chat_history:
        if isinstance(message, (InternalContextMessage, SessionBackedMessage)):
            _collect_visual_components(message.media_sequence.components, images, emojis)
    image_hashes = [image.binary_hash for image in images if image.binary_hash and _should_refresh_image_component(image)]
    emoji_hashes = [emoji.binary_hash for emoji in emojis if emoji.binary_hash and _should_refresh_emoji_component(emoji)]
    image_records = {}
    emoji_records = {}
    if image_hashes:
        image_records = await asyncio.to_thread(_load_image_record_views, image_hashes, ImageType.IMAGE)
    if emoji_hashes:
        emoji_records = await asyncio.to_thread(_load_image_record_views, emoji_hashes, ImageType.EMOJI)

    refreshed_count = 0
    for index, history_message in enumerate(chat_history):
        if not isinstance(history_message, (InternalContextMessage, SessionBackedMessage)):
            continue

        visual_components_updated = _apply_visual_descriptions(
            history_message.media_sequence.components, image_records, emoji_records
        )
        if isinstance(history_message, InternalContextMessage):
            if not visual_components_updated:
                continue

            history_message.visible_text = build_visible_text_from_sequence(history_message.raw_message).strip()
            refreshed_count += 1
            continue

        original_message = history_message.original_message
        if visual_components_updated:
            await original_message.process(
                enable_heavy_media_analysis=False,
                enable_voice_transcription=False,
            )

        refreshed_visible_text = build_visible_text(original_message, history_message.source_kind)
        if not visual_components_updated and refreshed_visible_text == history_message.visible_text:
            continue

        rebuilt_history_message = build_history_message(original_message, history_message.source_kind)
        if rebuilt_history_message is None:
            continue
        if isinstance(rebuilt_history_message, SessionBackedMessage):
            rebuilt_history_message.context_item_id = history_message.context_item_id

        chat_history[index] = rebuilt_history_message
        refreshed_count += 1

    return refreshed_count


async def refresh_and_wait_visual_placeholders(
    *,
    get_history: Callable[[], list[LLMContextMessage]],
    refresh_once: Callable[[], Awaitable[int]],
    wait_seconds: float,
    is_closed: Callable[[], bool] = lambda: False,
    on_wait_start: Optional[Callable[[], None]] = None,
) -> int:
    """刷新历史视觉占位，并在存在待完成识图时按预算等待唤醒。"""

    refreshed_count = await refresh_once()
    if wait_seconds <= 0:
        return refreshed_count

    wake_event = asyncio.Event()
    subscribe_image_recognition_wake(wake_event)
    deadline = time.monotonic() + wait_seconds
    waited = False
    try:
        while not is_closed():
            remaining_seconds = deadline - time.monotonic()
            if remaining_seconds <= 0:
                break
            wake_event.clear()
            if not await asyncio.to_thread(has_pending_image_recognition, get_history()):
                break
            if not waited:
                waited = True
                if on_wait_start is not None:
                    on_wait_start()
            try:
                await asyncio.wait_for(wake_event.wait(), timeout=remaining_seconds)
            except TimeoutError:
                break
            refreshed_count += await refresh_once()
    finally:
        unsubscribe_image_recognition_wake(wake_event)

    if waited:
        refreshed_count += await refresh_once()
    return refreshed_count


def subscribe_image_recognition_wake(event: asyncio.Event) -> None:
    """登记一次识图完成唤醒；完成回调会 set 全部等待者。"""

    _image_recognition_waiters.append(event)


def unsubscribe_image_recognition_wake(event: asyncio.Event) -> None:
    if event in _image_recognition_waiters:
        _image_recognition_waiters.remove(event)


def _signal_image_recognition_waiters() -> None:
    for event in _image_recognition_waiters:
        event.set()


def has_pending_image_recognition(chat_history: list[LLMContextMessage]) -> bool:
    """判断历史中是否仍有可等待的图片识别任务。"""

    if not config_manager.is_vlm_task_configured():
        return False

    image_components = _collect_history_image_components(chat_history)
    if not image_components:
        return False
    records = _load_image_record_views(
        [component.binary_hash for component in image_components],
        ImageType.IMAGE,
    )
    return any(
        _should_refresh_image_component(component) and _image_is_pending(component, records.get(component.binary_hash))
        for component in image_components
    )


def log_pending_image_recognition_before_text_planner(
    chat_history: list[LLMContextMessage],
    *,
    log_prefix: str = "",
) -> int:
    """记录非多模态 planner 开始前仍在等待识别的图片数量。"""

    if not config_manager.is_vlm_task_configured():
        return 0

    image_components = [
        component
        for component in _collect_history_image_components(chat_history)
        if _should_refresh_image_component(component) and component.binary_hash
    ]
    records = _load_image_record_views(
        [component.binary_hash for component in image_components],
        ImageType.IMAGE,
    )
    pending_image_hashes = {
        component.binary_hash
        for component in image_components
        if _image_is_pending(component, records.get(component.binary_hash))
    }
    for stale_hash in [h for h in _PLANNER_PENDING_IMAGE_HASHES if not _is_active_image_recognition(h)]:
        _PLANNER_PENDING_IMAGE_HASHES.discard(stale_hash)

    pending_count = len(pending_image_hashes)
    if pending_count <= 0:
        return 0

    _PLANNER_PENDING_IMAGE_HASHES.update(pending_image_hashes)
    logger.info(f"{log_prefix} 非多模态 planner 开始前仍有 {pending_count} 张图片正在等待识别")
    return pending_count


def log_tracked_image_recognition_completed(image_hash: str) -> None:
    """当 planner 已遇到的待识别图片完成识别时记录一次日志。"""

    if not image_hash:
        return

    if image_hash in _PLANNER_PENDING_IMAGE_HASHES:
        _PLANNER_PENDING_IMAGE_HASHES.remove(image_hash)
        logger.info(f"非多模态 planner 等待中的图片已完成识别，image_hash={image_hash}")

    now = time.monotonic()
    entries = _MONITOR_PENDING_IMAGE_REFRESHERS.pop(image_hash, [])
    for entry in entries:
        if not _refresh_entry_alive(entry, now):
            continue
        runtime = entry.runtime_ref()
        if runtime is None:
            continue
        message = entry.message_ref() if entry.message_ref is not None else None
        if message is None:
            message = runtime.find_source_message_by_id(entry.message_id)
        if message is None:
            continue
        try:
            runtime.refresh_monitor_image_placeholder(message, image_hash)
        except Exception:
            logger.exception(f"通知 MaiSaka 监控图片占位刷新失败，image_hash={image_hash} message_id={entry.message_id}")
    _signal_image_recognition_waiters()


def register_monitor_image_placeholder_refresh(
    image_hash: str | Sequence[str],
    runtime: object,
    message_id: str,
    *,
    session_id: str,
    message: object | None = None,
) -> None:
    """登记图片识别完成后要刷新的运行时；未配置 VLM 时不注册。"""

    if not image_hash or runtime is None or not str(message_id or "").strip() or not session_id:
        return
    if not config_manager.is_vlm_task_configured():
        return
    _prune_monitor_image_refreshers()
    message_ref: Optional[weakref.ReferenceType[Any]] = None
    if message is not None:
        try:
            message_ref = weakref.ref(message)
        except TypeError:
            message_ref = None
    entry = _MonitorImageRefreshEntry(
        runtime_ref=weakref.ref(runtime),
        message_ref=message_ref,
        message_id=str(message_id),
        session_id=session_id,
        created_at=time.monotonic(),
    )
    hashes = [image_hash] if isinstance(image_hash, str) else image_hash
    for pending_hash in dict.fromkeys(hashes):
        entries = _MONITOR_PENDING_IMAGE_REFRESHERS.setdefault(pending_hash, [])
        if not any(item.runtime_ref() is runtime and item.message_id == entry.message_id for item in entries):
            entries.append(entry)


def unregister_monitor_image_refreshes(session_id: str) -> None:
    """注销一个会话登记的全部图片刷新条目。"""

    normalized_session_id = str(session_id or "").strip()
    if not normalized_session_id:
        return
    now = time.monotonic()
    stale_hashes: list[str] = []
    for image_hash, entries in _MONITOR_PENDING_IMAGE_REFRESHERS.items():
        kept = [
            entry
            for entry in entries
            if entry.session_id != normalized_session_id and _refresh_entry_alive(entry, now)
        ]
        if kept:
            _MONITOR_PENDING_IMAGE_REFRESHERS[image_hash] = kept
        else:
            stale_hashes.append(image_hash)
    for image_hash in stale_hashes:
        del _MONITOR_PENDING_IMAGE_REFRESHERS[image_hash]


def _refresh_entry_alive(entry: _MonitorImageRefreshEntry, now: float) -> bool:
    if now - entry.created_at > MONITOR_IMAGE_REFRESH_TTL_SECONDS:
        return False
    return entry.runtime_ref() is not None


def _prune_monitor_image_refreshers() -> None:
    now = time.monotonic()
    stale_hashes: list[str] = []
    for image_hash, entries in _MONITOR_PENDING_IMAGE_REFRESHERS.items():
        kept = [entry for entry in entries if _refresh_entry_alive(entry, now)]
        if kept:
            _MONITOR_PENDING_IMAGE_REFRESHERS[image_hash] = kept
        else:
            stale_hashes.append(image_hash)
    for image_hash in stale_hashes:
        del _MONITOR_PENDING_IMAGE_REFRESHERS[image_hash]


def _collect_history_image_components(chat_history: list[LLMContextMessage]) -> list[ImageComponent]:
    image_components: list[ImageComponent] = []
    for history_message in chat_history:
        if not isinstance(history_message, ContentContextMessage):
            continue
        _collect_visual_components(history_message.media_sequence.components, image_components, None)
    return image_components


def _collect_visual_components(
    components: Sequence[object],
    image_components: Optional[list[ImageComponent]],
    emoji_components: Optional[list[EmojiComponent]],
) -> None:
    for component in components:
        if isinstance(component, ImageComponent):
            if image_components is not None:
                image_components.append(component)
            continue
        if isinstance(component, EmojiComponent):
            if emoji_components is not None:
                emoji_components.append(component)
            continue
        if not isinstance(component, ForwardNodeComponent):
            continue
        for forward_component in component.forward_components:
            _collect_visual_components(forward_component.content, image_components, emoji_components)


def _is_active_image_recognition(image_hash: str) -> bool:
    from src.chat.image_system.image_manager import image_manager

    return image_manager.is_description_task_active(image_hash)


def _image_is_pending(component: ImageComponent, view: Optional[_ImageRecordView]) -> bool:
    if not component.binary_hash:
        return False
    if _cached_description(view, require_processed=True):
        return False
    if not _is_active_image_recognition(component.binary_hash):
        return False
    return (view is not None and not view.no_file_flag and not view.vlm_processed) or bool(component.binary_data) or True


def _cached_description(view: Optional[_ImageRecordView], *, require_processed: bool) -> str:
    if view is None or view.no_file_flag or not view.description:
        return ""
    if require_processed and not view.vlm_processed:
        return ""
    return view.description


def _load_image_record_views(hashes: List[str], image_type: ImageType) -> Dict[str, _ImageRecordView]:
    unique_hashes = list(dict.fromkeys(image_hash for image_hash in hashes if image_hash))
    if not unique_hashes:
        return {}
    views: Dict[str, _ImageRecordView] = {}
    with get_db_session(auto_commit=False) as session:
        for start in range(0, len(unique_hashes), 500):
            statement = select(Images.image_hash, Images.description, Images.vlm_processed, Images.no_file_flag).where(
                col(Images.image_hash).in_(unique_hashes[start : start + 500]),
                Images.image_type == image_type,
            )
            for image_hash, description, processed, no_file in session.exec(statement):
                views.setdefault(image_hash, _ImageRecordView(description.strip(), processed, no_file))
    return views


async def refresh_monitor_image_description(components: Sequence[object], image_hash: str) -> bool:
    """工作线程只读取本次完成的识别结果，在事件循环中更新消息组件。"""

    records = await asyncio.to_thread(_load_image_record_views, [image_hash], ImageType.IMAGE)
    if not _cached_description(records.get(image_hash), require_processed=True):
        return False
    # 历史刷新可能已经写回同一组件，监控面板仍需收到更新事件。
    _apply_visual_descriptions(components, records, {})
    return True


def _apply_visual_descriptions(
    components: Sequence[object],
    image_records: dict[str, _ImageRecordView],
    emoji_records: dict[str, _ImageRecordView],
) -> bool:
    """用缓存中的描述更新尚未补全文本的图片与表情组件。"""

    if not image_records and not emoji_records:
        return False
    refreshed = False
    for component in components:
        if isinstance(component, ImageComponent):
            if _should_refresh_image_component(component):
                image_description = _cached_description(
                    image_records.get(component.binary_hash),
                    require_processed=True,
                )
                if image_description:
                    component.content = f"[图片：{image_description}]"
                    refreshed = True
            continue

        if isinstance(component, EmojiComponent):
            if _should_refresh_emoji_component(component):
                emoji_description = _cached_description(emoji_records.get(component.binary_hash), require_processed=False)
                if emoji_description:
                    component.content = f"[表情包: {emoji_description}]"
                    refreshed = True
            continue

        if not isinstance(component, ForwardNodeComponent):
            continue

        for forward_component in component.forward_components:
            if _apply_visual_descriptions(forward_component.content, image_records, emoji_records):
                refreshed = True

    return refreshed


def collect_image_components(components: Sequence[object]) -> list[ImageComponent]:
    """递归收集消息序列中的所有图片组件。"""

    images: list[ImageComponent] = []
    _collect_visual_components(components, images, None)
    return images


def schedule_background_image_recognition(
    components: Sequence[object],
    *,
    log_prefix: str,
    source_label: str,
) -> None:
    """为消息序列中包含二进制数据的图片调度后台识图，不阻塞主链路。"""

    readable_images = [image for image in collect_image_components(components) if image.binary_data]
    if not readable_images:
        return

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.debug(f"{log_prefix} 当前无运行中的事件循环，跳过后台识图调度: {source_label}")
        return

    from src.chat.image_system.image_manager import image_manager

    tracked_hashes = [image.binary_hash for image in readable_images if image.binary_hash]
    for image_hash in tracked_hashes:
        image_manager.mark_recognition_active(image_hash)
    try:
        loop.create_task(
            _recognize_background_images(
                readable_images,
                tracked_hashes=tracked_hashes,
                log_prefix=log_prefix,
                source_label=source_label,
            )
        )
    except Exception:
        for image_hash in tracked_hashes:
            image_manager.unmark_recognition_active(image_hash)
        raise


async def _recognize_background_images(
    images: list[ImageComponent],
    *,
    tracked_hashes: Sequence[str] = (),
    log_prefix: str,
    source_label: str,
) -> None:
    """后台触发图片描述构建。"""

    from src.chat.image_system.image_manager import image_manager

    try:
        for image in images:
            try:
                await image_manager.get_image_description(
                    image_hash=image.binary_hash,
                    image_bytes=image.binary_data,
                    wait_for_build=False,
                )
            except Exception as exc:
                logger.debug(
                    f"{log_prefix} 调度图片识别失败: {source_label} image_hash={image.binary_hash} error={exc}"
                )
    finally:
        for image_hash in tracked_hashes:
            image_manager.unmark_recognition_active(image_hash)
            if not image_manager.is_description_task_active(image_hash):
                log_tracked_image_recognition_completed(image_hash)


def _should_refresh_image_component(component: ImageComponent) -> bool:
    """判断图片组件当前是否仍处于待补全文本的占位状态。"""

    normalized_content = component.content.strip()
    return not normalized_content or normalized_content == "[图片，识别中.....]"


def _should_refresh_emoji_component(component: EmojiComponent) -> bool:
    """判断表情组件当前是否仍处于待补全文本的占位状态。"""

    normalized_content = component.content.strip()
    return not normalized_content or normalized_content == "[表情包]"
