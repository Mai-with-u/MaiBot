"""表达方式管理 API 路由"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import json
import random
import threading

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import case, func
from sqlmodel import col, delete, select

from src.chat.message_receive.chat_manager import chat_manager as _chat_manager
from src.chat.replyer.expression_vector_index import expression_vector_index, normalize_text, resolve_project_path
from src.common.database.database import get_db_session
from src.common.database.database_model import ChatSession, Expression, Messages, ModifiedBy
from src.common.logger import get_logger
from src.common.utils.utils_config import ExpressionConfigUtils
from src.config.config import global_config
from src.services.sharing_group_service import list_groups, resolved_members
from src.learners.expression_review_store import (
    append_manual_rescue_log,
    get_ai_review_log,
    get_recent_ai_review_logs,
)
from src.services.bot_account_service import get_all_bot_account_pairs
from src.services.expression_vector_service import expression_vector_service

logger = get_logger("webui.expression")
EXCLUDE_IDS_QUERY = Query(None, description="需要排除的表达方式 ID")
EXPRESSION_CHAT_IDS_QUERY = Query(None, description="multiple chat ids")

# 创建路由器
router = APIRouter(prefix="/expression", tags=["Expression"])
LOGGED_INVALID_EXPRESSION_SESSION_IDS: set[int] = set()


@router.get("/runtime/vectors/spaces")
async def list_expression_vector_spaces() -> Dict[str, Any]:
    """查询表达模型库及补建状态，跨线程调用统一交给宿主接入层。"""
    return await expression_vector_service.list_vector_spaces()


@router.delete("/runtime/vectors/spaces/{space_id}")
async def delete_expression_vector_space(space_id: str) -> Dict[str, Any]:
    result = await expression_vector_service.delete_vector_space(space_id)
    if not result["success"]:
        error = result["error"]
        status = 409 if error == "vector_space_in_use" else 404 if error == "vector_space_not_found" else 500
        raise HTTPException(status_code=status, detail=error)
    return result


def get_configured_platform_accounts() -> set[tuple[str, str]]:
    """读取当前实例全部有效的平台账号对。"""

    return get_all_bot_account_pairs()


def is_current_account_session(
    chat_session: Optional[ChatSession],
    accounts: Optional[set[tuple[str, str]]] = None,
) -> bool:
    """判断聊天流是否属于当前配置中的平台账号。"""

    if not chat_session:
        return False
    platform = str(chat_session.platform or "").strip()
    account_id = str(chat_session.account_id or "").strip()
    if accounts is None:
        accounts = get_configured_platform_accounts()
    return bool(platform and account_id and (platform, account_id) in accounts)


def decode_expression_session_id(expression_id: Optional[int], raw_session_id: Any) -> Optional[str]:
    """严格解码表达方式归属聊天流 ID，定位数据库中的坏编码记录。"""

    if raw_session_id is None:
        return None
    if isinstance(raw_session_id, memoryview):
        raw_session_id = raw_session_id.tobytes()
    if isinstance(raw_session_id, bytes):
        try:
            session_id = raw_session_id.decode("utf-8")
        except UnicodeDecodeError as exc:
            log_key = expression_id if expression_id is not None else hash(raw_session_id)
            if log_key not in LOGGED_INVALID_EXPRESSION_SESSION_IDS:
                LOGGED_INVALID_EXPRESSION_SESSION_IDS.add(log_key)
                logger.error(
                    "表达方式记录 session_id 非 UTF-8，已从 WebUI 表达列表排除: "
                    f"id={expression_id}, session_id_hex={raw_session_id.hex().upper()}, error={exc}"
                )
            return None
    elif isinstance(raw_session_id, str):
        session_id = raw_session_id
    else:
        raise TypeError(f"表达方式记录 session_id 类型异常: id={expression_id}, type={type(raw_session_id)!r}")

    return session_id or None


def get_expression_session_ids(db_session: Any) -> set[str]:
    """读取表达方式中可安全展示的聊天流 ID。"""

    rows = db_session.connection().exec_driver_sql(
        "SELECT DISTINCT CAST(session_id AS BLOB) FROM expressions WHERE session_id IS NOT NULL"
    )
    chat_ids: set[str] = set()
    for (raw_session_id,) in rows:
        session_id = decode_expression_session_id(None, raw_session_id)
        if session_id:
            chat_ids.add(session_id)
    return chat_ids


def apply_valid_expression_session_scope(statement: Any, valid_chat_ids: set[str]) -> Any:
    """限制表达方式查询只返回全局记录或 session_id 可正常解码的记录。"""

    if valid_chat_ids:
        return statement.where(
            (col(Expression.session_id).is_(None)) | (col(Expression.session_id).in_(valid_chat_ids))
        )
    return statement.where(col(Expression.session_id).is_(None))


def get_visible_expression_chat_ids(db_session: Any, include_legacy: bool) -> set[str]:
    """返回表达方式页面默认可见的聊天流 ID。"""

    chat_ids = get_expression_session_ids(db_session)
    if include_legacy:
        return chat_ids

    if not chat_ids:
        return set()

    visible_ids: set[str] = set()
    accounts = get_configured_platform_accounts()
    for chat_session in db_session.exec(select(ChatSession).where(col(ChatSession.session_id).in_(chat_ids))).all():
        if is_current_account_session(chat_session, accounts):
            visible_ids.add(chat_session.session_id)
    return visible_ids


class ExpressionResponse(BaseModel):
    """表达方式响应"""

    id: int
    situation: str
    style: str
    last_active_time: float
    chat_id: str
    chat_name: Optional[str] = None
    create_date: Optional[float]
    checked: bool
    modified_by: Optional[str] = None  # 'ai' 或 'user' 或 None


class ExpressionListResponse(BaseModel):
    """表达方式列表响应"""

    success: bool
    total: int
    page: int
    page_size: int
    data: List[ExpressionResponse]


class ExpressionDetailResponse(BaseModel):
    """表达方式详情响应"""

    success: bool
    data: ExpressionResponse


class ExpressionCreateRequest(BaseModel):
    """表达方式创建请求"""

    situation: str
    style: str
    chat_id: Optional[str] = None
    is_global: bool = False


class ExpressionUpdateRequest(BaseModel):
    """表达方式更新请求"""

    situation: Optional[str] = None
    style: Optional[str] = None
    chat_id: Optional[str] = None


class ExpressionReviewStatusRequest(BaseModel):
    """表达方式列表行审核状态切换请求。"""

    approved: bool


class ExpressionUpdateResponse(BaseModel):
    """表达方式更新响应"""

    success: bool
    message: str
    data: Optional[ExpressionResponse] = None


class ExpressionDeleteResponse(BaseModel):
    """表达方式删除响应"""

    success: bool
    message: str


class ExpressionCreateResponse(BaseModel):
    """表达方式创建响应"""

    success: bool
    message: str
    data: ExpressionResponse


class ExpressionExportItem(BaseModel):
    """表达方式导出条目，不包含会话 ID。"""

    situation: str
    style: str
    content_list: str = "[]"
    count: int = 0
    last_active_time: Optional[str] = None
    create_time: Optional[str] = None
    checked: bool = False
    modified_by: Optional[str] = None


class ExpressionExportRequest(BaseModel):
    """表达方式导出请求。"""

    chat_id: Optional[str] = None
    chat_ids: Optional[List[str]] = None
    ids: Optional[List[int]] = None


class ExpressionExportResponse(BaseModel):
    """表达方式导出响应。"""

    success: bool = True
    version: int = 1
    type: str = "maibot.expression.export"
    exported_at: str
    source_chat_name: str
    count: int
    expressions: List[ExpressionExportItem]


class ExpressionImportRequest(BaseModel):
    """表达方式导入请求。"""

    chat_id: Optional[str] = None
    is_global: bool = False
    expressions: List[ExpressionExportItem]


class ExpressionImportResponse(BaseModel):
    """表达方式导入响应。"""

    success: bool = True
    message: str
    imported_count: int
    skipped_count: int = 0
    failed_count: int = 0


class ExpressionClearRequest(BaseModel):
    """清除指定聊天流表达方式请求。"""

    chat_id: str


class ExpressionClearResponse(BaseModel):
    """清除指定聊天流表达方式响应。"""

    success: bool = True
    message: str
    deleted_count: int = 0


class ExpressionReviewLogResponse(BaseModel):
    """表达方式 AI 审核日志响应。"""

    id: str
    created_at: float
    expression_id: Optional[int] = None
    session_id: str
    chat_name: Optional[str] = None
    passed: bool
    reason: str
    situation: str
    style: str
    source: str
    error: Optional[str] = None
    rescued: bool = False
    rescued_expression_id: Optional[int] = None
    rescued_at: Optional[float] = None


class ExpressionReviewLogListResponse(BaseModel):
    """表达方式 AI 审核日志列表响应。"""

    success: bool = True
    total: int
    data: List[ExpressionReviewLogResponse]


class ExpressionReviewLogApproveResponse(BaseModel):
    """从 AI 审核日志人工恢复表达方式的响应。"""

    success: bool = True
    message: str
    data: ExpressionResponse


def require_existing_chat_id(chat_id: Optional[str]) -> str:
    """校验资源归属的聊天流 ID 必须是真实存在的会话。"""

    normalized_chat_id = str(chat_id or "").strip()
    if not normalized_chat_id:
        raise HTTPException(status_code=400, detail="缺少聊天流 ID")
    if _chat_manager.get_existing_session_by_session_id(normalized_chat_id) is None:
        raise HTTPException(status_code=400, detail=f"聊天流不存在: {normalized_chat_id}")
    return normalized_chat_id


def require_non_empty_chat_id(chat_id: Optional[str]) -> str:
    """校验聊天流 ID 非空，不要求会话仍存在。"""

    normalized_chat_id = str(chat_id or "").strip()
    if not normalized_chat_id:
        raise HTTPException(status_code=400, detail="缺少聊天流 ID")
    return normalized_chat_id


def get_chat_name_from_latest_message(chat_id: str, db_session: Any) -> Optional[str]:
    """从最近消息中解析聊天显示名称。"""

    statement = (
        select(Messages).where(col(Messages.session_id) == chat_id).order_by(col(Messages.timestamp).desc()).limit(1)
    )
    message = db_session.exec(statement).first()
    if not message:
        return None
    if message.group_id:
        return message.group_name or f"群聊{message.group_id}"
    private_name = message.user_cardname or message.user_nickname or (f"用户{message.user_id}" if message.user_id else None)
    return f"{private_name}的私聊" if private_name else None


def get_chat_name_from_session_record(chat_session: ChatSession) -> str:
    """从会话记录推断兜底显示名称。"""

    if chat_session.group_id:
        return f"群聊{chat_session.group_id}"
    if chat_session.user_id:
        return f"用户{chat_session.user_id}的私聊"
    return chat_session.session_id


def get_chat_name(chat_id: str, db_session: Optional[Any] = None) -> str:
    """根据聊天 ID 获取聊天名称。

    Args:
        chat_id: 聊天会话 ID。
        db_session: 可选数据库会话，用于从历史消息中解析群名或私聊用户名。

    Returns:
        str: 聊天显示名称，获取失败时返回原始聊天 ID。
    """

    try:
        if name := _chat_manager.get_session_name(chat_id):
            return name
        if db_session and (name := get_chat_name_from_latest_message(chat_id, db_session)):
            return name
        session = _chat_manager.get_session_by_session_id(chat_id)
        if session:
            if session.group_id:
                return f"群聊{session.group_id}"
            if session.user_id:
                return f"用户{session.user_id}"
        return chat_id
    except Exception:
        return chat_id


def resolve_chat_display_names(chat_ids: List[str], db_session: Optional[Any] = None) -> Dict[str, str]:
    """一次解析一批聊天流显示名，避免逐条查最近消息。"""

    unique_ids = list(dict.fromkeys(chat_id for chat_id in chat_ids if chat_id))
    resolved: Dict[str, str] = {}
    pending: List[str] = []
    for chat_id in unique_ids:
        try:
            name = _chat_manager.get_session_name(chat_id)
        except Exception:
            resolved[chat_id] = chat_id
            continue
        if name:
            resolved[chat_id] = name
        else:
            pending.append(chat_id)

    if pending and db_session is not None:
        latest = (
            select(Messages.session_id, func.max(Messages.timestamp).label("latest_timestamp"))
            .where(col(Messages.session_id).in_(pending))
            .group_by(Messages.session_id)
            .subquery()
        )
        statement = select(Messages).join(
            latest,
            (col(Messages.session_id) == latest.c.session_id) & (col(Messages.timestamp) == latest.c.latest_timestamp),
        )
        still_pending: List[str] = []
        named: set[str] = set()
        for message in db_session.exec(statement).all():
            if message.session_id in named:
                continue
            if message.group_id:
                resolved[message.session_id] = message.group_name or f"群聊{message.group_id}"
                named.add(message.session_id)
            else:
                private_name = message.user_cardname or message.user_nickname or (
                    f"用户{message.user_id}" if message.user_id else None
                )
                if private_name:
                    resolved[message.session_id] = f"{private_name}的私聊"
                    named.add(message.session_id)
        for chat_id in pending:
            if chat_id not in named:
                still_pending.append(chat_id)
        pending = still_pending

    for chat_id in pending:
        try:
            session = _chat_manager.get_session_by_session_id(chat_id)
            if session is None:
                resolved[chat_id] = chat_id
            elif session.group_id:
                resolved[chat_id] = f"群聊{session.group_id}"
            elif session.user_id:
                resolved[chat_id] = f"用户{session.user_id}"
            else:
                resolved[chat_id] = chat_id
        except Exception:
            resolved[chat_id] = chat_id
    return resolved


def expression_to_response(
    expression: Expression,
    db_session: Optional[Any] = None,
    chat_names: Optional[Dict[str, str]] = None,
) -> ExpressionResponse:
    """将表达方式模型转换为响应对象。

    Args:
        expression: 数据库中的表达方式记录。

    Returns:
        ExpressionResponse: WebUI 可直接序列化的响应对象。
    """
    last_active_time = expression.last_active_time.timestamp() if expression.last_active_time else 0.0
    create_date = expression.create_time.timestamp() if expression.create_time else None
    chat_id = expression.session_id or ""
    if not chat_id:
        chat_name = "全局（所有聊天）"
    elif chat_names is not None and chat_id in chat_names:
        chat_name = chat_names[chat_id]
    else:
        chat_name = get_chat_name(chat_id, db_session)
    return ExpressionResponse(
        id=expression.id if expression.id is not None else 0,
        situation=expression.situation,
        style=expression.style,
        last_active_time=last_active_time,
        chat_id=chat_id,
        chat_name=chat_name,
        create_date=create_date,
        checked=expression.checked,
        modified_by=expression.modified_by.value.lower() if expression.modified_by else None,
    )


def parse_review_log_datetime(value: Any) -> float:
    """将审核日志中的 ISO 时间转换为前端使用的 Unix 时间戳。"""

    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return 0.0


def parse_optional_int(value: Any) -> Optional[int]:
    """宽松解析日志中的整数 ID。"""

    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def review_log_to_response(
    entry: Dict[str, Any],
    db_session: Optional[Any] = None,
    chat_names: Optional[Dict[str, str]] = None,
) -> ExpressionReviewLogResponse:
    """将表达方式审核日志转换为 WebUI 响应对象。"""

    session_id = str(entry.get("session_id") or "").strip()
    if not session_id:
        chat_name = None
    elif chat_names is not None and session_id in chat_names:
        chat_name = chat_names[session_id]
    else:
        chat_name = get_chat_name(session_id, db_session)
    return ExpressionReviewLogResponse(
        id=str(entry.get("id") or ""),
        created_at=parse_review_log_datetime(entry.get("created_at")),
        expression_id=parse_optional_int(entry.get("expression_id")),
        session_id=session_id,
        chat_name=chat_name,
        passed=bool(entry.get("passed", False)),
        reason=str(entry.get("reason") or ""),
        situation=str(entry.get("situation") or ""),
        style=str(entry.get("style") or ""),
        source=str(entry.get("source") or ""),
        error=str(entry.get("error")) if entry.get("error") else None,
        rescued=bool(entry.get("rescued", False)),
        rescued_expression_id=parse_optional_int(entry.get("rescued_expression_id")),
        rescued_at=parse_review_log_datetime(entry.get("rescued_at")) if entry.get("rescued_at") else None,
    )


def expression_to_export_item(expression: Expression) -> ExpressionExportItem:
    """将表达方式转换为可迁移的导出条目，不包含聊天流 ID。"""

    return ExpressionExportItem(
        situation=expression.situation,
        style=expression.style,
        content_list=expression.content_list,
        count=expression.count,
        last_active_time=expression.last_active_time.isoformat() if expression.last_active_time else None,
        create_time=expression.create_time.isoformat() if expression.create_time else None,
        checked=expression.checked,
        modified_by=expression.modified_by.value if expression.modified_by else None,
    )


def parse_export_datetime(value: Optional[str]) -> datetime:
    """解析导入文件中的时间字段，失败时使用当前时间。"""

    if not value:
        return datetime.now()
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return datetime.now()


def parse_modified_by(value: Optional[str]) -> Optional[ModifiedBy]:
    """解析导入文件中的修改来源字段。"""

    if not value:
        return None
    normalized_value = value.strip()
    if normalized_value.startswith('"') and normalized_value.endswith('"'):
        try:
            loaded_value = json.loads(normalized_value)
        except json.JSONDecodeError:
            loaded_value = normalized_value
        if isinstance(loaded_value, str):
            normalized_value = loaded_value.strip()
    normalized_value = normalized_value.upper()
    try:
        return ModifiedBy(normalized_value)
    except ValueError:
        return None


def apply_expression_list_review_filter(statement: Any, review_filter: str) -> Any:
    """为表达方式列表应用人工审核状态筛选。"""

    if review_filter == "all":
        return statement
    if review_filter == "user_checked":
        return statement.where(col(Expression.checked).is_(True), col(Expression.modified_by) == ModifiedBy.USER)
    if review_filter == "unchecked":
        return statement.where(col(Expression.checked).is_(False))
    raise HTTPException(status_code=400, detail=f"不支持的表达方式筛选: {review_filter}")


def get_chat_names_batch(chat_ids: List[str]) -> Dict[str, str]:
    """批量获取聊天名称。

    Args:
        chat_ids: 需要查询的聊天会话 ID 列表。

    Returns:
        Dict[str, str]: 以聊天 ID 为键、显示名称为值的映射。
    """
    try:
        return {**{cid: cid for cid in chat_ids}, **resolve_chat_display_names(chat_ids)}
    except Exception as e:
        logger.warning(f"批量获取聊天名称失败: {e}")
        return {cid: cid for cid in chat_ids}


class ChatInfo(BaseModel):
    """聊天信息"""

    chat_id: str
    chat_name: str
    platform: Optional[str] = None
    account_id: Optional[str] = None
    target_id: Optional[str] = None
    is_group: bool = False
    is_legacy: bool = False
    is_other_account: bool = False
    use_expression: bool = True
    enable_learning: bool = True
    expression_count: Optional[int] = None


def build_chat_info(
    chat_id: str,
    db_session: Any,
    chat_session: Optional[ChatSession] = None,
    *,
    expression_count: Optional[int] = None,
    chat_names: Optional[Dict[str, str]] = None,
    configured_accounts: Optional[set[tuple[str, str]]] = None,
) -> ChatInfo:
    """根据聊天流 ID 构建 WebUI 展示用的聊天信息。"""

    use_expression, enable_learning = ExpressionConfigUtils.get_expression_config_for_chat(chat_id)
    # 旧记录缺少归属信息；归属完整但不在当前账号范围内的记录单独标记。
    is_legacy = not chat_session or not chat_session.platform.strip() or not (chat_session.account_id or "").strip()
    chat_name = (
        chat_names[chat_id]
        if chat_names is not None and chat_id in chat_names
        else get_chat_name(chat_id, db_session)
    )
    return ChatInfo(
        chat_id=chat_id,
        chat_name=chat_name,
        platform=chat_session.platform if chat_session else None,
        account_id=chat_session.account_id if chat_session else None,
        target_id=(chat_session.group_id or chat_session.user_id) if chat_session else None,
        is_group=bool(chat_session and chat_session.group_id),
        is_legacy=is_legacy,
        is_other_account=not is_legacy and not is_current_account_session(chat_session, configured_accounts),
        use_expression=use_expression,
        enable_learning=enable_learning,
        expression_count=expression_count,
    )


class ChatListResponse(BaseModel):
    """聊天列表响应"""

    success: bool
    data: List[ChatInfo]


class ExpressionGroupInfo(BaseModel):
    """表达共享组信息。"""

    id: str
    color: str
    index: int
    name: str
    chat_ids: List[str]
    members: List[ChatInfo]
    is_global: bool = False


class ExpressionGroupListResponse(BaseModel):
    """表达共享组列表响应。"""

    success: bool
    data: List[ExpressionGroupInfo]


class ExpressionClusterMemberResponse(BaseModel):
    """表达聚类成员。"""

    id: int
    situation: str
    style: str
    count: int = 0
    chat_id: Optional[str] = None
    chat_name: Optional[str] = None
    checked: bool = False
    modified_by: Optional[str] = None


class ExpressionClusterSummaryResponse(BaseModel):
    """表达聚类摘要。"""

    embedding_profile_marker: str
    cluster_id: int
    size: int
    members: List[ExpressionClusterMemberResponse] = Field(default_factory=list)


class ExpressionClusterListResponse(BaseModel):
    """表达聚类列表响应。"""

    success: bool = True
    index_exists: bool
    index_path: str
    generated_at: Optional[str] = None
    updated_at: Optional[str] = None
    embedding_model: Optional[str] = None
    embedding_dimension: Optional[int] = None
    sample_count: int = 0
    clusters: List[ExpressionClusterSummaryResponse] = Field(default_factory=list)


class ExpressionClusterMemberListResponse(BaseModel):
    """表达聚类成员列表响应。"""

    success: bool = True
    cluster: Optional[ExpressionClusterSummaryResponse] = None
    data: List[ExpressionClusterMemberResponse] = Field(default_factory=list)


@router.get("/chats", response_model=ChatListResponse)
def get_chat_list(
    include_legacy: bool = Query(False, description="是否显示旧格式/非当前账号的表达方式聊天流"),
) -> ChatListResponse:
    """获取所有聊天列表。

    Returns:
        ChatListResponse: 可用于下拉选择的聊天列表。
    """
    try:
        chat_by_id: Dict[str, ChatInfo] = {}
        latest_message_times: Dict[str, datetime] = {}
        with get_db_session() as session:
            expression_chat_ids = get_visible_expression_chat_ids(session, include_legacy)
            if expression_chat_ids:
                accounts = get_configured_platform_accounts()
                # 与列表使用同一可见聊天范围，一次聚合全部聊天的记录数，不截取排行榜或逐聊天计数。
                expression_counts = dict(
                    session.exec(
                        select(Expression.session_id, func.count())
                        .where(col(Expression.session_id).in_(expression_chat_ids))
                        .group_by(col(Expression.session_id))
                    ).all()
                )
                chat_sessions_by_id = {
                    chat_session.session_id: chat_session
                    for chat_session in session.exec(
                        select(ChatSession).where(col(ChatSession.session_id).in_(expression_chat_ids))
                    ).all()
                }
                chat_names = resolve_chat_display_names(list(expression_chat_ids), session)
                for session_id in expression_chat_ids:
                    chat_by_id[session_id] = build_chat_info(
                        session_id,
                        session,
                        chat_sessions_by_id.get(session_id),
                        expression_count=expression_counts.get(session_id, 0),
                        chat_names=chat_names,
                        configured_accounts=accounts,
                    )

                # 聚合每个聊天的最新消息时间，避免逐聊天查询消息历史。
                latest_message_times = dict(
                    session.exec(
                        select(Messages.session_id, func.max(Messages.timestamp))
                        .where(col(Messages.session_id).in_(chat_by_id))
                        .group_by(col(Messages.session_id))
                    ).all()
                )

        # 有消息的聊天按时间倒序；无消息的聊天排在最后，同一时间按名称稳定排序。
        chat_list = sorted(chat_by_id.values(), key=lambda item: (item.chat_name, item.chat_id))
        chat_list.sort(key=lambda item: latest_message_times.get(item.chat_id, datetime.min), reverse=True)

        return ChatListResponse(success=True, data=chat_list)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"获取聊天列表失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取聊天列表失败: {str(e)}") from e


@router.get("/chat-targets", response_model=ChatListResponse)
def get_chat_targets(
    include_legacy: bool = Query(False, description="是否显示旧格式/非当前账号的聊天流"),
) -> ChatListResponse:
    """获取可作为导入目标的全部已知聊天流。"""

    try:
        chat_by_id: Dict[str, ChatInfo] = {}
        with get_db_session() as session:
            accounts = get_configured_platform_accounts()
            candidate_sessions = [
                chat_session
                for chat_session in session.exec(select(ChatSession)).all()
                if include_legacy or is_current_account_session(chat_session, accounts)
            ]
            chat_names = resolve_chat_display_names(
                [chat_session.session_id for chat_session in candidate_sessions],
                session,
            )
            for chat_session in candidate_sessions:
                chat_by_id[chat_session.session_id] = build_chat_info(
                    chat_session.session_id,
                    session,
                    chat_session,
                    chat_names=chat_names,
                    configured_accounts=accounts,
                )

        chat_list = list(chat_by_id.values())
        chat_list.sort(key=lambda item: item.chat_name)
        return ChatListResponse(success=True, data=chat_list)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"获取导入目标聊天流失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取导入目标聊天流失败: {str(e)}") from e


def is_global_expression_group_marker(platform: str, item_id: str) -> bool:
    """判断共享组成员是否为全局共享标记。"""
    return platform == "*" and item_id == "*"


@router.get("/groups", response_model=ExpressionGroupListResponse)
def get_expression_groups(
    include_legacy: bool = Query(False, description="是否显示旧格式/非当前账号的表达方式"),
) -> ExpressionGroupListResponse:
    """获取已解析的表达共享组。"""
    try:
        groups: List[ExpressionGroupInfo] = []
        with get_db_session() as session:
            all_expression_chat_ids = get_visible_expression_chat_ids(session, include_legacy)
            accounts = get_configured_platform_accounts()
            chat_sessions_by_id = (
                {
                    chat_session.session_id: chat_session
                    for chat_session in session.exec(
                        select(ChatSession).where(col(ChatSession.session_id).in_(all_expression_chat_ids))
                    ).all()
                }
                if all_expression_chat_ids
                else {}
            )
            chat_names = resolve_chat_display_names(list(all_expression_chat_ids), session)
            for index, expression_group in enumerate(
                group for group in list_groups() if group["enabled"] and group["capabilities"].get("expression")
            ):
                chat_ids = resolved_members(expression_group)
                is_global = any(
                    rule == {"platform": "*", "item_id": "*", "rule_type": "all"} for rule in expression_group["rules"]
                )
                resolved_chat_ids = sorted(all_expression_chat_ids if is_global else chat_ids & all_expression_chat_ids)
                members = [
                    build_chat_info(
                        chat_id,
                        session,
                        chat_sessions_by_id.get(chat_id),
                        chat_names=chat_names,
                        configured_accounts=accounts,
                    )
                    for chat_id in resolved_chat_ids
                ]
                groups.append(
                    ExpressionGroupInfo(
                        index=index,
                        id=expression_group["id"],
                        color=expression_group["color"],
                        name=expression_group["name"],
                        chat_ids=resolved_chat_ids,
                        members=members,
                        is_global=is_global,
                    )
                )

        return ExpressionGroupListResponse(success=True, data=groups)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"获取表达共享组失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取表达共享组失败: {str(e)}") from e


def read_expression_vector_index_payload() -> tuple[Path, Optional[dict[str, Any]]]:
    """读取当前表达向量索引 JSON。"""

    index_path = resolve_project_path(global_config.expression.expression_vector_index_path)
    if not index_path.exists():
        return index_path, None
    payload = json.loads(index_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"表达向量索引格式异常: {index_path}")
    return index_path, payload


_DEFAULT_READ_VECTOR_INDEX_PAYLOAD = read_expression_vector_index_payload
_VectorIndexStatSignature = Tuple[str, int, int, int, int]


@dataclass(frozen=True)
class _CachedClusterProjection:
    generated_at: Optional[str]
    updated_at: Optional[str]
    embedding_model: Optional[str]
    embedding_dimension: Optional[int]
    sample_count: int
    clusters: Tuple[ExpressionClusterSummaryResponse, ...]
    members_by_cluster_and_profile: Dict[Tuple[int, str], Tuple[ExpressionClusterMemberResponse, ...]]
    members_by_cluster_all: Dict[int, Tuple[ExpressionClusterMemberResponse, ...]]


_VECTOR_INDEX_CACHE_LOCK = threading.Lock()
_VECTOR_INDEX_PROJECTION_CACHE: Optional[Tuple[_VectorIndexStatSignature, _CachedClusterProjection]] = None


def invalidate_expression_vector_index_cache() -> None:
    """清空表达向量聚类投影缓存。"""

    global _VECTOR_INDEX_PROJECTION_CACHE
    with _VECTOR_INDEX_CACHE_LOCK:
        _VECTOR_INDEX_PROJECTION_CACHE = None


@router.get("/vector-build-progress")
def get_expression_vector_build_progress() -> dict[str, Any]:
    """读取表达向量补建进度；同步文件和数据库扫描交由 FastAPI 线程池执行。"""

    return expression_vector_index.get_history_backfill_progress(
        index_path=global_config.expression.expression_vector_index_path,
    )


def expression_cluster_member_to_response(
    raw_member: dict[str, Any],
    *,
    resolve_name: bool = True,
    chat_names: Optional[Dict[str, str]] = None,
) -> ExpressionClusterMemberResponse:
    """将索引中的表达聚类成员转换为 WebUI 响应。"""

    expression_id = int(raw_member.get("id") or 0)
    chat_id = normalize_text(raw_member.get("session_id")) or None
    modified_by = normalize_text(raw_member.get("modified_by")).lower() or None
    if not chat_id or not resolve_name:
        chat_name = None
    elif chat_names is not None and chat_id in chat_names:
        chat_name = chat_names[chat_id]
    else:
        chat_name = get_chat_name(chat_id)
    return ExpressionClusterMemberResponse(
        id=expression_id,
        situation=normalize_text(raw_member.get("situation")),
        style=normalize_text(raw_member.get("style")),
        count=int(raw_member.get("count") or 0),
        chat_id=chat_id,
        chat_name=chat_name,
        checked=bool(raw_member.get("checked", False)),
        modified_by=modified_by,
    )


def expression_cluster_summary_to_response(
    raw_cluster: dict[str, Any],
    *,
    resolve_name: bool = True,
    chat_names: Optional[Dict[str, str]] = None,
) -> ExpressionClusterSummaryResponse:
    """将索引中的表达聚类摘要转换为 WebUI 响应。"""

    return ExpressionClusterSummaryResponse(
        embedding_profile_marker=normalize_text(raw_cluster.get("embedding_profile_marker")),
        cluster_id=int(raw_cluster.get("cluster_id") or 0),
        size=int(raw_cluster.get("size") or 0),
        members=[
            expression_cluster_member_to_response(
                raw_member,
                resolve_name=resolve_name,
                chat_names=chat_names,
            )
            for raw_member in raw_cluster.get("members") or []
            if isinstance(raw_member, dict)
        ],
    )


def get_cluster_summaries(
    payload: dict[str, Any],
    *,
    resolve_name: bool = True,
) -> List[ExpressionClusterSummaryResponse]:
    """读取并排序表达聚类摘要。"""

    chat_names: Optional[Dict[str, str]] = None
    if resolve_name:
        member_chat_ids = [
            chat_id
            for raw_cluster in payload.get("clusters") or []
            if isinstance(raw_cluster, dict)
            for raw_member in raw_cluster.get("members") or []
            if isinstance(raw_member, dict)
            and (chat_id := normalize_text(raw_member.get("session_id")))
        ]
        chat_names = resolve_chat_display_names(member_chat_ids)
    clusters = [
        expression_cluster_summary_to_response(
            raw_cluster,
            resolve_name=resolve_name,
            chat_names=chat_names,
        )
        for raw_cluster in payload.get("clusters") or []
        if isinstance(raw_cluster, dict)
    ]
    return sorted(clusters, key=lambda item: (-item.size, item.embedding_profile_marker, item.cluster_id))


def _cluster_member_sort_key(item: ExpressionClusterMemberResponse) -> Tuple[int, int]:
    return (-item.count, item.id)


def _build_cluster_projection(payload: dict[str, Any]) -> _CachedClusterProjection:
    """从原始表达向量索引 JSON 构建只读聚类投影（不含易变聊天显示名）。"""

    clusters = tuple(get_cluster_summaries(payload, resolve_name=False))
    by_profile: Dict[Tuple[int, str], List[ExpressionClusterMemberResponse]] = {}
    by_cluster_all: Dict[int, List[ExpressionClusterMemberResponse]] = {}
    for raw_expression in payload.get("expressions") or []:
        if not isinstance(raw_expression, dict):
            continue
        cluster_id = int(raw_expression.get("cluster_id") or 0)
        profile_marker = normalize_text(raw_expression.get("embedding_profile_marker"))
        member = expression_cluster_member_to_response(raw_expression, resolve_name=False)
        by_profile.setdefault((cluster_id, profile_marker), []).append(member)
        by_cluster_all.setdefault(cluster_id, []).append(member)

    members_by_cluster_and_profile = {
        key: tuple(sorted(items, key=_cluster_member_sort_key)) for key, items in by_profile.items()
    }
    members_by_cluster_all = {
        cid: tuple(sorted(items, key=_cluster_member_sort_key)) for cid, items in by_cluster_all.items()
    }
    return _CachedClusterProjection(
        generated_at=normalize_text(payload.get("generated_at")) or None,
        updated_at=normalize_text(payload.get("updated_at")) or None,
        embedding_model=normalize_text(payload.get("embedding_model")) or None,
        embedding_dimension=int(payload.get("embedding_dimension") or 0) or None,
        sample_count=int(payload.get("sample_count") or 0),
        clusters=clusters,
        members_by_cluster_and_profile=members_by_cluster_and_profile,
        members_by_cluster_all=members_by_cluster_all,
    )


def _load_expression_cluster_projection() -> Tuple[Path, Optional[_CachedClusterProjection]]:
    """按文件 stat 版本签名读取或命中表达聚类投影缓存。"""

    global _VECTOR_INDEX_PROJECTION_CACHE
    if read_expression_vector_index_payload is not _DEFAULT_READ_VECTOR_INDEX_PAYLOAD:
        index_path, payload = read_expression_vector_index_payload()
        return index_path, (_build_cluster_projection(payload) if payload is not None else None)

    index_path = resolve_project_path(global_config.expression.expression_vector_index_path)
    try:
        stat = index_path.stat()
    except FileNotFoundError:
        invalidate_expression_vector_index_cache()
        return index_path, None

    signature: _VectorIndexStatSignature = (
        str(index_path.resolve()),
        stat.st_size,
        stat.st_mtime_ns,
        stat.st_ctime_ns,
        stat.st_ino,
    )
    with _VECTOR_INDEX_CACHE_LOCK:
        cached = _VECTOR_INDEX_PROJECTION_CACHE
        if cached is not None and cached[0] == signature:
            return index_path, cached[1]

    payload = json.loads(index_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"表达向量索引格式异常: {index_path}")
    projection = _build_cluster_projection(payload)
    with _VECTOR_INDEX_CACHE_LOCK:
        _VECTOR_INDEX_PROJECTION_CACHE = (signature, projection)
    return index_path, projection


def _hydrate_cluster_members(
    members: Tuple[ExpressionClusterMemberResponse, ...] | List[ExpressionClusterMemberResponse],
    chat_names: Dict[str, str],
) -> List[ExpressionClusterMemberResponse]:
    """克隆聚类成员并填充最新聊天流显示名。"""

    return [
        member.model_copy(
            update={"chat_name": chat_names.get(member.chat_id, member.chat_id) if member.chat_id else None}
        )
        for member in members
    ]


def _hydrate_cluster_summary(
    cluster: ExpressionClusterSummaryResponse,
    chat_names: Dict[str, str],
) -> ExpressionClusterSummaryResponse:
    """克隆聚类摘要并填充最新聊天流显示名。"""

    return cluster.model_copy(update={"members": _hydrate_cluster_members(cluster.members, chat_names)})


def find_cluster_summary(
    clusters: List[ExpressionClusterSummaryResponse] | Tuple[ExpressionClusterSummaryResponse, ...],
    *,
    cluster_id: int,
    profile_marker: Optional[str],
) -> Optional[ExpressionClusterSummaryResponse]:
    """定位指定表达聚类摘要。"""

    normalized_profile_marker = normalize_text(profile_marker)
    for cluster in clusters:
        if cluster.cluster_id != cluster_id:
            continue
        if normalized_profile_marker and cluster.embedding_profile_marker != normalized_profile_marker:
            continue
        return cluster
    return None


@router.get("/clusters", response_model=ExpressionClusterListResponse)
def get_expression_clusters() -> ExpressionClusterListResponse:
    """获取表达向量聚类摘要。"""

    try:
        index_path, projection = _load_expression_cluster_projection()
        if projection is None:
            return ExpressionClusterListResponse(index_exists=False, index_path=str(index_path))

        chat_names = resolve_chat_display_names(
            [
                member.chat_id
                for cluster in projection.clusters
                for member in cluster.members
                if member.chat_id
            ]
        )
        clusters = [_hydrate_cluster_summary(cluster, chat_names) for cluster in projection.clusters]
        return ExpressionClusterListResponse(
            index_exists=True,
            index_path=str(index_path),
            generated_at=projection.generated_at,
            updated_at=projection.updated_at,
            embedding_model=projection.embedding_model,
            embedding_dimension=projection.embedding_dimension,
            sample_count=projection.sample_count,
            clusters=clusters,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"获取表达聚类失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取表达聚类失败: {str(e)}") from e


@router.get("/clusters/{cluster_id}/members", response_model=ExpressionClusterMemberListResponse)
def get_expression_cluster_members(
    cluster_id: int,
    profile_marker: Optional[str] = Query(None, description="embedding profile marker"),
) -> ExpressionClusterMemberListResponse:
    """获取指定表达聚类的完整成员列表。"""

    try:
        _, projection = _load_expression_cluster_projection()
        if projection is None:
            return ExpressionClusterMemberListResponse(cluster=None, data=[])

        cluster_template = find_cluster_summary(
            projection.clusters,
            cluster_id=cluster_id,
            profile_marker=profile_marker,
        )
        if cluster_template is None:
            raise HTTPException(status_code=404, detail=f"未找到表达聚类: {cluster_id}")

        raw_members = (
            projection.members_by_cluster_and_profile.get(
                (cluster_id, cluster_template.embedding_profile_marker),
                (),
            )
            if cluster_template.embedding_profile_marker
            else projection.members_by_cluster_all.get(cluster_id, ())
        )
        chat_names = resolve_chat_display_names(
            [
                *(member.chat_id for member in cluster_template.members if member.chat_id),
                *(member.chat_id for member in raw_members if member.chat_id),
            ]
        )
        cluster = _hydrate_cluster_summary(cluster_template, chat_names)
        members = _hydrate_cluster_members(raw_members, chat_names)
        return ExpressionClusterMemberListResponse(cluster=cluster, data=members)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"获取表达聚类成员失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取表达聚类成员失败: {str(e)}") from e


@router.get("/list", response_model=ExpressionListResponse)
def get_expression_list(
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(20, ge=1, le=100, description="每页数量"),
    search: Optional[str] = Query(None, description="搜索关键词"),
    chat_id: Optional[str] = Query(None, description="聊天ID筛选"),
    chat_ids: Optional[List[str]] = EXPRESSION_CHAT_IDS_QUERY,
    review_filter: str = Query("all", description="表达方式筛选: all/user_checked/unchecked"),
    sort_by: str = Query("time", description="表达方式排序: time/time_asc/created/created_asc"),
    include_legacy: bool = Query(False, description="是否显示旧格式/非当前账号的表达方式"),
) -> ExpressionListResponse:
    """获取表达方式列表。

    Args:
        page: 页码，从 1 开始。
        page_size: 每页数量，范围为 1-100。
        search: 搜索关键词，用于匹配情景和风格。
        chat_id: 聊天 ID 筛选条件。

    Returns:
        ExpressionListResponse: 分页后的表达方式列表。
    """
    try:
        # 构建查询
        if sort_by not in {"time", "time_asc", "created", "created_asc"}:
            raise HTTPException(status_code=400, detail=f"不支持的表达方式排序: {sort_by}")

        visible_chat_ids: set[str] = set()
        valid_expression_chat_ids: set[str] = set()
        with get_db_session() as filter_session:
            if include_legacy:
                valid_expression_chat_ids = get_expression_session_ids(filter_session)
            else:
                visible_chat_ids = get_visible_expression_chat_ids(filter_session, include_legacy=False)
        if not include_legacy:
            if chat_id:
                if chat_id not in visible_chat_ids:
                    return ExpressionListResponse(success=True, total=0, page=page, page_size=page_size, data=[])
            elif chat_ids:
                chat_ids = [item for item in chat_ids if item in visible_chat_ids]
                if not chat_ids:
                    return ExpressionListResponse(success=True, total=0, page=page, page_size=page_size, data=[])

        statement = select(Expression)

        # 搜索过滤
        if search:
            statement = statement.where(
                (col(Expression.situation).contains(search)) | (col(Expression.style).contains(search))
            )

        # 聊天ID过滤
        if chat_id:
            statement = statement.where(col(Expression.session_id) == chat_id)
        elif chat_ids:
            statement = statement.where(col(Expression.session_id).in_(chat_ids))
        elif not include_legacy:
            statement = apply_valid_expression_session_scope(statement, visible_chat_ids)
        else:
            statement = apply_valid_expression_session_scope(statement, valid_expression_chat_ids)

        statement = apply_expression_list_review_filter(statement, review_filter)

        # 在分页前按所选时间排序，空时间统一放在最后，并用 ID 保证分页稳定。
        sort_column = col(Expression.create_time) if sort_by.startswith("created") else col(Expression.last_active_time)
        ascending = sort_by.endswith("_asc")
        statement = statement.order_by(
            case((sort_column.is_(None), 1), else_=0),
            sort_column.asc() if ascending else sort_column.desc(),
            col(Expression.id).asc() if ascending else col(Expression.id).desc(),
        )

        offset = (page - 1) * page_size
        statement = statement.offset(offset).limit(page_size)

        with get_db_session() as session:
            expressions = session.exec(statement).all()

            count_statement = select(Expression.id)
            if search:
                count_statement = count_statement.where(
                    (col(Expression.situation).contains(search)) | (col(Expression.style).contains(search))
                )
            if chat_id:
                count_statement = count_statement.where(col(Expression.session_id) == chat_id)
            elif chat_ids:
                count_statement = count_statement.where(col(Expression.session_id).in_(chat_ids))
            elif not include_legacy:
                count_statement = apply_valid_expression_session_scope(count_statement, visible_chat_ids)
            else:
                count_statement = apply_valid_expression_session_scope(count_statement, valid_expression_chat_ids)
            count_statement = apply_expression_list_review_filter(count_statement, review_filter)
            total = count_expressions(session, count_statement)
            chat_names = resolve_chat_display_names([expr.session_id or "" for expr in expressions], session)
            data = [expression_to_response(expr, session, chat_names) for expr in expressions]

        return ExpressionListResponse(success=True, total=total, page=page, page_size=page_size, data=data)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"获取表达方式列表失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取表达方式列表失败: {str(e)}") from e


@router.post("/export", response_model=ExpressionExportResponse)
def export_expressions(request: ExpressionExportRequest) -> ExpressionExportResponse:
    """按所选记录、聊天范围或全部导出表达方式，导出内容不包含 session_id。"""

    try:
        chat_id = require_non_empty_chat_id(request.chat_id) if request.chat_id is not None else None

        statement = select(Expression)
        if chat_id is not None:
            statement = statement.where(col(Expression.session_id) == chat_id)
        if request.chat_ids is not None:
            statement = statement.where(col(Expression.session_id).in_(request.chat_ids))
        if request.ids is not None:
            statement = statement.where(col(Expression.id).in_(request.ids))
        statement = statement.order_by(
            case((col(Expression.last_active_time).is_(None), 1), else_=0),
            col(Expression.last_active_time).desc(),
        )

        with get_db_session() as session:
            expressions = session.exec(statement).all()
            if request.ids and len(expressions) != len(set(request.ids)):
                found_ids = {expression.id for expression in expressions}
                missing_ids = sorted(set(request.ids) - found_ids)
                raise HTTPException(status_code=400, detail=f"部分表达方式不属于所选范围或不存在: {missing_ids}")

            items = [expression_to_export_item(expression) for expression in expressions]
            chat_name = get_chat_name(chat_id, session) if chat_id is not None else ""

        return ExpressionExportResponse(
            exported_at=datetime.now().isoformat(),
            source_chat_name=chat_name,
            count=len(items),
            expressions=items,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"导出表达方式失败: {e}")
        raise HTTPException(status_code=500, detail=f"导出表达方式失败: {str(e)}") from e


@router.post("/import", response_model=ExpressionImportResponse)
def import_expressions(request: ExpressionImportRequest) -> ExpressionImportResponse:
    """将表达方式 JSON 导入到指定聊天流或全局，仅保存一份全局记录。"""

    try:
        if request.is_global and request.chat_id:
            raise HTTPException(status_code=400, detail="全局导入不能同时指定聊天")
        chat_id = None if request.is_global else require_existing_chat_id(request.chat_id)
        if not request.expressions:
            raise HTTPException(status_code=400, detail="导入文件中没有表达方式")

        imported_count = 0
        skipped_count = 0
        failed_count = 0

        with get_db_session() as session:
            existing_pairs = {
                (situation, style)
                for situation, style in session.exec(
                    select(Expression.situation, Expression.style).where(col(Expression.session_id) == chat_id)
                ).all()
            }

            for item in request.expressions:
                situation = item.situation.strip()
                style = item.style.strip()
                if not situation or not style:
                    failed_count += 1
                    continue

                dedupe_key = (situation, style)
                if dedupe_key in existing_pairs:
                    skipped_count += 1
                    continue

                expression = Expression(
                    situation=situation,
                    style=style,
                    content_list=item.content_list,
                    count=item.count,
                    last_active_time=parse_export_datetime(item.last_active_time),
                    create_time=parse_export_datetime(item.create_time),
                    session_id=chat_id,
                    checked=item.checked,
                    modified_by=parse_modified_by(item.modified_by),
                )
                session.add(expression)
                existing_pairs.add(dedupe_key)
                imported_count += 1

        logger.info(
            f"导入表达方式完成: chat_id={chat_id}, imported={imported_count}, "
            f"skipped={skipped_count}, failed={failed_count}"
        )
        return ExpressionImportResponse(
            message=f"导入完成：成功 {imported_count} 个，跳过 {skipped_count} 个，失败 {failed_count} 个",
            imported_count=imported_count,
            skipped_count=skipped_count,
            failed_count=failed_count,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"导入表达方式失败: {e}")
        raise HTTPException(status_code=500, detail=f"导入表达方式失败: {str(e)}") from e


@router.post("/clear", response_model=ExpressionClearResponse)
def clear_expressions(request: ExpressionClearRequest) -> ExpressionClearResponse:
    """清除指定聊天流下的全部表达方式，允许清除旧的无效 session_id 数据。"""

    try:
        chat_id = require_non_empty_chat_id(request.chat_id)
        with get_db_session() as session:
            existing_ids = list(session.exec(select(Expression.id).where(col(Expression.session_id) == chat_id)).all())
            if existing_ids:
                session.exec(delete(Expression).where(col(Expression.session_id) == chat_id))

        deleted_count = len(existing_ids)
        logger.info(f"清除聊天流表达方式完成: chat_id={chat_id}, deleted={deleted_count}")
        return ExpressionClearResponse(message=f"成功清除 {deleted_count} 个表达方式", deleted_count=deleted_count)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"清除表达方式失败: {e}")
        raise HTTPException(status_code=500, detail=f"清除表达方式失败: {str(e)}") from e


@router.get("/{expression_id}", response_model=ExpressionDetailResponse)
def get_expression_detail(expression_id: int) -> ExpressionDetailResponse:
    """获取表达方式详细信息。

    Args:
        expression_id: 表达方式 ID。

    Returns:
        ExpressionDetailResponse: 指定表达方式的详细信息。
    """
    try:
        with get_db_session() as session:
            statement = select(Expression).where(col(Expression.id) == expression_id).limit(1)
            expression = session.exec(statement).first()

            if not expression:
                raise HTTPException(status_code=404, detail=f"未找到 ID 为 {expression_id} 的表达方式")

            data = expression_to_response(expression, session)

        return ExpressionDetailResponse(success=True, data=data)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"获取表达方式详情失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取表达方式详情失败: {str(e)}") from e


@router.post("/", response_model=ExpressionCreateResponse)
def create_expression(
    request: ExpressionCreateRequest,
) -> ExpressionCreateResponse:
    """创建新的表达方式。

    Args:
        request: 创建表达方式所需的请求数据。

    Returns:
        ExpressionCreateResponse: 创建结果和新表达方式数据。
    """
    try:
        current_time = datetime.now()
        if request.is_global and request.chat_id:
            raise HTTPException(status_code=400, detail="全局新增不能同时指定聊天")
        chat_id = None if request.is_global else require_existing_chat_id(request.chat_id)

        # 创建表达方式
        with get_db_session() as session:
            expression = Expression(
                situation=request.situation,
                style=request.style,
                content_list="[]",
                count=0,
                last_active_time=current_time,
                create_time=current_time,
                session_id=chat_id,
                # 手动填写的全局表达由用户确认，可供「仅使用精选」模式召回。
                checked=request.is_global,
                modified_by=ModifiedBy.USER if request.is_global else None,
            )
            session.add(expression)
            session.flush()
            expression_id = expression.id
            data = expression_to_response(expression, session)

        logger.info(f"表达方式已创建: ID={expression_id}, situation={request.situation}")

        return ExpressionCreateResponse(success=True, message="表达方式创建成功", data=data)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"创建表达方式失败: {e}")
        raise HTTPException(status_code=500, detail=f"创建表达方式失败: {str(e)}") from e


@router.patch("/{expression_id}", response_model=ExpressionUpdateResponse)
def update_expression(
    expression_id: int,
    request: ExpressionUpdateRequest,
) -> ExpressionUpdateResponse:
    """增量更新表达方式。

    Args:
        expression_id: 表达方式 ID。
        request: 只包含需要更新字段的请求数据。

    Returns:
        ExpressionUpdateResponse: 更新结果和更新后的表达方式数据。
    """
    try:
        # 只更新提供的字段
        update_data = request.model_dump(exclude_unset=True)

        # 映射 API 字段名到数据库字段名
        if "chat_id" in update_data:
            update_data["session_id"] = require_existing_chat_id(update_data.pop("chat_id"))

        if not update_data:
            raise HTTPException(status_code=400, detail="未提供任何需要更新的字段")

        # 更新最后活跃时间
        update_data["last_active_time"] = datetime.now()

        # 执行更新
        with get_db_session() as session:
            db_expression = session.exec(select(Expression).where(col(Expression.id) == expression_id).limit(1)).first()
            if not db_expression:
                raise HTTPException(status_code=404, detail=f"未找到 ID 为 {expression_id} 的表达方式")
            if "situation" in update_data:
                db_expression.situation = update_data["situation"]
            if "style" in update_data:
                db_expression.style = update_data["style"]
            if "session_id" in update_data:
                db_expression.session_id = update_data["session_id"]
            db_expression.last_active_time = update_data["last_active_time"]
            session.add(db_expression)
            data = expression_to_response(db_expression, session)

        logger.info(f"表达方式已更新: ID={expression_id}, 字段: {list(update_data.keys())}")

        return ExpressionUpdateResponse(success=True, message=f"成功更新 {len(update_data)} 个字段", data=data)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"更新表达方式失败: {e}")
        raise HTTPException(status_code=500, detail=f"更新表达方式失败: {str(e)}") from e


@router.patch("/{expression_id}/review-status", response_model=ExpressionUpdateResponse)
def update_expression_review_status(
    expression_id: int,
    request: ExpressionReviewStatusRequest,
) -> ExpressionUpdateResponse:
    """切换表达方式的人工审核状态，不删除表达方式。"""

    try:
        with get_db_session() as session:
            db_expression = session.exec(select(Expression).where(col(Expression.id) == expression_id).limit(1)).first()
            if not db_expression:
                raise HTTPException(status_code=404, detail=f"未找到 ID 为 {expression_id} 的表达方式")

            db_expression.checked = request.approved
            db_expression.modified_by = ModifiedBy.USER if request.approved else None
            db_expression.last_active_time = datetime.now()
            session.add(db_expression)
            data = expression_to_response(db_expression, session)

        message = "已设为人工通过" if request.approved else "已设为拒绝"
        logger.info(f"表达方式审核状态已更新: ID={expression_id}, approved={request.approved}")
        return ExpressionUpdateResponse(success=True, message=message, data=data)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"更新表达方式审核状态失败: {e}")
        raise HTTPException(status_code=500, detail=f"更新表达方式审核状态失败: {str(e)}") from e


@router.delete("/{expression_id}", response_model=ExpressionDeleteResponse)
def delete_expression(expression_id: int) -> ExpressionDeleteResponse:
    """删除表达方式。

    Args:
        expression_id: 表达方式 ID。

    Returns:
        ExpressionDeleteResponse: 删除结果。
    """
    try:
        with get_db_session() as session:
            statement = select(Expression).where(col(Expression.id) == expression_id).limit(1)
            expression = session.exec(statement).first()

            if not expression:
                raise HTTPException(status_code=404, detail=f"未找到 ID 为 {expression_id} 的表达方式")

            # 记录删除信息
            situation = expression.situation

            session.exec(delete(Expression).where(col(Expression.id) == expression_id))

        logger.info(f"表达方式已删除: ID={expression_id}, situation={situation}")

        return ExpressionDeleteResponse(success=True, message=f"成功删除表达方式: {situation}")

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"删除表达方式失败: {e}")
        raise HTTPException(status_code=500, detail=f"删除表达方式失败: {str(e)}") from e


class BatchDeleteRequest(BaseModel):
    """批量删除请求"""

    ids: List[int]


@router.post("/batch/delete", response_model=ExpressionDeleteResponse)
def batch_delete_expressions(
    request: BatchDeleteRequest,
) -> ExpressionDeleteResponse:
    """批量删除表达方式。

    Args:
        request: 包含要删除表达方式 ID 列表的请求。

    Returns:
        ExpressionDeleteResponse: 批量删除结果。
    """
    try:
        if not request.ids:
            raise HTTPException(status_code=400, detail="未提供要删除的表达方式ID")

        # 查找所有要删除的表达方式
        with get_db_session() as session:
            statements = select(Expression.id).where(col(Expression.id).in_(request.ids))
            found_ids = list(session.exec(statements).all())

        # 检查是否有未找到的ID
        if not_found_ids := set(request.ids) - set(found_ids):
            logger.warning(f"部分表达方式未找到: {not_found_ids}")

        # 执行批量删除
        with get_db_session() as session:
            result = session.exec(delete(Expression).where(col(Expression.id).in_(found_ids)))
            deleted_count = result.rowcount or 0

        logger.info(f"批量删除了 {deleted_count} 个表达方式")

        return ExpressionDeleteResponse(success=True, message=f"成功删除 {deleted_count} 个表达方式")

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"批量删除表达方式失败: {e}")
        raise HTTPException(status_code=500, detail=f"批量删除表达方式失败: {str(e)}") from e


@router.get("/stats/summary")
def get_expression_stats(
    include_legacy: bool = Query(False, description="是否显示旧格式/非当前账号的表达方式"),
) -> Dict[str, Any]:
    """获取表达方式统计数据。

    Returns:
        Dict[str, Any]: 表达方式数量、近期新增和聊天分布统计。
    """
    try:
        with get_db_session() as session:
            visible_chat_ids = get_visible_expression_chat_ids(session, include_legacy)
            total_statement = apply_valid_expression_session_scope(select(Expression.id), visible_chat_ids)
            total = count_expressions(session, total_statement)

            if visible_chat_ids:
                chat_stats_statement = (
                    select(Expression.session_id, func.count())
                    .where(col(Expression.session_id).in_(visible_chat_ids))
                    .group_by(col(Expression.session_id))
                )
                chat_stats = {chat_id: count for chat_id, count in session.exec(chat_stats_statement).all() if chat_id}
            else:
                chat_stats = {}

            seven_days_ago = datetime.now() - timedelta(days=7)
            recent_statement = apply_valid_expression_session_scope(
                select(func.count())
                .select_from(Expression)
                .where(col(Expression.create_time).is_not(None), col(Expression.create_time) >= seven_days_ago),
                visible_chat_ids,
            )
            recent = session.exec(recent_statement).one()

        return {
            "success": True,
            "data": {
                "total": total,
                "recent_7days": recent,
                "chat_count": len(chat_stats),
                "top_chats": dict(sorted(chat_stats.items(), key=lambda x: x[1], reverse=True)[:10]),
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"获取统计数据失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取统计数据失败: {str(e)}") from e


# ============ 审核相关接口 ============


class ReviewStatsResponse(BaseModel):
    """审核统计响应"""

    total: int
    unchecked: int
    passed: int
    ai_checked: int
    user_checked: int


def apply_review_filter(statement: Any, filter_type: str) -> Any:
    """按审核状态过滤表达方式查询。"""
    if filter_type == "unchecked":
        return statement.where(col(Expression.checked).is_(False))
    if filter_type == "passed":
        return statement.where(col(Expression.checked).is_(True))
    if filter_type == "all":
        return statement
    return statement.where(col(Expression.id).is_(None))


def count_expressions(session: Any, statement: Any) -> int:
    """统计表达方式查询结果数量。"""
    return int(session.exec(select(func.count()).select_from(statement.subquery())).one() or 0)


@router.get("/review/stats", response_model=ReviewStatsResponse)
def get_review_stats() -> ReviewStatsResponse:
    """获取审核统计数据。

    Returns:
        ReviewStatsResponse: 审核统计数据。
    """
    try:
        with get_db_session() as session:
            total = count_expressions(session, select(Expression.id))
            unchecked = count_expressions(session, apply_review_filter(select(Expression.id), "unchecked"))
            passed = count_expressions(session, apply_review_filter(select(Expression.id), "passed"))
            ai_checked = count_expressions(
                session,
                select(Expression.id).where(
                    col(Expression.checked).is_(True),
                    col(Expression.modified_by) == ModifiedBy.AI,
                ),
            )
            user_checked = count_expressions(
                session,
                select(Expression.id).where(
                    col(Expression.checked).is_(True),
                    col(Expression.modified_by) == ModifiedBy.USER,
                ),
            )

        return ReviewStatsResponse(
            total=total,
            unchecked=unchecked,
            passed=passed,
            ai_checked=ai_checked,
            user_checked=user_checked,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"获取审核统计失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取审核统计失败: {str(e)}") from e


class ReviewListResponse(BaseModel):
    """审核列表响应"""

    success: bool
    total: int
    page: int
    page_size: int
    data: List[ExpressionResponse]


@router.get("/review/list", response_model=ReviewListResponse)
def get_review_list(
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(20, ge=1, le=100, description="每页数量"),
    filter_type: str = Query("unchecked", description="筛选类型: unchecked/passed/all"),
    order: str = Query("latest", description="排序方式: latest/random"),
    search: Optional[str] = Query(None, description="搜索关键词"),
    chat_id: Optional[str] = Query(None, description="聊天ID筛选"),
    exclude_ids: Optional[List[int]] = EXCLUDE_IDS_QUERY,
) -> ReviewListResponse:
    """获取待审核或已审核的表达方式列表。

    Args:
        page: 页码。
        page_size: 每页数量。
        filter_type: 筛选类型，可选 unchecked、passed 或 all。
        order: 排序方式，可选 latest 或 random。
        search: 搜索关键词。
        chat_id: 聊天 ID 筛选条件。
        exclude_ids: 需要排除的表达方式 ID。

    Returns:
        ReviewListResponse: 审核列表响应。
    """
    try:
        statement = apply_review_filter(select(Expression), filter_type)
        # all 不需要额外过滤

        # 搜索过滤
        if search:
            statement = statement.where(
                (col(Expression.situation).contains(search)) | (col(Expression.style).contains(search))
            )

        # 聊天ID过滤
        if chat_id:
            statement = statement.where(col(Expression.session_id) == chat_id)

        if exclude_ids:
            statement = statement.where(~col(Expression.id).in_(exclude_ids))

        if order != "random":
            # 排序：创建时间倒序
            statement = statement.order_by(
                case((col(Expression.create_time).is_(None), 1), else_=0),
                col(Expression.create_time).desc(),
            )

        with get_db_session() as session:
            count_statement = apply_review_filter(select(Expression.id), filter_type)
            if search:
                count_statement = count_statement.where(
                    (col(Expression.situation).contains(search)) | (col(Expression.style).contains(search))
                )
            if chat_id:
                count_statement = count_statement.where(col(Expression.session_id) == chat_id)
            if exclude_ids:
                count_statement = count_statement.where(~col(Expression.id).in_(exclude_ids))
            total = count_expressions(session, count_statement)

            offset = (
                random.randint(0, max(total - page_size, 0))
                if order == "random" and total > 0
                else (page - 1) * page_size
            )
            if order == "random":
                statement = statement.order_by(col(Expression.id))
            statement = statement.offset(offset).limit(page_size)

            expressions = session.exec(statement).all()
            chat_names = resolve_chat_display_names([expr.session_id or "" for expr in expressions], session)
            data = [expression_to_response(expr, session, chat_names) for expr in expressions]

        return ReviewListResponse(
            success=True,
            total=total,
            page=page,
            page_size=page_size,
            data=data,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"获取审核列表失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取审核列表失败: {str(e)}") from e


class BatchReviewItem(BaseModel):
    """批量审核项"""

    id: int
    approved: bool
    require_unchecked: bool = True  # 前端保留的来源标记，人工审核提交时不再阻断覆盖


class BatchReviewRequest(BaseModel):
    """批量审核请求"""

    items: List[BatchReviewItem]


class BatchReviewResultItem(BaseModel):
    """批量审核结果项"""

    id: int
    success: bool
    message: str


class BatchReviewResponse(BaseModel):
    """批量审核响应"""

    success: bool
    total: int
    succeeded: int
    failed: int
    results: List[BatchReviewResultItem]


@router.get("/review/logs", response_model=ExpressionReviewLogListResponse)
def get_expression_review_logs(
    limit: int = Query(50, ge=1, le=200, description="返回最近多少条 AI 审核记录"),
    passed: Optional[bool] = Query(None, description="按 AI 审核是否通过筛选"),
    chat_id: Optional[str] = Query(None, description="按聊天流 ID 筛选"),
) -> ExpressionReviewLogListResponse:
    """查看最近的表达方式 AI 审核记录。"""

    try:
        normalized_chat_id = str(chat_id or "").strip() or None
        log_entries = get_recent_ai_review_logs(limit=limit, passed=passed, session_id=normalized_chat_id)
        with get_db_session() as session:
            chat_names = resolve_chat_display_names(
                [str(entry.get("session_id") or "").strip() for entry in log_entries],
                session,
            )
            data = [review_log_to_response(entry, session, chat_names) for entry in log_entries]
        return ExpressionReviewLogListResponse(total=len(data), data=data)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"获取表达方式 AI 审核日志失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取表达方式 AI 审核日志失败: {str(e)}") from e


@router.post("/review/logs/{review_log_id}/approve", response_model=ExpressionReviewLogApproveResponse)
def approve_expression_review_log(review_log_id: str) -> ExpressionReviewLogApproveResponse:
    """将 AI 审核日志中的表达方式设为人工审核通过，必要时从日志恢复记录。"""

    try:
        review_log = get_ai_review_log(review_log_id)
        if not review_log:
            raise HTTPException(status_code=404, detail=f"未找到审核日志: {review_log_id}")

        session_id = require_non_empty_chat_id(review_log.get("session_id"))
        situation = str(review_log.get("situation") or "").strip()
        style = str(review_log.get("style") or "").strip()
        if not situation or not style:
            raise HTTPException(status_code=400, detail="审核日志缺少表达方式内容，无法恢复")

        current_time = datetime.now()
        expression_id = parse_optional_int(review_log.get("expression_id"))
        created = False

        with get_db_session() as session:
            db_expression = None
            if expression_id is not None:
                db_expression = session.exec(select(Expression).where(col(Expression.id) == expression_id).limit(1)).first()

            if db_expression is None:
                db_expression = session.exec(
                    select(Expression)
                    .where(
                        col(Expression.session_id) == session_id,
                        col(Expression.situation) == situation,
                        col(Expression.style) == style,
                    )
                    .limit(1)
                ).first()

            if db_expression is None:
                db_expression = Expression(
                    situation=situation,
                    style=style,
                    content_list=json.dumps([situation], ensure_ascii=False),
                    count=1,
                    last_active_time=current_time,
                    create_time=current_time,
                    session_id=session_id,
                    checked=True,
                    modified_by=ModifiedBy.USER,
                )
                created = True
            else:
                db_expression.checked = True
                db_expression.modified_by = ModifiedBy.USER
                db_expression.last_active_time = current_time

            session.add(db_expression)
            session.flush()
            session.refresh(db_expression)
            restored_expression_id = db_expression.id
            data = expression_to_response(db_expression, session)

        if restored_expression_id is None:
            raise HTTPException(status_code=500, detail="表达方式恢复后缺少 ID")

        append_manual_rescue_log(review_log_id=review_log_id, expression_id=restored_expression_id)
        message = "已从 AI 审核日志救回表达方式并设为人工通过" if created else "已设为人工审核通过"
        logger.info(
            f"表达方式审核日志已人工通过: review_log_id={review_log_id}, "
            f"expression_id={restored_expression_id}, session_id={session_id}"
        )
        return ExpressionReviewLogApproveResponse(message=message, data=data)

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"从表达方式 AI 审核日志恢复失败: {e}")
        raise HTTPException(status_code=500, detail=f"从表达方式 AI 审核日志恢复失败: {str(e)}") from e


@router.post("/review/batch", response_model=BatchReviewResponse)
def batch_review_expressions(
    request: BatchReviewRequest,
) -> BatchReviewResponse:
    """批量审核表达方式。

    Args:
        request: 批量审核请求。

    Returns:
        BatchReviewResponse: 每条表达方式的审核结果。
    """
    try:
        if not request.items:
            raise HTTPException(status_code=400, detail="未提供要审核的表达方式")

        results: List[BatchReviewResultItem] = []
        succeeded = 0
        failed = 0
        requested_ids = list(dict.fromkeys(item.id for item in request.items))
        current_time = datetime.now()

        with get_db_session() as session:
            expressions_by_id = {
                expression.id: expression
                for expression in session.exec(select(Expression).where(col(Expression.id).in_(requested_ids))).all()
                if expression.id is not None
            }
            ids_to_delete: set[int] = set()

            for item in request.items:
                db_expression = expressions_by_id.get(item.id)
                if db_expression is None:
                    results.append(
                        BatchReviewResultItem(id=item.id, success=False, message=f"未找到 ID 为 {item.id} 的表达方式")
                    )
                    failed += 1
                    continue

                if not item.approved:
                    expressions_by_id.pop(item.id, None)
                    ids_to_delete.add(item.id)
                else:
                    db_expression.checked = True
                    db_expression.modified_by = ModifiedBy.USER
                    db_expression.last_active_time = current_time
                    session.add(db_expression)

                results.append(
                    BatchReviewResultItem(id=item.id, success=True, message="通过" if item.approved else "拒绝并删除")
                )
                succeeded += 1

            if ids_to_delete:
                session.exec(delete(Expression).where(col(Expression.id).in_(ids_to_delete)))

        logger.info(f"批量审核完成: 成功 {succeeded}, 失败 {failed}")

        return BatchReviewResponse(
            success=True, total=len(request.items), succeeded=succeeded, failed=failed, results=results
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.exception(f"批量审核失败: {e}")
        raise HTTPException(status_code=500, detail=f"批量审核失败: {str(e)}") from e
