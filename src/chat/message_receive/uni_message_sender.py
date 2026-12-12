from rich.traceback import install
from typing import Any, Optional, Tuple

import asyncio
import traceback

from src.chat.utils.utils import truncate_message
from src.common.logger import get_logger
from src.common.message_server.api import get_global_api
from src.webui.routers.chat.serializers import serialize_message_sequence

from .message import SessionMessage

install(extra_lines=3)

logger = get_logger("sender")

# WebUI 聊天室的消息广播器（延迟导入避免循环依赖）
_webui_chat_broadcaster: Optional[Tuple[Any, Optional[str], Optional[str]]] = None

# 虚拟群 ID 前缀（与 chat_routes.py 保持一致）
VIRTUAL_GROUP_ID_PREFIX = "webui_virtual_group_"


# TODO: 重构完成后完成webui相关
def get_webui_chat_broadcaster() -> Tuple[Any, Optional[str], Optional[str]]:
    """获取 WebUI 聊天室广播器。

    Returns:
        Tuple[Any, Optional[str], Optional[str]]: ``(chat_manager, platform_name, default_group_id)`` 三元组；
        若 WebUI 相关模块不可用，则元素会退化为 ``None``。
    """
    global _webui_chat_broadcaster
    if _webui_chat_broadcaster is None:
        try:
            from src.webui.routers.chat import INTERNAL_CHAT_PLATFORM, chat_manager

            # 默认不再强制虚拟群聊；WebUI 默认走私聊频道，需要的话由调用者传入虚拟群 ID。
            _webui_chat_broadcaster = (chat_manager, INTERNAL_CHAT_PLATFORM, None)
        except ImportError:
            _webui_chat_broadcaster = (None, None, None)
    return _webui_chat_broadcaster


def is_webui_virtual_group(group_id: str) -> bool:
    """检查是否是 WebUI 虚拟群。

    Args:
        group_id: 待判断的群 ID。

    Returns:
        bool: 若群 ID 属于 WebUI 虚拟群则返回 ``True``。
    """
    return bool(group_id) and group_id.startswith(VIRTUAL_GROUP_ID_PREFIX)


async def send_prepared_message_to_platform(message: SessionMessage, show_log: bool = True) -> bool:
    """发送一条已完成预处理的消息到底层平台。

    发送顺序为：
    1. WebUI 特殊链路
    2. 旧版 ``maim_message`` / API Server 链路

    Args:
        message: 已经完成回复组件注入、文本处理等预处理的消息对象。
        show_log: 是否输出发送成功日志。

    Returns:
        bool: 是否最终发送成功。
    """
    message_preview = truncate_message(message.processed_plain_text or "", max_length=200)
    platform = message.platform
    group_info = message.message_info.group_info
    group_id = group_info.group_id if group_info is not None else ""

    try:
        # 检查是否是 WebUI 平台的消息，或者是 WebUI 虚拟群的消息
        chat_manager, webui_platform, default_group_id = get_webui_chat_broadcaster()
        is_webui_message = (platform in {"webui", webui_platform}) or is_webui_virtual_group(group_id)

        if is_webui_message and chat_manager is not None:
            # WebUI 聊天室消息（包括虚拟身份模式），通过 WebSocket 广播
            import time
            from src.config.config import global_config

            # 解析消息段，获取富文本内容
            message_segments = await asyncio.to_thread(serialize_message_sequence, message.raw_message)

            # 判断消息类型
            # 如果只有一个文本段，使用简单的 text 类型
            # 否则使用 rich 类型，包含完整的消息段
            if len(message_segments) == 1 and message_segments[0].get("type") == "text":
                message_type = "text"
                segments = None
            else:
                message_type = "rich"
                segments = message_segments

            # 私聊场景下出站消息的 user_info 是机器人自己的身份，
            # 真正的接收者用户 ID 由 send_service 写入 ``platform_io_target_user_id``。
            target_user_id = ""
            additional_config = message.message_info.additional_config or {}
            raw_target_user_id = additional_config.get("platform_io_target_user_id")
            if raw_target_user_id:
                target_user_id = str(raw_target_user_id).strip()

            await chat_manager.broadcast_to_group(
                group_id=group_id or default_group_id or "",
                message={
                    "type": "bot_message",
                    "content": message.processed_plain_text,
                    "message_type": message_type,
                    "segments": segments,  # 富文本消息段
                    "timestamp": time.time(),
                    "group_id": group_id,  # 包含群 ID 以便前端区分不同的聊天标签
                    "sender": {
                        "name": global_config.bot.nickname,
                        "avatar": None,
                        "is_bot": True,
                    },
                },
                user_id=target_user_id,
                platform=platform,
            )

            # 注意：机器人消息会由 MessageStorage.store_message 自动保存到数据库
            # 无需手动保存

            if show_log:
                if is_webui_virtual_group(group_id):
                    logger.info(f"已将消息  '{message_preview}'  发往 WebUI 虚拟群 (平台: {platform})")
                else:
                    logger.info(f"已将消息  '{message_preview}'  发往 WebUI 聊天室")
            return True

        # Fallback 逻辑: 尝试通过 API Server 发送
        async def send_with_new_api(legacy_exception: Optional[Exception] = None) -> bool:
            """通过 API Server 回退链路发送消息。

            Args:
                legacy_exception: 旧发送链已经抛出的异常；若回退也失败，则重新抛出。

            Returns:
                bool: 回退链路是否发送成功。
            """
            try:
                from src.config.config import global_config

                # 如果未开启 API Server，直接跳过 Fallback
                if not global_config.maim_message.enable_api_server:
                    logger.debug("[API Server Fallback] API Server未开启，跳过fallback")
                    if legacy_exception:
                        raise legacy_exception
                    return False

                global_api = get_global_api()
                extra_server = global_api.extra_server

                if not extra_server:
                    logger.warning("[API Server Fallback] extra_server不存在")
                    if legacy_exception:
                        raise legacy_exception
                    return False

                if not extra_server.is_running():
                    logger.warning("[API Server Fallback] extra_server未运行")
                    if legacy_exception:
                        raise legacy_exception
                    return False

                # Fallback: 使用极其简单的 Platform -> API Key 映射
                # 只有收到过该平台的消息，我们才知道该平台的 API Key，才能回传消息
                target_api_key = global_api.platform_map.get(platform)

                if not target_api_key:
                    logger.warning(f"[API Server Fallback] 未找到平台'{platform}'的API Key映射")
                    if legacy_exception:
                        raise legacy_exception
                    return False

                # 使用 MessageConverter 转换为 API 消息
                from maim_message import MessageConverter

                # 新架构：通过 to_maim_message() 转换，内部已处理私聊/群聊的 user_info 差异
                message_base = await message.to_maim_message()

                api_message = MessageConverter.to_api_send(
                    message=message_base,
                    api_key=target_api_key,
                    platform=platform,
                )

                # 直接调用 Server 的 send_message 接口，它会自动处理路由
                logger.debug("[API Server Fallback] 正在通过extra_server发送消息...")
                results = await extra_server.send_message(api_message)
                logger.debug(f"[API Server Fallback] 发送结果: {results}")

                # 检查是否有任何连接发送成功
                if any(results.values()):
                    if show_log:
                        logger.info(f"已通过API Server Fallback将消息 '{message_preview}' 发往平台'{platform}'")
                    return True
                else:
                    logger.warning(f"[API Server Fallback] 没有连接发送成功, results={results}")
            except Exception as e:
                logger.error(f"[API Server Fallback] 发生异常: {e}")
                import traceback

                logger.debug(traceback.format_exc())

            # 如果 Fallback 失败，且存在 legacy 异常，则抛出 legacy 异常
            if legacy_exception:
                raise legacy_exception
            return False

        try:
            message_base = await message.to_maim_message()
            send_result = await get_global_api().send_message(message_base)
            if send_result:
                if show_log:
                    logger.info(f"已将消息  '{message_preview}'  发往平台'{message.platform}'")
                return True
            else:
                # Legacy API 返回 False (发送失败但未报错)，尝试 Fallback
                return await send_with_new_api()

        except Exception as legacy_e:
            # Legacy API 抛出异常，尝试 Fallback
            # 如果 Fallback 也失败，将重新抛出 legacy_e
            return await send_with_new_api(legacy_exception=legacy_e)

    except Exception as e:
        logger.error(f"发送消息   '{message_preview}'   发往平台'{message.platform}' 失败: {str(e)}")
        traceback.print_exc()
        raise e  # 重新抛出其他异常
