"""聊天、推理、表达、黑话和记忆管理页面共用的聊天流批量查询与展示名解析。

统一会话展示名与最新消息回退规则，同时提供同构的批量读取、
存在性校验、共享组全局标记、空值置后排序、计数和分页偏移。
"""

from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from fastapi import HTTPException
from sqlalchemy import DateTime, case, func, text
from sqlmodel import col, select
import json

from src.common.database.database_model import ChatSession

GLOBAL_SHARING_RULE: Dict[str, str] = {"platform": "*", "item_id": "*", "rule_type": "all"}


def unique_session_ids(session_ids: Iterable[Optional[str]]) -> List[str]:
    """按出现顺序去重，丢掉空 ID。"""

    return list(dict.fromkeys(session_id for session_id in session_ids if session_id))


def display_name_from_message(message: Any) -> Optional[str]:
    """从一条消息解析群名或「xxx的私聊」。没有可用身份时返回 None。"""

    if message.group_id:
        group_name = str(message.group_name or "").strip()
        return group_name or f"群聊{message.group_id}"
    private_name = str(
        message.user_cardname or message.user_nickname or (f"用户{message.user_id}" if message.user_id else "")
    ).strip()
    return f"{private_name}的私聊" if private_name else None


def session_display_name(
    chat_session: Any,
    *,
    latest_identity: Optional[Mapping[str, Optional[str]]] = None,
    max_fallback_length: Optional[int] = None,
) -> str:
    """统一从会话记录与可选最新消息身份解析聊天流展示名称。

    群聊会话只接受带群聊身份的消息补齐名称，避免发送侧消息缺少群信息时退化为私聊名。
    """

    if chat_session.group_id:
        if latest_identity and str(latest_identity.get("group_id") or "").strip():
            group_name = str(latest_identity.get("group_name") or "").strip()
            if group_name:
                return group_name
        group_name = str(chat_session.group_name or "").strip()
        if group_name:
            return group_name
        return f"群聊{chat_session.group_id}"

    if latest_identity and not str(latest_identity.get("group_id") or "").strip():
        private_name = str(
            latest_identity.get("user_cardname")
            or latest_identity.get("user_nickname")
            or (f"用户{latest_identity.get('user_id')}" if latest_identity.get("user_id") else "")
        ).strip()
        if private_name:
            return f"{private_name}的私聊"

    private_name = str(
        chat_session.user_cardname
        or chat_session.user_nickname
        or (f"用户{chat_session.user_id}" if chat_session.user_id else "")
    ).strip()
    if private_name:
        return f"{private_name}的私聊"

    session_id = str(chat_session.session_id or "").strip()
    return session_id[:max_fallback_length] if max_fallback_length else session_id


def session_needs_latest_message_name(chat_session: Any) -> bool:
    """判断会话记录本身是否缺少可用展示名，需要回查最新消息补齐。"""

    if chat_session.group_id:
        return not str(chat_session.group_name or "").strip()
    return not str(
        chat_session.user_cardname
        or chat_session.user_nickname
        or (f"用户{chat_session.user_id}" if chat_session.user_id else "")
    ).strip()


def resolve_chat_display_names(
    chat_ids: Sequence[Optional[str]],
    chat_manager: Any,
    db_session: Optional[Any] = None,
) -> Dict[str, str]:
    """批量解析聊天流显示名：优先内存会话名，其次最新消息，最后会话记录回退。"""

    unique_ids = unique_session_ids(chat_ids)
    resolved: Dict[str, str] = {}
    pending: List[str] = []
    for chat_id in unique_ids:
        name = chat_manager.get_session_name(chat_id)
        if name:
            resolved[chat_id] = name
        else:
            pending.append(chat_id)

    if pending and db_session is not None:
        named = batch_latest_message_display_names(pending, db_session)
        resolved.update(named)
        pending = [chat_id for chat_id in pending if chat_id not in named]

    for chat_id in pending:
        session = chat_manager.get_session_by_session_id(chat_id)
        resolved[chat_id] = session_display_name(session) if session is not None else chat_id
    return resolved


# 在 (session_id, timestamp) 索引末端定位最新消息。同一时间取最大的主键，
# 与历史消息列表的排序保持一致。一次绑定整个会话集合，不随会话数增加 SQL 次数。
_LATEST_MESSAGE_FROM = """
    FROM json_each(:ids) AS target
    JOIN mai_messages AS m ON m.id = (
        SELECT id FROM mai_messages WHERE session_id = target.value
        ORDER BY timestamp DESC, id DESC LIMIT 1
    )
"""
_LATEST_TIMES = text("SELECT m.session_id, m.timestamp " + _LATEST_MESSAGE_FROM).columns(timestamp=DateTime)
_IDENTITY_COLUMNS = "m.session_id, m.group_id, m.group_name, m.user_id, m.user_cardname, m.user_nickname"
_LATEST_IDENTITIES = text("SELECT " + _IDENTITY_COLUMNS + _LATEST_MESSAGE_FROM)
# 名称解析需要保留同一最新时刻的其他候选，部分平台的发送侧记录缺少身份信息。
_LATEST_NAME_CANDIDATES = text(
    "SELECT "
    + _IDENTITY_COLUMNS
    + """
    FROM json_each(:ids) AS target
    JOIN mai_messages AS m ON m.session_id = target.value AND m.timestamp = (
        SELECT timestamp FROM mai_messages WHERE session_id = target.value ORDER BY timestamp DESC LIMIT 1
    )
    ORDER BY m.id DESC
    """
)


def batch_latest_message_identities(
    session_ids: Iterable[Optional[str]], db_session: Any
) -> Dict[str, Dict[str, Optional[str]]]:
    """仅取每个会话的最新消息身份字段，不加载正文和媒体。"""
    ids = unique_session_ids(session_ids)
    if not ids:
        return {}
    rows = db_session.connection().execute(_LATEST_IDENTITIES, {"ids": json.dumps(ids)})
    return {
        row.session_id: {
            "group_id": row.group_id,
            "group_name": row.group_name,
            "user_id": row.user_id,
            "user_cardname": row.user_cardname,
            "user_nickname": row.user_nickname,
        }
        for row in rows
    }


def latest_message_display_name(session_id: str, db_session: Any) -> Optional[str]:
    """读取单个聊天流最新一条消息上的展示名。"""
    return batch_latest_message_display_names([session_id], db_session).get(session_id)


def batch_latest_message_display_names(session_ids: Sequence[Optional[str]], db_session: Any) -> Dict[str, str]:
    """一次取回各聊天流最新消息上的展示名。空列表不查询。

    同一时间戳多行时按主键倒序保留首个能解析的名称。
    """
    ids = unique_session_ids(session_ids)
    if not ids:
        return {}
    resolved: Dict[str, str] = {}
    rows = db_session.connection().execute(_LATEST_NAME_CANDIDATES, {"ids": json.dumps(ids)})
    for message in rows:
        if message.session_id in resolved:
            continue
        if name := display_name_from_message(message):
            resolved[message.session_id] = name
    return resolved


def load_chat_sessions(session_ids: Sequence[Optional[str]], db_session: Any) -> Dict[str, ChatSession]:
    """按 session_id IN (...) 一次取回会话记录。空列表不查询。"""

    ordered_ids = unique_session_ids(session_ids)
    if not ordered_ids:
        return {}
    rows = db_session.exec(select(ChatSession).where(col(ChatSession.session_id).in_(ordered_ids))).all()
    return {row.session_id: row for row in rows}


def batch_latest_message_times(session_ids: Iterable[Optional[str]], db_session: Any) -> Dict[str, datetime]:
    """一次取回各聊天流最新消息时间。空列表不查询。"""
    ids = unique_session_ids(session_ids)
    if not ids:
        return {}
    return dict(db_session.connection().execute(_LATEST_TIMES, {"ids": json.dumps(ids)}).all())


def require_known_chat_id(chat_id: Optional[str], chat_manager: Any) -> str:
    """校验资源归属的聊天流 ID 必须是真实存在的会话。"""

    normalized_chat_id = str(chat_id or "").strip()
    if not normalized_chat_id:
        raise HTTPException(status_code=400, detail="缺少聊天流 ID")
    if chat_manager.get_existing_session_by_session_id(normalized_chat_id) is None:
        raise HTTPException(status_code=400, detail=f"聊天流不存在: {normalized_chat_id}")
    return normalized_chat_id


def sharing_group_is_global(rules: Iterable[Mapping[str, Any]]) -> bool:
    """共享组规则里是否包含全局标记。"""

    return any(rule == GLOBAL_SHARING_RULE for rule in rules)


def session_route_fields(chat_session: Optional[Any]) -> Tuple[Optional[str], Optional[str], Optional[str], bool]:
    """从真实会话记录取出平台、账号、目标号和是否群聊。没有记录时全部为空。"""

    if chat_session is None:
        return None, None, None, False
    return (
        chat_session.platform,
        chat_session.account_id,
        chat_session.group_id or chat_session.user_id,
        bool(chat_session.group_id),
    )


def nulls_last_order(sort_column: Any, row_id: Any, *, ascending: bool) -> List[Any]:
    """空排序值放最后，再用行 ID 保证分页稳定。"""

    return [
        case((sort_column.is_(None), 1), else_=0),
        sort_column.asc() if ascending else sort_column.desc(),
        row_id.asc() if ascending else row_id.desc(),
    ]


def count_rows(session: Any, statement: Any) -> int:
    """统计语句结果行数。空结果按 0。"""

    return int(session.exec(select(func.count()).select_from(statement.subquery())).one() or 0)


def page_offset(page: int, page_size: int) -> int:
    """把 1 起的页码换成 SQL OFFSET。"""

    return (page - 1) * page_size
