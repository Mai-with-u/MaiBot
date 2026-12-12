from contextlib import contextmanager
from typing import Iterator, Optional, Set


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
