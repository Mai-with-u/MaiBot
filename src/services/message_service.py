"""消息服务模块。"""

from datetime import datetime
from typing import List, Optional

from sqlmodel import col, select

from src.chat.message_receive.message import SessionMessage
from src.common.data_models.message_component_data_model import (
    AtComponent,
    DictComponent,
    EmojiComponent,
    FileComponent,
    ForwardNodeComponent,
    ImageComponent,
    ReplyComponent,
    StandardMessageComponents,
    TextComponent,
    VoiceComponent,
)
from src.common.data_models.tool_record_data_model import MaiToolRecord
from src.common.database.database import get_db_session
from src.common.database.database_model import ToolRecord
from src.common.message_repository import count_messages, find_messages
from src.common.utils.math_utils import translate_timestamp_to_human_readable
from src.common.utils.utils_action import ActionUtils
from src.config.config import global_config


def _contains_reply_components(components: List[StandardMessageComponents]) -> bool:
    return any(
        isinstance(component, ReplyComponent)
        or (
            isinstance(component, ForwardNodeComponent)
            and any(_contains_reply_components(node.content) for node in component.forward_components)
        )
        for component in components
    )


def _render_without_reply_components(
    message: SessionMessage,
    components: List[StandardMessageComponents],
    depth: int = 0,
) -> str:
    """只渲染自己的消息组件，不解析引用原文，也不重新执行媒体识别。"""
    parts: List[str] = []
    for component in components:
        if isinstance(component, ReplyComponent):
            continue
        if isinstance(component, TextComponent):
            parts.append(component.text)
        elif isinstance(component, (ImageComponent, EmojiComponent, VoiceComponent)):
            parts.append(component.content)
        elif isinstance(component, AtComponent):
            target_name = component.target_user_cardname or component.target_user_nickname or component.target_user_id
            parts.append(f"@{target_name}")
        elif isinstance(component, FileComponent):
            parts.append(component.to_plain_text())
        elif isinstance(component, DictComponent):
            parts.append(message.process_dict_component(component))
        elif isinstance(component, ForwardNodeComponent):
            nodes: List[str] = []
            for node in component.forward_components:
                sender = node.user_cardname or node.user_nickname or node.user_id or "未知用户"
                body = _render_without_reply_components(message, node.content, depth + 1)
                nodes.append(f"{'-' * (depth + 1) * 2} 【{sender}】: {body}")
            parts.append("【合并转发消息: \n" + "\n".join(nodes) + "\n】")
        else:
            raise NotImplementedError(f"暂时不支持的消息组件类型: {type(component)}")
    return " ".join(parts)


def _build_readable_line(
    message: SessionMessage,
    *,
    replace_bot_name: bool,
    timestamp_mode: Optional[str],
    include_reply_components: bool = True,
) -> str:
    plain_text = (message.processed_plain_text or "").strip()
    if not include_reply_components and _contains_reply_components(message.raw_message.components):
        plain_text = _render_without_reply_components(message, message.raw_message.components).strip()
    if replace_bot_name and global_config.bot.nickname:
        plain_text = plain_text.replace(global_config.bot.nickname, "你")
    user_name = (
        message.message_info.user_info.user_cardname
        or message.message_info.user_info.user_nickname
        or message.message_info.user_info.user_id
    )
    prefix: List[str] = []
    if timestamp_mode:
        prefix.append(f"[{translate_timestamp_to_human_readable(message.timestamp.timestamp(), mode=timestamp_mode)}]")
    prefix.append(f"{user_name}说：")
    return " ".join(prefix) + plain_text


def get_messages_by_time(
    start_time: float, end_time: float, limit: int = 0, limit_mode: str = "latest", filter_mai: bool = False
) -> List[SessionMessage]:
    if limit < 0:
        raise ValueError("limit 不能为负数")
    return find_messages(
        start_time=start_time,
        end_time=end_time,
        limit=limit,
        limit_mode=limit_mode,
        filter_bot=filter_mai,
    )


def get_messages_by_time_in_chat(
    chat_id: str,
    start_time: float,
    end_time: float,
    limit: int = 0,
    limit_mode: str = "latest",
    filter_mai: bool = False,
    filter_command: bool = False,
    filter_intercept_message_level: Optional[int] = None,
) -> List[SessionMessage]:
    if limit < 0:
        raise ValueError("limit 不能为负数")
    if not chat_id:
        raise ValueError("chat_id 不能为空")
    return find_messages(
        session_id=chat_id,
        start_time=start_time,
        end_time=end_time,
        limit=limit,
        limit_mode=limit_mode,
        filter_bot=filter_mai,
        filter_command=filter_command,
        filter_intercept_message_level=filter_intercept_message_level,
    )


def get_message_by_id(message_id: str, chat_id: Optional[str] = None) -> Optional[SessionMessage]:
    """按消息 ID 查询单条消息，可选限定会话。"""

    normalized_message_id = message_id.strip()
    if not normalized_message_id:
        raise ValueError("message_id 不能为空")

    normalized_chat_id = chat_id.strip() if chat_id else ""
    messages = find_messages(
        session_id=normalized_chat_id or None,
        message_id=normalized_message_id,
        limit=1,
        limit_mode="latest",
    )
    return messages[0] if messages else None


# =============================================================================
# 消息计数函数
# =============================================================================


def count_new_messages(chat_id: str, start_time: float = 0.0, end_time: Optional[float] = None) -> int:
    if not chat_id:
        raise ValueError("chat_id 不能为空")
    return count_messages(session_id=chat_id, after_time=start_time, end_time=end_time)


# =============================================================================
# 消息格式化函数
# =============================================================================


def build_readable_messages(
    messages: List[SessionMessage],
    replace_bot_name: bool = True,
    timestamp_mode: str = "relative",
    read_mark: float = 0.0,
    truncate: bool = False,
    show_actions: bool = False,
    *,
    group_dates: bool = False,
    include_reply_components: bool = True,
) -> str:
    if group_dates and timestamp_mode != "normal":
        raise ValueError("按日期分组时必须使用 normal 固定时间模式")
    lines: List[str] = []
    unread_mark_added = False
    current_date = ""
    for message in messages:
        if read_mark and not unread_mark_added and message.timestamp.timestamp() > read_mark:
            lines.append("--- 以上消息是你已经看过，请关注以下未读的新消息 ---")
            unread_mark_added = True
        # 日期仅在变化时输出一次；跨天仍保留日期边界，每条消息使用固定时分秒。
        if group_dates:
            message_date = message.timestamp.strftime("%Y-%m-%d")
            if message_date != current_date:
                lines.append(f"日期：{message_date}")
                current_date = message_date
        line = _build_readable_line(
            message,
            replace_bot_name=replace_bot_name,
            timestamp_mode="normal_no_ymd" if group_dates else timestamp_mode,
            include_reply_components=include_reply_components,
        )
        if truncate and len(line) > 200:
            line = f"{line[:200]}......（内容太长了）"
        lines.append(line)
    if show_actions and messages:
        if action_lines := ActionUtils.build_readable_action_records(
            get_actions_by_timestamp_with_chat(
                messages[0].session_id,
                messages[0].timestamp.timestamp(),
                messages[-1].timestamp.timestamp(),
            ),
            "relative",
        ):
            lines.append(action_lines)
    return "\n".join(lines)


def get_actions_by_timestamp_with_chat(
    chat_id: str,
    timestamp_start: float,
    timestamp_end: float,
    limit: Optional[int] = None,
) -> List[MaiToolRecord]:
    with get_db_session() as session:
        statement = (
            select(ToolRecord)
            .where(col(ToolRecord.session_id) == chat_id)
            .where(col(ToolRecord.timestamp) >= datetime.fromtimestamp(timestamp_start))
            .where(col(ToolRecord.timestamp) <= datetime.fromtimestamp(timestamp_end))
            .order_by(col(ToolRecord.timestamp))
        )
        if limit is not None:
            statement = statement.limit(limit)
        return [MaiToolRecord.from_db_instance(item) for item in session.exec(statement).all()]
