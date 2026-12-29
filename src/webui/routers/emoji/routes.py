"""表情包管理 API 路由"""

from datetime import datetime, timedelta
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Literal,
    Optional,
    Sequence,
    Set,
    Tuple,
    cast,
)

from fastapi import APIRouter, Form, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image
from pydantic import ValidationError
from sqlalchemy import case, event, func
from sqlmodel import Session, col, select

import asyncio
import hashlib
import os
import re

from src.common.data_models.image_data_model import MaiEmoji
from src.common.database.database import get_db_session
from src.common.database.database_model import Images, ImageType
from src.common.utils.image_path import StoredImagePathError, resolve_stored_image_path, serialize_stored_image_path
from src.common.utils.safe_image import open_safe_image
from src.config.config import config_manager, global_config

from .schemas import (
    BatchDeleteRequest,
    BatchDeleteResponse,
    DescriptionForm,
    EmojiDeleteResponse,
    EmojiDetailResponse,
    EmojiFile,
    EmojiFiles,
    EmojiListResponse,
    EmojiMaintenanceRefreshResponse,
    EmojiUpdateRequest,
    EmojiUpdateResponse,
    EmojiUploadResponse,
    EmotionForm,
    IsRegisteredForm,
    ThumbnailCacheStatsResponse,
    ThumbnailCleanupResponse,
    ThumbnailPreheatResponse,
    emoji_to_response,
)
from .support import (
    EMOJI_DIR,
    THUMBNAIL_CACHE_DIR,
    cleanup_orphaned_thumbnails,
    ensure_thumbnail_cache_dir,
    generate_thumbnail,
    get_thumbnail_cache_path,
    logger,
    schedule_thumbnail_generation,
)


if TYPE_CHECKING:
    from src.emoji_system.semantic_match import EmojiTags


def _index_emoji_after_commit(session: Session, emoji: Images) -> None:
    """只对已提交且可使用的表情计算描述向量。"""
    if not emoji.is_registered or emoji.is_banned or emoji.no_file_flag:
        return
    emoji_hash = emoji.image_hash

    def enqueue_index(_session: Session) -> None:
        from src.emoji_system.semantic_match import schedule_emoji_index

        schedule_emoji_index(emoji_hash)

    event.listen(session, "after_commit", enqueue_index, once=True)

router = APIRouter(prefix="/emoji", tags=["Emoji"])


def _normalize_emoji_description(description: str = "", emotion: str = "") -> str:
    """将上传参数中的描述或情绪标签归一化为可存储描述。

    Args:
        description: 用户输入的表情包描述。
        emotion: 用户输入的情绪标签。

    Returns:
        str: 归一化后的描述字符串。
    """
    normalized_description = str(description or "").strip()
    normalized_emotion = str(emotion or "").strip()
    if normalized_description:
        return normalized_description
    if not normalized_emotion:
        return ""

    tags = re.split(r"[,，、;；\s]+", normalized_emotion)
    return ",".join(item.strip() for item in tags if item.strip())


def _apply_emoji_status_filter(statement: Any, status: Optional[str]) -> Any:
    """按 WebUI 的统一表情包状态筛选数据库查询。"""
    if status is None:
        return statement

    description_text = func.trim(func.coalesce(col(Images.description), ""))
    if status == "locked":
        return statement.where(col(Images.is_locked).is_(True))
    if status == "discarded":
        return statement.where(col(Images.is_banned).is_(True))
    if status == "adopted":
        return statement.where(
            col(Images.is_registered).is_(True),
            col(Images.is_banned).is_(False),
        )
    if status == "known":
        return statement.where(
            col(Images.is_registered).is_(False),
            col(Images.is_banned).is_(False),
            description_text != "",
        )
    if status == "unknown":
        return statement.where(
            col(Images.is_registered).is_(False),
            col(Images.is_banned).is_(False),
            description_text == "",
        )

    raise HTTPException(status_code=400, detail="无效的表情包状态")


def _apply_emoji_format_filter(statement: Any, image_format: Optional[str]) -> Any:
    """按图片文件后缀筛选表情包。"""
    if not image_format:
        return statement

    normalized_format = image_format.strip().lower().lstrip(".")
    if not normalized_format:
        return statement
    if normalized_format == "unknown":
        return statement.where(~col(Images.full_path).contains("."))

    return statement.where(func.lower(col(Images.full_path)).like(f"%.{normalized_format}"))


def _save_uploaded_emoji_file(file_content: bytes, emoji_hash: str, image_format: str) -> str:
    """保存上传的表情包文件并返回数据库存储路径。"""
    os.makedirs(EMOJI_DIR, exist_ok=True)

    timestamp = int(datetime.now().timestamp())
    filename = f"emoji_{timestamp}_{emoji_hash[:8]}.{image_format}"
    full_path = os.path.join(EMOJI_DIR, filename)

    counter = 1
    while os.path.exists(full_path):
        filename = f"emoji_{timestamp}_{emoji_hash[:8]}_{counter}.{image_format}"
        full_path = os.path.join(EMOJI_DIR, filename)
        counter += 1

    with open(full_path, "wb") as output_file:
        _ = output_file.write(file_content)

    logger.info(f"表情包文件已保存: {full_path}")
    return serialize_stored_image_path(full_path)


def _delete_emoji_file(full_path: str) -> bool:
    """删除表情包本地文件，文件不存在时视为已删除。"""
    if not full_path:
        return True

    try:
        file_path = resolve_stored_image_path(full_path)
        if not file_path.exists():
            return True
        if not file_path.is_file():
            logger.warning(f"跳过删除非文件路径: {full_path}")
            return False
        file_path.unlink()
        logger.info(f"表情包文件已删除: {full_path}")
        return True
    except StoredImagePathError:
        logger.warning(f"跳过删除目录外表情包文件: {full_path}")
        return True
    except Exception as exc:
        logger.error(f"删除表情包文件失败: {full_path}, error={exc}")
        return False


def _resolve_existing_emoji_file_path(full_path: str) -> Optional[Path]:
    """解析表情包文件路径，目录外或文件不存在时返回 None。"""
    try:
        file_path = resolve_stored_image_path(full_path)
    except (OSError, RuntimeError, StoredImagePathError):
        return None
    return file_path if file_path.exists() else None


def _try_build_mai_emoji(record: Images) -> Optional[MaiEmoji]:
    """将有效且文件存在的已注册表情记录转换为运行时对象。"""
    if not record.is_registered or record.is_banned or record.no_file_flag:
        return None
    if _resolve_existing_emoji_file_path(record.full_path) is None:
        return None
    try:
        return MaiEmoji.from_db_instance(record)
    except Exception as exc:
        logger.warning(f"构建运行时表情对象失败，跳过内存即时同步: hash={record.image_hash}, error={exc}")
        return None


def _run_emoji_catalog_mutation_sync(mutation: Callable[[], None]) -> None:
    """从同步线程池安全投递或执行主循环上的表情目录变更。"""
    from src.common.runtime_loop import get_main_loop

    loop = get_main_loop()
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None

    if loop is None or loop.is_closed() or not loop.is_running() or loop is running_loop:
        mutation()
        return

    async def _apply() -> None:
        mutation()

    asyncio.run_coroutine_threadsafe(_apply(), loop).result(timeout=5.0)


async def _run_emoji_catalog_mutation_async(mutation: Callable[[], None]) -> None:
    """从异步路由切回主循环执行表情目录变更。"""
    from src.common.runtime_loop import run_on_main_loop

    async def _apply() -> None:
        mutation()

    await run_on_main_loop(_apply())


def _remove_emojis_from_memory(emoji_hashes: Iterable[str]) -> None:
    """从运行中的表情包管理器移除一组表情并同步哈希索引。"""
    from src.emoji_system.emoji_manager import emoji_manager

    targets = [str(item).strip() for item in emoji_hashes if str(item).strip()]
    if not targets:
        return
    _run_emoji_catalog_mutation_sync(lambda: emoji_manager.remove_emojis_by_hash(targets))


def _remove_emoji_from_memory(emoji_hash: str) -> None:
    """从运行中的表情包管理器里移除指定表情。"""
    _remove_emojis_from_memory([emoji_hash])


def _publish_emojis_to_memory(emojis: Sequence[MaiEmoji]) -> None:
    """从同步路由向运行中的表情包管理器批量发布新注册表情。"""
    from src.emoji_system.emoji_manager import emoji_manager

    valid = [item for item in emojis if item is not None]
    if not valid:
        return
    _run_emoji_catalog_mutation_sync(lambda: emoji_manager.publish_registered_emojis(valid))

def _delete_emoji_thumbnail_cache(emoji_hash: str) -> bool:
    """删除表情包缩略图缓存，返回是否实际删除了缓存文件。"""
    cache_path = get_thumbnail_cache_path(emoji_hash)
    if not cache_path.exists():
        return False

    cache_path.unlink()
    return True


async def _review_emoji_record_for_registration(emoji: Images) -> bool:
    """复用 EmojiManager 的注册前审核逻辑检查 WebUI 注册入口。"""
    from src.common.data_models.image_data_model import MaiEmoji
    from src.common.runtime_loop import run_on_main_loop
    from src.emoji_system.emoji_manager import emoji_manager

    def _build_target_emoji() -> MaiEmoji:
        emoji_path = _resolve_existing_emoji_file_path(emoji.full_path)
        if emoji_path is None:
            raise FileNotFoundError(emoji.full_path)
        target_emoji = MaiEmoji(full_path=emoji_path)
        target_emoji.file_hash = emoji.image_hash
        target_emoji.description = emoji.description or ""
        target_emoji.image_format = emoji_path.suffix.lower().lstrip(".")
        return target_emoji

    try:
        target_emoji = await asyncio.to_thread(_build_target_emoji)
    except Exception as exc:
        logger.warning(f"表情包注册审核失败，无法读取文件: id={emoji.id}, path={emoji.full_path}, error={exc}")
        return False

    return await run_on_main_loop(emoji_manager.review_emoji_for_registration(target_emoji))


def _filter_emoji_query(
    statement: Any, search: Optional[str], status: Optional[str], image_format: Optional[str],
    is_registered: Optional[bool] = None, is_banned: Optional[bool] = None,
) -> Any:
    if search:
        from src.emoji_system.semantic_match import find_emoji_hashes_by_tag

        statement = statement.where(
            col(Images.description).contains(search, autoescape=True)
            | col(Images.image_hash).contains(search, autoescape=True)
            | col(Images.image_hash).in_(find_emoji_hashes_by_tag(search))
        )

    statement = _apply_emoji_status_filter(statement, status)
    statement = _apply_emoji_format_filter(statement, image_format)

    if status is None:
        if is_registered is not None:
            statement = statement.where(col(Images.is_registered) == is_registered)

        if is_banned is not None:
            statement = statement.where(col(Images.is_banned) == is_banned)
    return statement


@router.get("/selection-ids")
def get_emoji_selection_ids(
    search: Optional[str] = None, status: Optional[str] = None, format: Optional[str] = None,
) -> List[int]:
    """返回当前筛选命中的全部 ID，供跨页选择。"""
    statement = select(Images.id).where(col(Images.image_type) == ImageType.EMOJI)
    with get_db_session() as session:
        return list(session.exec(_filter_emoji_query(statement, search, status, format)).all())


@router.get("/list", response_model=EmojiListResponse)
def get_emoji_list(
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(20, ge=1, le=100, description="每页数量"),
    search: Optional[str] = Query(None, description="搜索关键词"),
    is_registered: Optional[bool] = Query(None, description="是否已注册筛选"),
    is_banned: Optional[bool] = Query(None, description="是否被禁用筛选"),
    status: Optional[str] = Query(None, description="表情包状态筛选"),
    format: Optional[str] = Query(None, description="图片格式筛选"),
    sort_by: Optional[str] = Query("register_time", description="排序字段"),
    sort_order: Optional[str] = Query("desc", description="排序方向"),
) -> EmojiListResponse:
    """获取表情包列表。

    Args:
        page: 页码，从 1 开始。
        page_size: 每页数量，范围为 1-100。
        search: 搜索关键词，用于匹配标签、描述或哈希。
        is_registered: 是否已注册筛选条件。
        is_banned: 是否被禁用筛选条件。
        sort_by: 排序字段。
        sort_order: 排序方向。

    Returns:
        EmojiListResponse: 分页后的表情包列表。
    """
    statement = select(Images).where(col(Images.image_type) == ImageType.EMOJI)

    statement = _filter_emoji_query(statement, search, status, format, is_registered, is_banned)
    count_statement = select(func.count()).select_from(statement.subquery())
    sort_field_map = {
        "usage_count": col(Images.query_count),
        "query_count": col(Images.query_count),
        "register_time": col(Images.register_time),
        "record_time": col(Images.record_time),
        "last_used_time": col(Images.last_used_time),
    }
    sort_field = sort_field_map.get(sort_by or "register_time", col(Images.register_time))
    statement = statement.order_by(sort_field.asc() if sort_order == "asc" else sort_field.desc(), col(Images.id))

    offset = (page - 1) * page_size
    statement = statement.offset(offset).limit(page_size)

    with get_db_session() as session:
        emojis = session.exec(statement).all()

        total = session.exec(count_statement).one()
        data = [emoji_to_response(emoji) for emoji in emojis]

    return EmojiListResponse(
        success=True,
        total=total,
        page=page,
        page_size=page_size,
        data=data,
    )


@router.get("/{emoji_id}", response_model=EmojiDetailResponse)
def get_emoji_detail(emoji_id: int) -> EmojiDetailResponse:
    """获取表情包详细信息。

    Args:
        emoji_id: 表情包 ID。

    Returns:
        EmojiDetailResponse: 表情包详细信息。
    """
    with get_db_session() as session:
        statement = select(Images).where(
            col(Images.id) == emoji_id,
            col(Images.image_type) == ImageType.EMOJI,
        )
        if not (emoji := session.exec(statement).first()):
            raise HTTPException(status_code=404, detail=f"未找到 ID 为 {emoji_id} 的表情包")

        data = emoji_to_response(emoji)
    from src.emoji_system.semantic_match import get_emoji_tags

    tags = get_emoji_tags(data.emoji_hash)
    return EmojiDetailResponse(success=True, data=data, **(tags.model_dump() if tags is not None else {}))


def _load_detached_emoji(emoji_id: int) -> Optional[Images]:
    """读出表情后立即脱离会话，后续审核不能占着 SQLite 连接。"""

    with get_db_session(auto_commit=False) as session:
        statement = select(Images).where(
            col(Images.id) == emoji_id,
            col(Images.image_type) == ImageType.EMOJI,
        )
        emoji = session.exec(statement).first()
        if emoji is not None:
            session.expunge(emoji)
        return emoji


def _prepare_emoji_update(emoji_id: int, request: EmojiUpdateRequest) -> Tuple[Optional[Images], Dict[str, Any]]:
    emoji = _load_detached_emoji(emoji_id)
    if emoji is None:
        raise HTTPException(status_code=404, detail=f"未找到 ID 为 {emoji_id} 的表情包")
    update_data = request.model_dump(exclude_unset=True)
    if not update_data:
        raise HTTPException(status_code=400, detail="未提供任何需要更新的字段")
    if "is_registered" in update_data and update_data["is_registered"] is None:
        raise HTTPException(status_code=400, detail="注册状态不能为空")
    if "is_banned" in update_data and update_data["is_banned"] is None:
        raise HTTPException(status_code=400, detail="禁用状态不能为空")
    if update_data.get("is_registered") is True and update_data.get("is_banned") is True:
        raise HTTPException(status_code=400, detail="表情包不能同时处于已注册和已禁用状态")
    if update_data.get("is_registered") is True and "is_banned" not in update_data:
        update_data["is_banned"] = False
    elif update_data.get("is_banned") is True and "is_registered" not in update_data:
        update_data["is_registered"] = False
    if "emotion" in update_data:
        update_data["description"] = _normalize_emoji_description(
            description=update_data.get("description", ""),
            emotion=update_data.get("emotion", ""),
        )
        update_data.pop("emotion", None)
    needs_review = bool(update_data.get("is_registered") and (not emoji.is_registered or emoji.is_banned))
    return (emoji if needs_review else None), update_data


def _commit_emoji_update(
    emoji_id: int, update_data: Dict[str, Any],
) -> Tuple[EmojiUpdateResponse, Optional[MaiEmoji], Optional[str]]:
    with get_db_session() as session:
        statement = select(Images).where(
            col(Images.id) == emoji_id,
            col(Images.image_type) == ImageType.EMOJI,
        )
        emoji = session.exec(statement).first()
        if emoji is None:
            raise HTTPException(status_code=404, detail=f"未找到 ID 为 {emoji_id} 的表情包")

        was_active = emoji.is_registered and not emoji.is_banned
        if update_data.get("is_registered") is True and update_data.get("is_banned") is True:
            raise HTTPException(status_code=400, detail="表情包不能同时处于已注册和已禁用状态")

        if "description" in update_data:
            emoji.description = update_data["description"]
        if "is_locked" in update_data:
            emoji.is_locked = update_data["is_locked"]
        if update_data.get("is_registered") is True:
            emoji.is_registered = True
            emoji.is_banned = False
        elif update_data.get("is_banned") is True:
            emoji.is_banned = True
            emoji.is_registered = False
        else:
            if "is_registered" in update_data:
                emoji.is_registered = update_data["is_registered"]
            if "is_banned" in update_data:
                emoji.is_banned = update_data["is_banned"]
        if emoji.is_registered and emoji.is_banned:
            # 历史脏数据未显式指定状态转换时，以禁用态为先消除互斥违例。
            emoji.is_registered = False
        if "register_time" in update_data:
            emoji.register_time = update_data["register_time"]

        session.add(emoji)
        if {"description", "is_registered", "is_banned"} & update_data.keys():
            _index_emoji_after_commit(session, emoji)

        removed_hash: Optional[str] = None
        published_emoji: Optional[MaiEmoji] = None
        if emoji.is_banned or not emoji.is_registered:
            if was_active or update_data.get("is_banned") or update_data.get("is_registered") is False:
                removed_hash = emoji.image_hash
        elif {"description", "is_registered", "is_banned"} & update_data.keys():
            published_emoji = _try_build_mai_emoji(emoji)

        logger.info(f"表情包已更新: ID={emoji_id}, 字段: {list(update_data.keys())}")
        return (
            EmojiUpdateResponse(
                success=True,
                message=f"成功更新 {len(update_data)} 个字段",
                data=emoji_to_response(emoji),
            ),
            published_emoji,
            removed_hash,
        )


@router.patch("/{emoji_id}", response_model=EmojiUpdateResponse)
async def update_emoji(
    emoji_id: int,
    request: EmojiUpdateRequest,
) -> EmojiUpdateResponse:
    """增量更新表情包。

    Args:
        emoji_id: 表情包 ID。
        request: 只包含需要更新字段的请求数据。

    Returns:
        EmojiUpdateResponse: 更新结果和更新后的表情包数据。
    """
    from src.emoji_system.emoji_manager import emoji_manager

    review_emoji, update_data = await asyncio.to_thread(_prepare_emoji_update, emoji_id, request)
    if review_emoji is not None:
        if not await _review_emoji_record_for_registration(review_emoji):
            raise HTTPException(status_code=400, detail="表情包未通过内容审核，无法注册")
        update_data["register_time"] = datetime.now()
    response, published_emoji, removed_hash = await asyncio.to_thread(_commit_emoji_update, emoji_id, update_data)
    if removed_hash:
        await _run_emoji_catalog_mutation_async(lambda: emoji_manager.remove_emojis_by_hash([removed_hash]))
    elif published_emoji is not None:
        await _run_emoji_catalog_mutation_async(lambda: emoji_manager.publish_registered_emoji(published_emoji))
    return response


@router.delete("/{emoji_id}", response_model=EmojiDeleteResponse)
def delete_emoji(emoji_id: int) -> EmojiDeleteResponse:
    """删除表情包。

    Args:
        emoji_id: 表情包 ID。

    Returns:
        EmojiDeleteResponse: 删除结果。
    """
    with get_db_session() as session:
        statement = select(Images).where(
            col(Images.id) == emoji_id,
            col(Images.image_type) == ImageType.EMOJI,
        )
        emoji = session.exec(statement).first()

        if not emoji:
            raise HTTPException(status_code=404, detail=f"未找到 ID 为 {emoji_id} 的表情包")

        emoji_hash = emoji.image_hash
        full_path = emoji.full_path
        was_registered = emoji.is_registered
        if not _delete_emoji_file(full_path):
            raise HTTPException(status_code=500, detail="删除表情包文件失败")
        _delete_emoji_thumbnail_cache(emoji_hash)
        session.delete(emoji)
    if was_registered and emoji_hash:
        _remove_emoji_from_memory(emoji_hash)
    logger.info(f"表情包已删除: ID={emoji_id}, hash={emoji_hash}")
    return EmojiDeleteResponse(success=True, message=f"成功删除表情包: {emoji_hash}")


@router.get("/stats/summary")
def get_emoji_stats() -> Dict[str, Any]:
    """获取表情包统计数据。

    Returns:
        Dict[str, Any]: 表情包总数、近七天收录数量、收集开关、格式分布和高频使用统计。
    """
    seven_days_ago = datetime.now() - timedelta(days=7)
    description_text = func.trim(func.coalesce(col(Images.description), ""))
    adopted_condition = col(Images.is_registered).is_(True) & col(Images.is_banned).is_(False)
    unregistered_unbanned = col(Images.is_registered).is_(False) & col(Images.is_banned).is_(False)

    with get_db_session() as session:
        counts_row = session.exec(
            cast(Any, select)(
                func.count(),
                func.coalesce(func.sum(case((col(Images.is_locked).is_(True), 1), else_=0)), 0),
                func.coalesce(func.sum(case((col(Images.record_time) >= seven_days_ago, 1), else_=0)), 0),
                func.coalesce(func.sum(case((col(Images.is_registered).is_(True), 1), else_=0)), 0),
                func.coalesce(func.sum(case((adopted_condition, 1), else_=0)), 0),
                func.coalesce(func.sum(case((col(Images.is_banned).is_(True), 1), else_=0)), 0),
                func.coalesce(func.sum(case((unregistered_unbanned & (description_text != ""), 1), else_=0)), 0),
                func.coalesce(func.sum(case((unregistered_unbanned & (description_text == ""), 1), else_=0)), 0),
            )
            .select_from(Images)
            .where(col(Images.image_type) == ImageType.EMOJI)
        ).one()
        total, locked, recent_count, registered, adopted, banned, known, unknown = (
            int(value or 0) for value in counts_row
        )

        formats: Dict[str, int] = {}
        format_statement = select(Images.full_path).where(col(Images.image_type) == ImageType.EMOJI)
        for full_path in session.exec(format_statement).all():
            suffix = Path(full_path).suffix.lower().lstrip(".")
            fmt = suffix or "unknown"
            formats[fmt] = formats.get(fmt, 0) + 1

        top_used_statement = (
            select(Images)
            .where(col(Images.image_type) == ImageType.EMOJI)
            .order_by(col(Images.query_count).desc())
            .limit(10)
        )
        top_used_list = [
            {
                "id": emoji.id,
                "emoji_hash": emoji.image_hash,
                "description": emoji.description,
                "usage_count": emoji.query_count,
            }
            for emoji in session.exec(top_used_statement).all()
        ]

    return {
        "success": True,
        "data": {
            "total": total,
            "recent_count": recent_count,
            "collecting_enabled": global_config.emoji.steal_emoji,
            "max_reg_num": global_config.emoji.max_reg_num,
            "do_replace": global_config.emoji.do_replace,
            "check_interval": global_config.emoji.check_interval,
            "registered": registered,
            "banned": banned,
            "unregistered": total - registered,
            "known": known,
            "unknown": unknown,
            "adopted": adopted,
            "locked": locked,
            "discarded": banned,
            "formats": formats,
            "top_used": top_used_list,
        },
    }


@router.post("/{emoji_id}/register", response_model=EmojiUpdateResponse)
async def register_emoji(emoji_id: int) -> EmojiUpdateResponse:
    """注册表情包。

    Args:
        emoji_id: 表情包 ID。

    Returns:
        EmojiUpdateResponse: 注册结果和更新后的表情包数据。
    """
    from src.emoji_system.emoji_manager import emoji_manager

    emoji = await asyncio.to_thread(_load_detached_emoji, emoji_id)
    if emoji is None:
        raise HTTPException(status_code=404, detail=f"未找到 ID 为 {emoji_id} 的表情包")
    if emoji.is_registered and not emoji.is_banned:
        return EmojiUpdateResponse(success=True, message="表情包已注册", data=emoji_to_response(emoji))
    if not await _review_emoji_record_for_registration(emoji):
        raise HTTPException(status_code=400, detail="表情包未通过内容审核，无法注册")
    response, published_emoji = await asyncio.to_thread(_commit_emoji_registration, emoji_id)
    if published_emoji is not None:
        await _run_emoji_catalog_mutation_async(lambda: emoji_manager.publish_registered_emoji(published_emoji))
    return response


def _commit_emoji_registration(emoji_id: int) -> Tuple[EmojiUpdateResponse, Optional[MaiEmoji]]:
    with get_db_session() as session:
        statement = select(Images).where(
            col(Images.id) == emoji_id,
            col(Images.image_type) == ImageType.EMOJI,
        )
        emoji = session.exec(statement).first()
        if emoji is None:
            raise HTTPException(status_code=404, detail=f"未找到 ID 为 {emoji_id} 的表情包")
        emoji.is_registered = True
        emoji.is_banned = False
        emoji.register_time = datetime.now()
        session.add(emoji)
        _index_emoji_after_commit(session, emoji)
        published_emoji = _try_build_mai_emoji(emoji)
        logger.info(f"表情包已注册: ID={emoji_id}")
        return (
            EmojiUpdateResponse(success=True, message="表情包注册成功", data=emoji_to_response(emoji)),
            published_emoji,
        )


@router.post("/{emoji_id}/ban", response_model=EmojiUpdateResponse)
def ban_emoji(emoji_id: int) -> EmojiUpdateResponse:
    """禁用表情包。

    Args:
        emoji_id: 表情包 ID。

    Returns:
        EmojiUpdateResponse: 禁用结果和更新后的表情包数据。
    """
    with get_db_session() as session:
        statement = select(Images).where(
            col(Images.id) == emoji_id,
            col(Images.image_type) == ImageType.EMOJI,
        )
        emoji = session.exec(statement).first()

        if not emoji:
            raise HTTPException(status_code=404, detail=f"未找到 ID 为 {emoji_id} 的表情包")

        emoji_hash = emoji.image_hash
        emoji.is_banned = True
        emoji.is_registered = False
        session.add(emoji)
        response_data = emoji_to_response(emoji)

    if emoji_hash:
        _remove_emoji_from_memory(emoji_hash)

    logger.info(f"表情包已禁用: ID={emoji_id}")
    return EmojiUpdateResponse(success=True, message="表情包禁用成功", data=response_data)


@router.get("/{emoji_id}/thumbnail", response_model=None)
def get_emoji_thumbnail(
    emoji_id: int,
    original: bool = Query(False, description="是否返回原图"),
) -> FileResponse | JSONResponse:
    """获取表情包缩略图。

    Args:
        emoji_id: 表情包 ID。


        original: 是否返回原图。

    Returns:
        FileResponse | JSONResponse: 缩略图文件、原图文件或生成中的状态响应。
    """
    with get_db_session() as session:
        statement = select(Images).where(
            col(Images.id) == emoji_id,
            col(Images.image_type) == ImageType.EMOJI,
        )
        emoji = session.exec(statement).first()

        if not emoji:
            raise HTTPException(status_code=404, detail=f"未找到 ID 为 {emoji_id} 的表情包")
        emoji_path = _resolve_existing_emoji_file_path(emoji.full_path)
        if emoji_path is None:
            raise HTTPException(status_code=404, detail="表情包文件不存在")

        if original:
            mime_types = {
                "png": "image/png",
                "jpg": "image/jpeg",
                "jpeg": "image/jpeg",
                "gif": "image/gif",
                "webp": "image/webp",
                "bmp": "image/bmp",
            }
            suffix = emoji_path.suffix.lower().lstrip(".")
            media_type = mime_types.get(suffix, "application/octet-stream")
            return FileResponse(
                path=emoji_path,
                media_type=media_type,
                filename=f"{emoji.image_hash}.{suffix}",
            )

        cache_path = get_thumbnail_cache_path(emoji.image_hash)
        if cache_path.exists():
            return FileResponse(
                path=str(cache_path),
                media_type="image/webp",
                filename=f"{emoji.image_hash}_thumb.webp",
            )

        schedule_thumbnail_generation(str(emoji_path), emoji.image_hash)

        return JSONResponse(
            status_code=202,
            content={
                "status": "generating",
                "message": "缩略图正在生成中，请稍后重试",
                "emoji_id": emoji_id,
            },
            headers={"Retry-After": "1"},
        )


@router.post("/batch/delete", response_model=BatchDeleteResponse)
def batch_delete_emojis(
    request: BatchDeleteRequest,
) -> BatchDeleteResponse:
    """批量删除表情包。

    Args:
        request: 包含要删除表情包 ID 列表的请求。

    Returns:
        BatchDeleteResponse: 批量删除结果。
    """
    if not request.emoji_ids:
        raise HTTPException(status_code=400, detail="未提供要删除的表情包ID")

    deleted_count = 0
    failed_count = 0
    failed_ids: List[int] = []
    removed_hashes: Set[str] = set()

    with get_db_session() as session:
        statement = select(Images).where(
            col(Images.id).in_(request.emoji_ids),
            col(Images.image_type) == ImageType.EMOJI,
        )
        emojis_by_id = {emoji.id: emoji for emoji in session.exec(statement).all()}
        for emoji_id in request.emoji_ids:
            emoji = emojis_by_id.get(emoji_id)
            if emoji is None:
                failed_count += 1
                failed_ids.append(emoji_id)
                continue
            try:
                if not _delete_emoji_file(emoji.full_path):
                    failed_count += 1
                    failed_ids.append(emoji_id)
                    continue
                _delete_emoji_thumbnail_cache(emoji.image_hash)
            except Exception as exc:
                logger.error(f"删除表情包 {emoji_id} 失败: {exc}")
                failed_count += 1
                failed_ids.append(emoji_id)
                continue
            if emoji.is_registered and emoji.image_hash:
                removed_hashes.add(emoji.image_hash)
            session.delete(emoji)
            deleted_count += 1
            logger.info(f"批量删除表情包: {emoji_id}")

    if removed_hashes:
        _remove_emojis_from_memory(removed_hashes)

    message = f"成功删除 {deleted_count} 个表情包"
    if failed_count > 0:
        message += f"，{failed_count} 个失败"

    return BatchDeleteResponse(
        success=True,
        message=message,
        deleted_count=deleted_count,
        failed_count=failed_count,
        failed_ids=failed_ids,
    )


_MAX_UPLOAD_BYTES = 10 * 1024 * 1024
_BATCH_UPLOAD_MAX_FILES = 50
_BATCH_UPLOAD_MAX_TOTAL_BYTES = 50 * 1024 * 1024


def _validate_upload_image_bytes(data: bytes) -> str:
    """校验上传图片字节流完整性及支持格式，返回小写格式名。"""
    try:
        with open_safe_image(data) as image:
            image_format = image.format
            image.verify()
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError) as exc:
        raise HTTPException(400, "无法读取图片，请检查文件是否完整") from exc
    if image_format not in {"JPEG", "PNG", "GIF", "WEBP"}:
        raise HTTPException(400, "请选择 JPG、PNG、GIF 或 WebP 图片")
    return image_format.lower()


def _read_upload_image(file: EmojiFile) -> Tuple[bytes, str]:
    data = file.file.read(_MAX_UPLOAD_BYTES + 1)
    if len(data) > _MAX_UPLOAD_BYTES:
        raise HTTPException(413, "单张表情不能超过 10 MB")
    return data, _validate_upload_image_bytes(data)


@router.get("/recognize/models")
def get_recognition_models() -> List[str]:
    """优先列出视觉任务中的模型，再列出其他支持视觉输入的 LLM。"""
    config = config_manager.get_model_config()
    configured = config.model_task_config.vlm.model_list
    eligible = [m.name for m in config.models if m.model_type == "llm" and (m.visual or m.name in configured)]
    return list(dict.fromkeys([name for name in configured if name in eligible] + eligible))


@router.post("/recognize")
async def recognize_upload(
    file: EmojiFile, model_name: Annotated[Optional[str], Form()] = None,
) -> Dict[str, List[str]]:
    """生成可编辑的标签草稿，确认上传时才保存。"""
    from src.common.llm_json import validate_llm_json
    from src.common.runtime_loop import run_on_main_loop
    from src.emoji_system.emoji_manager import emoji_manager
    from src.emoji_system.semantic_match import RecognizedEmojiTags

    if model_name is not None and model_name not in get_recognition_models():
        raise HTTPException(422, "选定的视觉模型已不可用，请重新选择")
    data, image_format = await asyncio.to_thread(_read_upload_image, file)
    try:
        raw = await run_on_main_loop(
            emoji_manager.analyze_emoji_bytes(data, image_format, "emoji_grouped_tags", model_name=model_name)
        )
        return validate_llm_json(raw, RecognizedEmojiTags).model_dump()
    except ValidationError as exc:
        logger.exception("视觉模型返回的表情标签格式错误")
        raise HTTPException(502, "视觉模型返回的标签格式有误，可以重试或手动填写") from exc
    except Exception as exc:
        logger.exception("上传前识别表情失败")
        raise HTTPException(502, "视觉模型识别失败，请检查 VLM 配置和后端日志") from exc


def _find_upload_duplicate(session: Session, emoji_hash: str, overwrite: bool) -> Optional[Images]:
    # 在读取哈希前取得 SQLite 写锁，使并发上传依次完成检查和保存。
    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    existing = session.exec(select(Images).where(
        col(Images.image_hash) == emoji_hash,
        col(Images.image_type) == ImageType.EMOJI,
    )).first()
    if existing is not None and not overwrite:
        raise HTTPException(409, "表情库中已有相同图片，请确认是否覆盖")
    return existing


def _upload_hash_exists(emoji_hash: str) -> bool:
    with get_db_session() as session:
        return session.exec(select(Images.id).where(
            col(Images.image_hash) == emoji_hash, col(Images.image_type) == ImageType.EMOJI,
        )).first() is not None


def _commit_upload(
    file_content: bytes,
    img_format: str,
    emoji_hash: str,
    final_description: str,
    tags: "Optional[EmojiTags]",
    overwrite: bool,
    is_registered: bool,
) -> Tuple[EmojiUploadResponse, Optional[MaiEmoji], Optional[str]]:
    from src.emoji_system.semantic_match import save_emoji_tags

    current_time = datetime.now()

    with get_db_session() as session:
        emoji = _find_upload_duplicate(session, emoji_hash, overwrite)
        was_registered = False
        if emoji is None:
            emoji = Images(
                image_type=ImageType.EMOJI,
                full_path=_save_uploaded_emoji_file(file_content, emoji_hash, img_format),
                image_hash=emoji_hash,
                description=final_description,
                record_time=current_time,
            )
            message = "表情包上传成功并已注册" if is_registered else "表情包上传成功"
        else:
            was_registered = emoji.is_registered and not emoji.is_banned
            if emoji.no_file_flag or _resolve_existing_emoji_file_path(emoji.full_path) is None:
                emoji.full_path = _save_uploaded_emoji_file(file_content, emoji_hash, img_format)
                emoji.mark_file_present()
            emoji.description = final_description
            message = "表情包已存在，已更新标签并注册" if is_registered else "表情包已存在，已更新标签"

        emoji.is_locked = is_registered
        emoji.is_registered = is_registered
        emoji.is_banned = False
        emoji.register_time = current_time if is_registered else None
        session.add(emoji)
        session.flush()
        if tags is not None:
            event.listen(session, "after_commit", lambda _: save_emoji_tags(emoji_hash, tags), once=True)
        else:
            _index_emoji_after_commit(session, emoji)
        published_emoji = MaiEmoji.from_db_instance(emoji) if is_registered else None
        removed_hash = emoji_hash if not is_registered and was_registered else None
        return (
            EmojiUploadResponse(success=True, message=message, data=emoji_to_response(emoji)),
            published_emoji,
            removed_hash,
        )


@router.post("/upload", response_model=EmojiUploadResponse)
async def upload_emoji(
    file: EmojiFile,
    description: DescriptionForm = "",
    emotion: EmotionForm = "",
    is_registered: IsRegisteredForm = True,
    tags_json: Annotated[Optional[str], Form()] = None,
    overwrite: Annotated[bool, Form()] = False,
) -> EmojiUploadResponse:
    """索引完成后提交表情，并在返回前更新主循环的可发送列表。"""
    from src.common.runtime_loop import run_on_main_loop
    from src.emoji_system.emoji_manager import emoji_manager
    from src.emoji_system.semantic_match import EmojiTags, index_upload_tags

    file_content, img_format = await asyncio.to_thread(_read_upload_image, file)
    emoji_hash = await asyncio.to_thread(lambda: hashlib.sha256(file_content).hexdigest())
    final_description = _normalize_emoji_description(description=description, emotion=emotion)
    tags = None
    if tags_json is not None:
        try:
            tags = EmojiTags.model_validate_json(tags_json)
        except ValidationError as exc:
            raise HTTPException(422, "情绪标签和内容标签须为字符串数组") from exc
        if not (tags.emotion_tags or tags.content_tags):
            raise HTTPException(422, "请填写情绪或内容标签")
        final_description = ",".join(tags.emotion_tags or tags.content_tags)
        if not overwrite and await asyncio.to_thread(_upload_hash_exists, emoji_hash):
            raise HTTPException(409, "表情库中已有相同图片，请确认是否覆盖")

    async def index_and_register() -> EmojiUploadResponse:
        if tags is not None:
            try:
                await index_upload_tags(tags)
            except Exception as exc:
                logger.exception(f"上传表情标签索引失败: hash={emoji_hash}")
                raise HTTPException(502, f"标签索引计算失败：{exc}") from exc
        response, emoji, removed_hash = await asyncio.to_thread(
            _commit_upload,
            file_content,
            img_format,
            emoji_hash,
            final_description,
            tags,
            overwrite,
            is_registered,
        )
        if emoji is not None:
            emoji_manager.publish_registered_emoji(emoji)
        elif removed_hash:
            emoji_manager.remove_emojis_by_hash([removed_hash])
        return response

    return await run_on_main_loop(index_and_register())


@router.post("/batch/upload")
def batch_upload_emoji(
    files: EmojiFiles,
    emotion: EmotionForm = "",
    is_registered: IsRegisteredForm = True,
    overwrite: Annotated[bool, Form()] = False,
) -> Dict[str, Any]:
    """批量上传表情包。

    Args:
        files: 上传的表情包文件列表。
        emotion: 批量应用的情绪标签。
        is_registered: 是否上传后直接注册。

    Returns:
        Dict[str, Any]: 每个文件的上传结果和汇总统计。
    """
    results: Dict[str, Any] = {
        "success": True,
        "total": len(files),
        "uploaded": 0,
        "failed": 0,
        "details": [],
    }

    if len(files) > _BATCH_UPLOAD_MAX_FILES:
        raise HTTPException(status_code=413, detail=f"单批最多上传 {_BATCH_UPLOAD_MAX_FILES} 个表情")

    allowed_types = ["image/jpeg", "image/png", "image/gif", "image/webp"]
    os.makedirs(EMOJI_DIR, exist_ok=True)
    total_bytes = 0
    published_emojis: List[MaiEmoji] = []
    removed_hashes: Set[str] = set()

    try:
        for file in files:
            try:
                if file.content_type not in allowed_types:
                    results["failed"] += 1
                    results["details"].append(
                        {
                            "filename": file.filename,
                            "success": False,
                            "error": f"不支持的文件类型: {file.content_type}",
                        }
                    )
                    continue

                remaining = _BATCH_UPLOAD_MAX_TOTAL_BYTES - total_bytes
                read_limit = min(remaining, _MAX_UPLOAD_BYTES)
                file_content = file.file.read(read_limit + 1)
                if len(file_content) > remaining:
                    raise HTTPException(status_code=413, detail="单批表情总大小超出限制")
                if len(file_content) > _MAX_UPLOAD_BYTES:
                    results["failed"] += 1
                    results["details"].append(
                        {"filename": file.filename, "success": False, "status": 413, "error": "单张表情不能超过 10 MB"}
                    )
                    continue
                total_bytes += len(file_content)
                if not file_content:
                    results["failed"] += 1
                    results["details"].append({"filename": file.filename, "success": False, "error": "文件内容为空"})
                    continue

                img_format = _validate_upload_image_bytes(file_content)
                emoji_hash = hashlib.sha256(file_content).hexdigest()
                current_time = datetime.now()
                final_description = _normalize_emoji_description(emotion=emotion)

                committed_runtime_emoji: Optional[MaiEmoji] = None
                with get_db_session() as session:
                    existing_emoji = _find_upload_duplicate(session, emoji_hash, overwrite)
                    if existing_emoji is not None:
                        was_registered = existing_emoji.is_registered and not existing_emoji.is_banned
                        if (
                            _resolve_existing_emoji_file_path(existing_emoji.full_path) is None
                            or existing_emoji.no_file_flag
                        ):
                            existing_emoji.full_path = _save_uploaded_emoji_file(file_content, emoji_hash, img_format)
                            existing_emoji.mark_file_present()
                        existing_emoji.description = final_description
                        existing_emoji.is_locked = is_registered
                        existing_emoji.is_registered = is_registered
                        existing_emoji.is_banned = False
                        existing_emoji.register_time = current_time if is_registered else None
                        session.add(existing_emoji)
                        _index_emoji_after_commit(session, existing_emoji)
                        session.flush()
                        if is_registered:
                            committed_runtime_emoji = _try_build_mai_emoji(existing_emoji)
                        elif was_registered:
                            removed_hashes.add(emoji_hash)
                        results["uploaded"] += 1
                        results["details"].append(
                            {"filename": file.filename, "success": True, "id": existing_emoji.id, "existed": True}
                        )
                    else:
                        full_path = _save_uploaded_emoji_file(file_content, emoji_hash, img_format)
                        emoji = Images(
                            image_type=ImageType.EMOJI,
                            full_path=full_path,
                            image_hash=emoji_hash,
                            description=final_description,
                            query_count=0,
                            is_locked=is_registered,
                            is_registered=is_registered,
                            is_banned=False,
                            record_time=current_time,
                            register_time=current_time if is_registered else None,
                            last_used_time=None,
                        )
                        session.add(emoji)
                        _index_emoji_after_commit(session, emoji)
                        session.flush()
                        if is_registered:
                            committed_runtime_emoji = _try_build_mai_emoji(emoji)

                        results["uploaded"] += 1
                        detail = {"filename": file.filename, "success": True, "id": emoji.id}
                        results["details"].append(detail)
                if committed_runtime_emoji is not None:
                    published_emojis.append(committed_runtime_emoji)
            except HTTPException as exc:
                if exc.status_code == 413:
                    raise
                results["failed"] += 1
                results["details"].append(
                    {"filename": file.filename, "success": False, "status": exc.status_code, "error": exc.detail}
                )
            except Exception as exc:
                logger.exception(f"批量上传表情失败: filename={file.filename}")
                results["failed"] += 1
                results["details"].append({"filename": file.filename, "success": False, "error": str(exc)})
    finally:
        if removed_hashes:
            _remove_emojis_from_memory(removed_hashes)
        if published_emojis:
            _publish_emojis_to_memory(published_emojis)

    results["message"] = f"成功上传 {results['uploaded']} 个，失败 {results['failed']} 个"
    return results


@router.get("/thumbnail-cache/stats", response_model=ThumbnailCacheStatsResponse)
def get_thumbnail_cache_stats() -> ThumbnailCacheStatsResponse:
    """获取缩略图缓存统计信息。

    Returns:
        ThumbnailCacheStatsResponse: 缩略图缓存数量、大小和覆盖率统计。
    """
    ensure_thumbnail_cache_dir()
    cache_files = list(THUMBNAIL_CACHE_DIR.glob("*.webp"))
    total_count = len(cache_files)
    total_size_mb = round(sum(item.stat().st_size for item in cache_files) / (1024 * 1024), 2)

    with get_db_session() as session:
        count_statement = select(func.count()).select_from(Images).where(col(Images.image_type) == ImageType.EMOJI)
        emoji_count = session.exec(count_statement).one()

    coverage_percent = round((total_count / emoji_count * 100) if emoji_count > 0 else 0, 1)
    return ThumbnailCacheStatsResponse(
        success=True,
        cache_dir=str(THUMBNAIL_CACHE_DIR.absolute()),
        total_count=total_count,
        total_size_mb=total_size_mb,
        emoji_count=emoji_count,
        coverage_percent=coverage_percent,
    )


@router.post("/thumbnail-cache/cleanup", response_model=ThumbnailCleanupResponse)
def cleanup_thumbnail_cache() -> ThumbnailCleanupResponse:
    """清理孤立的缩略图缓存。

    Returns:
        ThumbnailCleanupResponse: 清理结果和删除数量。
    """
    cleaned, kept = cleanup_orphaned_thumbnails()
    return ThumbnailCleanupResponse(
        success=True,
        message=f"清理完成：删除 {cleaned} 个孤立缓存，保留 {kept} 个有效缓存",
        cleaned_count=cleaned,
        kept_count=kept,
    )


def _load_thumbnail_preheat_candidates(limit: int) -> List[Dict[str, str]]:
    """先取出待预热表情再关闭数据库，缩略图生成不再占着连接。"""

    ensure_thumbnail_cache_dir()
    with get_db_session() as session:
        statement = (
            select(Images)
            .where(
                col(Images.image_type) == ImageType.EMOJI,
                col(Images.is_banned).is_(False),
            )
            .order_by(col(Images.query_count).desc())
            .limit(limit * 2)
        )
        return [
            {"image_hash": emoji.image_hash, "full_path": emoji.full_path}
            for emoji in session.exec(statement).all()
        ]


def _preheat_single_emoji_thumbnail(image_hash: str, full_path: str) -> Literal["generated", "skipped", "failed"]:
    """在工作线程中完成单张表情缓存探测、路径解析与缩略图生成。"""

    cache_path = get_thumbnail_cache_path(image_hash)
    if cache_path.exists():
        return "skipped"
    resolved_full_path = _resolve_existing_emoji_file_path(full_path)
    if resolved_full_path is None:
        return "failed"
    try:
        generate_thumbnail(str(resolved_full_path), image_hash)
        return "generated"
    except Exception as e:
        logger.warning(f"预热缩略图失败 {image_hash}: {e}")
        return "failed"


@router.post("/thumbnail-cache/preheat", response_model=ThumbnailPreheatResponse)
async def preheat_thumbnail_cache(
    limit: int = Query(100, ge=1, le=1000, description="最多预热数量"),
) -> ThumbnailPreheatResponse:
    """预热缩略图缓存。

    Args:
        limit: 最多预热的缩略图数量。

    Returns:
        ThumbnailPreheatResponse: 预热生成、跳过和失败数量统计。
    """
    emojis = await asyncio.to_thread(_load_thumbnail_preheat_candidates, limit)

    generated = 0
    skipped = 0
    failed = 0

    for emoji in emojis:
        if generated >= limit:
            break

        outcome = await asyncio.to_thread(
            _preheat_single_emoji_thumbnail,
            emoji["image_hash"],
            emoji["full_path"],
        )
        if outcome == "generated":
            generated += 1
        elif outcome == "skipped":
            skipped += 1
        else:
            failed += 1

    return ThumbnailPreheatResponse(
        success=True,
        message=f"预热完成：生成 {generated} 个，跳过 {skipped} 个已缓存，失败 {failed} 个",
        generated_count=generated,
        skipped_count=skipped,
        failed_count=failed,
    )


@router.delete("/thumbnail-cache/clear", response_model=ThumbnailCleanupResponse)
def clear_all_thumbnail_cache() -> ThumbnailCleanupResponse:
    """清空所有缩略图缓存。

    Returns:
        ThumbnailCleanupResponse: 清空结果和删除数量。
    """
    if not THUMBNAIL_CACHE_DIR.exists():
        return ThumbnailCleanupResponse(
            success=True,
            message="缓存目录不存在，无需清理",
            cleaned_count=0,
            kept_count=0,
        )

    cleaned = 0
    for cache_file in THUMBNAIL_CACHE_DIR.glob("*.webp"):
        try:
            cache_file.unlink()
            cleaned += 1
        except Exception as e:
            logger.warning(f"删除缓存文件失败 {cache_file.name}: {e}")

    logger.info(f"已清空缩略图缓存: 删除 {cleaned} 个文件")
    return ThumbnailCleanupResponse(
        success=True,
        message=f"已清空所有缩略图缓存：删除 {cleaned} 个文件",
        cleaned_count=cleaned,
        kept_count=0,
    )


@router.post("/maintenance/refresh", response_model=EmojiMaintenanceRefreshResponse)
async def refresh_emoji_library(
    limit: int = Query(20, ge=0, le=50, description="单次最多扫描处理的新候选表情数量"),
) -> EmojiMaintenanceRefreshResponse:
    """手动刷新表情包库（按配置扫描候选目录、校验已注册文件一致性并补算语义索引）。"""
    from src.common.runtime_loop import run_on_main_loop
    from src.emoji_system.emoji_manager import EmojiMaintenanceBusyError, emoji_manager

    try:
        result = await run_on_main_loop(
            emoji_manager.run_emoji_maintenance_once(
                max_candidates=limit,
                raise_on_error=True,
                reject_if_running=True,
            )
        )
    except EmojiMaintenanceBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.error(f"手动刷新表情包库失败: {exc}")
        raise HTTPException(status_code=500, detail=f"刷新表情包库失败: {exc}") from exc

    message = (
        f"刷新完成：新注册 {result.registered_count} 个，"
        f"清理失效记录 {result.removed_count} 条，"
        f"当前可用 {result.available_count} 个"
    )
    if result.stopped_on_failures:
        message += "（连续多次注册失败，已提前中止剩余候选扫描）"
    if not result.index_backfill_ok:
        message += "（向量索引补算失败，可稍后重试）"

    return EmojiMaintenanceRefreshResponse(
        success=True,
        message=message,
        scanned_candidates=result.scanned_candidates,
        registered_count=result.registered_count,
        skipped_count=result.skipped_count,
        failed_count=result.failed_count,
        removed_count=result.removed_count,
        available_count=result.available_count,
        index_backfill_ok=result.index_backfill_ok,
        stopped_on_failures=result.stopped_on_failures,
    )
