"""Maisaka Planner-only 模式策略。"""

from typing import List, Sequence

from src.chat.message_receive.message import SessionMessage
from src.common.prompt_i18n import load_prompt
from src.maisaka.context.messages import (
    LLMContextMessage,
    ReplyDeliveryFailureMessage,
    SessionBackedMessage,
    ToolResultMessage,
)


def build_consecutive_wait_reminders(consecutive_wait_count: int) -> List[str]:
    """连续等待三次后，在每轮请求尾部提醒，直到其他操作重置计数。"""

    if consecutive_wait_count < 3:
        return []
    return [load_prompt("maisaka_wait_reminder").strip()]


def is_repeated_blocked_request(history: Sequence[LLMContextMessage], current: SessionMessage) -> bool:
    """判断同一用户是否用新的 @ 消息重发了上次未能回复的请求。"""
    if (
        not current.is_at
        or current.is_notify
        or not current.message_id
        or not (current.processed_plain_text or "").strip()
    ):
        return False
    blocked_id = None
    for entry in reversed(history):
        if isinstance(entry, ReplyDeliveryFailureMessage):
            if not entry.blocked_reply_target_id:
                return False
            blocked_id = blocked_id or entry.blocked_reply_target_id
        elif isinstance(entry, ToolResultMessage) and entry.tool_name == "reply":
            # 部分送达也会返回失败。只有未执行等没有投递结果的回执可以跳过。
            if entry.success or entry.metadata.get("partial_delivery"):
                return False
            blocked_id = blocked_id or entry.metadata.get("blocked_reply_target_id")
        if not isinstance(entry, SessionBackedMessage):
            continue
        previous = entry.original_message
        if previous is current or previous.is_notify:
            continue
        return (
            entry.source_kind == "user"
            and previous.is_at
            and previous.message_id == blocked_id
            and previous.message_id != current.message_id
            and previous.session_id == current.session_id
            and previous.message_info.user_info.user_id == current.message_info.user_info.user_id
            and previous.processed_plain_text == current.processed_plain_text
        )
    return False
