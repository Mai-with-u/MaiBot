from collections import OrderedDict
from typing import Any, Optional

from src.chat.message_receive.chat_manager import BotChatSession
from src.chat.message_receive.chat_manager import chat_manager as _chat_manager
from src.common.logger import get_logger

from .maisaka_generator import MaisakaReplyGenerator

logger = get_logger("ReplyerManager")

MAX_REPLIERS = 256


class ReplyerManager:
    """按会话 LRU 管理回复生成器实例。"""

    def __init__(self, *, max_repliers: int = MAX_REPLIERS) -> None:
        self._max_repliers = max_repliers
        self._repliers: "OrderedDict[str, Any]" = OrderedDict()

    def get_replyer(
        self,
        chat_stream: Optional[BotChatSession] = None,
        chat_id: Optional[str] = None,
        request_type: str = "replyer",
        replyer_type: Optional[str] = None,
    ) -> Optional[MaisakaReplyGenerator]:
        """按会话 ID 获取或创建 Maisaka 回复生成器。"""
        del replyer_type
        stream_id = chat_stream.session_id if chat_stream else chat_id
        if not stream_id:
            logger.warning("[ReplyerManager] 缺少 stream_id，无法获取 replyer")
            return None

        if stream_id in self._repliers:
            self._repliers.move_to_end(stream_id)
            return self._repliers[stream_id]

        target_stream = chat_stream or _chat_manager.get_session_by_session_id(stream_id)
        if not target_stream:
            logger.warning(f"[ReplyerManager] 未找到会话，stream_id={stream_id}")
            return None

        logger.debug(
            f"[ReplyerManager] 开始创建 replyer: session_id={stream_id}, "
            f"is_group_session={target_stream.is_group_session}"
        )

        try:
            replyer = MaisakaReplyGenerator(
                chat_stream=target_stream,
                request_type=request_type,
            )
        except Exception:
            logger.exception(f"[ReplyerManager] 创建 replyer 失败: session_id={stream_id}")
            raise

        self._cache_replyer(stream_id, replyer)
        logger.debug(f"Replyer 创建完成: session_id={stream_id}")
        return replyer

    def evict(self, session_id: str) -> None:
        """移除一个会话下的回复器。"""

        if not session_id:
            return
        self._repliers.pop(session_id, None)

    def _cache_replyer(self, session_id: str, replyer: Any) -> None:
        self._repliers[session_id] = replyer
        self._repliers.move_to_end(session_id)
        while len(self._repliers) > self._max_repliers:
            self._repliers.popitem(last=False)


replyer_manager = ReplyerManager()
