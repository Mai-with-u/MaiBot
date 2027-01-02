from typing import TYPE_CHECKING, Any, Optional

import asyncio

from .heartflow_manager import ChatPausedError, HeartflowPolicyDeniedError, heartflow_manager
from src.chat.message_receive.chat_manager import chat_manager

# from src.chat.utils.chat_message_builder import replace_user_references
from src.common.utils.utils_message import MessageUtils
from src.common.logger import get_logger
from src.core.bot_mute import bot_mute_manager
from src.core.chat_pause import chat_pause_state
from src.person_info.person_info import Person
from src.platform_io.dedupe import mark_inbound_consumed

if TYPE_CHECKING:
    from src.chat.message_receive.message import SessionMessage
    from src.maisaka.runtime import MaisakaHeartFlowChatting

logger = get_logger("chat")


def _is_runtime_stopped(chat: Any) -> bool:
    """判断获取到的心流运行时是否已停止或正在停止。"""
    return getattr(chat, "stop_pending", False) is True or getattr(chat, "_running", True) is False


def _is_chat_silenced(session_id: str, is_group: bool) -> bool:
    """判断会话当前是否因人工暂停或群禁言而处于静默状态。"""
    return chat_pause_state.is_paused(session_id, is_group) or bot_mute_manager.is_muted(session_id)


async def store_inbound_message(message: "SessionMessage") -> None:
    """写库线程提交后才确认消费。取消分发时等事务结束，避免重投与旧事务并发。"""
    write = asyncio.create_task(MessageUtils.store_message_to_db_async(message))
    try:
        await asyncio.shield(write)
    except asyncio.CancelledError:
        await write
        mark_inbound_consumed()
        raise
    mark_inbound_consumed()


class HeartFCMessageReceiver:
    """心流处理器，负责处理接收到的消息并计算兴趣度"""

    def __init__(self):
        pass

    @staticmethod
    async def _acquire_chat_runtime(session_id: str) -> Optional["MaisakaHeartFlowChatting"]:
        try:
            return await heartflow_manager.get_or_create_heartflow_chat(session_id)
        except (ChatPausedError, HeartflowPolicyDeniedError) as exc:
            logger.debug(f"当前会话仅接收消息: session_id={session_id} 原因={exc}")
            return None

    async def process_message(self, message: "SessionMessage"):
        """处理接收到的原始消息数据

        主要流程:
        1. 消息解析与初始化
        2. 消息缓冲处理
        3. 过滤检查
        4. 兴趣度计算
        5. 关系处理

        Args:
            message: SessionMessage对象，包含原始消息数据和相关信息
        """
        try:
            # 1. 消息解析与初始化
            userinfo = message.message_info.user_info
            group_info = message.message_info.group_info
            if userinfo is None or message.platform is None:
                raise ValueError("message userinfo or platform is missing")
            if userinfo.user_id is None or userinfo.user_nickname is None:
                raise ValueError("message userinfo id or nickname is missing")
            user_id = userinfo.user_id
            nickname = userinfo.user_nickname

            # 2. 计算at信息 （现在转移给Adapter完成）
            # is_mentioned, is_at, reply_probability_boost = is_mentioned_bot_in_message(message)
            # # print(f"is_mentioned: {is_mentioned}, is_at: {is_at}, reply_probability_boost: {reply_probability_boost}")
            # message.is_mentioned = is_mentioned
            # message.is_at = is_at

            chat = await self._acquire_chat_runtime(message.session_id)
            await store_inbound_message(message)  # 存储消息到数据库
            if chat is not None and _is_runtime_stopped(chat):
                chat = await self._acquire_chat_runtime(message.session_id)
            if chat is not None and not _is_chat_silenced(message.session_id, chat.chat_stream.is_group_session):
                try:
                    await chat.register_message(message)
                except RuntimeError:
                    if not _is_runtime_stopped(chat):
                        raise
                    chat = await self._acquire_chat_runtime(message.session_id)
                    if chat is not None and not _is_chat_silenced(
                        message.session_id, chat.chat_stream.is_group_session
                    ):
                        await chat.register_message(message)
            from src.services.memory_flow_service import memory_automation_service

            await memory_automation_service.on_incoming_message(message)

            # 3. 日志记录
            # 官方平台事件可能不带群名，使用已登记会话中的真实名称，与 Maisaka 日志保持一致。
            mes_name = chat_manager.get_session_name(message.session_id) or ("群聊" if group_info else "私聊")

            # TODO: 修复引用格式替换
            # # 应用用户引用格式替换，将回复<aaa:bbb>和@<aaa:bbb>格式转换为可读格式
            # processed_plain_text = replace_user_references(
            #     processed_text, message.message_info.platform, replace_bot_name=True
            # )
            # # if not processed_plain_text:
            # # print(message)

            # INFO 保留单行预览，长链接和多行消息的完整正文留在 DEBUG。
            message_text = message.processed_plain_text or ""
            preview = " ".join(message_text.split())
            if len(preview) > 200:
                preview = f"{preview[:200]}…（共{len(message_text)}字，已截断）"
            logger.info(f"[{mes_name}] {userinfo.user_nickname}: {preview}")
            if preview != message_text:
                logger.debug(f"[{mes_name}] {userinfo.user_nickname} 完整消息: {message_text}")

            # 如果是群聊，获取群号和群昵称
            group_id = None
            group_nick_name = None
            if group_info:
                group_id = group_info.group_id
                group_nick_name = userinfo.user_cardname

            if not Person.has_unchanged_registration(
                platform=message.platform,
                user_id=user_id,
                nickname=nickname,
                group_id=group_id,
                group_nick_name=group_nick_name,
            ):
                await asyncio.to_thread(
                    Person.register_person,
                    message.platform,
                    user_id,
                    nickname,
                    group_id,
                    group_nick_name,
                )

        except Exception as exc:
            exc.add_note(f"心流处理失败: session_id={message.session_id} message_id={message.message_id}")
            raise
