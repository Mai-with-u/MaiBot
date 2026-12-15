from collections import Counter
from contextlib import contextmanager
from typing import Dict, Iterator, Optional, Sequence, Set, Tuple


class LearningBatchGate:
    """控制同类学习批次的聊天流互斥与全局并发上限。"""

    def __init__(self) -> None:
        self._active_session_ids: Set[str] = set()

    @contextmanager
    def acquire(self, session_id: str, limit: int) -> Iterator[Optional[str]]:
        """返回未取得名额的原因，取得名额时在批次结束后释放。"""

        # 学习任务都在 Bot 主循环运行，检查与登记之间没有挂起点。
        if limit <= 0:
            yield "学习并发配置小于或等于 0"
        elif session_id in self._active_session_ids:
            yield "当前会话已有学习批次正在运行"
        elif len(self._active_session_ids) >= limit:
            yield f"全局学习并发已满（{len(self._active_session_ids)}/{limit}）"
        else:
            self._active_session_ids.add(session_id)
            try:
                yield None
            finally:
                self._active_session_ids.remove(session_id)


def get_session_display_name(session_id: str) -> str:
    """获取聊天流展示名称，无法解析时回退到 session_id。"""

    from src.chat.message_receive.chat_manager import chat_manager

    session_name = chat_manager.get_session_name(session_id)
    if session_name:
        return session_name

    chat_manager.get_existing_session_by_session_id(session_id)
    return chat_manager.get_session_name(session_id) or session_id


def resolve_learning_session_id(
    session_ids: Sequence[str],
    *,
    fallback_session_id: Optional[str] = None,
) -> Tuple[Optional[str], Dict[str, int]]:
    """按出现频次从候选会话 ID 中解析首个已注册聊天流。"""

    from src.chat.message_receive.chat_manager import chat_manager

    counts = Counter(session_id.strip() for session_id in session_ids if session_id.strip())
    for session_id, _ in counts.most_common():
        if chat_manager.get_existing_session_by_session_id(session_id) is not None:
            return session_id, dict(counts)
    if fallback_session_id:
        normalized_fallback = fallback_session_id.strip()
        if normalized_fallback and chat_manager.get_existing_session_by_session_id(normalized_fallback) is not None:
            return normalized_fallback, dict(counts)
    return None, dict(counts)
