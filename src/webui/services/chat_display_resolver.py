"""expression 与 jargon 共用的聊天流批量查询。

展示名回退文案两边不一致，留在各自路由里。这里只提供同构的批量读取、
存在性校验、共享组全局标记、空值置后排序、计数和分页偏移。
"""

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from fastapi import HTTPException
from sqlalchemy import case, func
from sqlmodel import col, select

from src.common.database.database_model import ChatSession, Messages

GLOBAL_SHARING_RULE: Dict[str, str] = {"platform": "*", "item_id": "*", "rule_type": "all"}


def unique_session_ids(session_ids: Iterable[Optional[str]]) -> List[str]:
    """按出现顺序去重，丢掉空 ID。"""

    return list(dict.fromkeys(session_id for session_id in session_ids if session_id))


def display_name_from_message(message: Any) -> Optional[str]:
    """从一条消息解析群名或「xxx的私聊」。没有可用身份时返回 None。"""

    if message.group_id:
        return message.group_name or f"群聊{message.group_id}"
    private_name = message.user_cardname or message.user_nickname or (
        f"用户{message.user_id}" if message.user_id else None
    )
    return f"{private_name}的私聊" if private_name else None


def latest_message_display_name(session_id: str, db_session: Any) -> Optional[str]:
    """读取单个聊天流最新一条消息上的展示名。"""

    message = db_session.exec(
        select(Messages)
        .where(col(Messages.session_id) == session_id)
        .order_by(col(Messages.timestamp).desc())
        .limit(1)
    ).first()
    return display_name_from_message(message) if message else None


def batch_latest_message_display_names(session_ids: Sequence[Optional[str]], db_session: Any) -> Dict[str, str]:
    """一次取回各聊天流最新消息上的展示名。空列表不查询。

    同一时间戳多行时保留先读到且能解析出名称的那条。
    """

    ordered_ids = unique_session_ids(session_ids)
    if not ordered_ids:
        return {}

    latest = (
        select(Messages.session_id, func.max(Messages.timestamp).label("latest_timestamp"))
        .where(col(Messages.session_id).in_(ordered_ids))
        .group_by(Messages.session_id)
        .subquery()
    )
    statement = select(Messages).join(
        latest,
        (col(Messages.session_id) == latest.c.session_id) & (col(Messages.timestamp) == latest.c.latest_timestamp),
    )
    resolved: Dict[str, str] = {}
    for message in db_session.exec(statement).all():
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


def batch_latest_message_times(session_ids: Iterable[Optional[str]], db_session: Any) -> Dict[str, Any]:
    """一次取回各聊天流最新消息时间。空列表不查询。"""

    ordered_ids = unique_session_ids(session_ids)
    if not ordered_ids:
        return {}
    return dict(
        db_session.exec(
            select(Messages.session_id, func.max(Messages.timestamp))
            .where(col(Messages.session_id).in_(ordered_ids))
            .group_by(col(Messages.session_id))
        ).all()
    )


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
