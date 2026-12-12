from collections import OrderedDict
from typing import Any, Optional

from src.chat.message_receive.chat_manager import BotChatSession, chat_manager as _chat_manager
from src.common.logger import get_logger

from .maisaka_generator import MaisakaReplyGenerator

logger = get_logger("ReplyerManager")

MAX_REPLIERS = 256


class ReplyerManager:
    """统一管理不同类型的回复生成器。"""

    def __init__(self, *, max_repliers: int = MAX_REPLIERS) -> None:
        self._max_repliers = max_repliers
        self._repliers: "OrderedDict[str, Any]" = OrderedDict()

    def get_replyer(
        self,
        chat_stream: Optional[BotChatSession] = None,
        chat_id: Optional[str] = None,
        request_type: str = "replyer",
        replyer_type: str = "default",
    ) -> Optional[MaisakaReplyGenerator]:
        """按会话和 replyer 类型获取实例。"""
        stream_id = chat_stream.session_id if chat_stream else chat_id
        if not stream_id:
            logger.warning("[ReplyerManager] 缺少 stream_id，无法获取 replyer")
            return None

        cache_key = f"{replyer_type}:{stream_id}"
        if cache_key in self._repliers:
            self._repliers.move_to_end(cache_key)
            return self._repliers[cache_key]

        target_stream = chat_stream or _chat_manager.get_session_by_session_id(stream_id)
        if not target_stream:
            logger.warning(f"[ReplyerManager] 未找到会话，stream_id={stream_id}")
            return None

        logger.debug(
            f"[ReplyerManager] 开始创建 replyer: cache_key={cache_key}, "
            f"replyer_type={replyer_type}, is_group_session={target_stream.is_group_session}"
        )

        try:
            if replyer_type == "maisaka":
                replyer = MaisakaReplyGenerator(
                    chat_stream=target_stream,
                    request_type=request_type,
                )
            else:
                logger.warning(f"[ReplyerManager] 不支持的 replyer_type={replyer_type}")
                return None
        except Exception:
            logger.exception(f"[ReplyerManager] 创建 replyer 失败: cache_key={cache_key}")
            raise

        self._cache_replyer(cache_key, replyer)
        logger.debug(f"Replyer 创建完成: cache_key={cache_key}")
        return replyer

    def evict(self, session_id: str) -> None:
        """移除一个会话下的全部回复器。"""

        if not session_id:
            return
        stale_keys = [cache_key for cache_key in self._repliers if cache_key.partition(":")[2] == session_id]
        for cache_key in stale_keys:
            self._repliers.pop(cache_key, None)

    def _cache_replyer(self, cache_key: str, replyer: Any) -> None:
        self._repliers[cache_key] = replyer
        self._repliers.move_to_end(cache_key)
        while len(self._repliers) > self._max_repliers:
            self._repliers.popitem(last=False)


replyer_manager = ReplyerManager()
