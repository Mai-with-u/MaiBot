"""被整理过的工具原始结果的暂存。

超长工具结果写入 Planner 历史时只保留子代理整理后的结论，原文暂存在这里，
Planner 需要整理里没有的细节时可以用 read_tool_result 工具按编号取回。
原文只保存在内存里：全局字节预算、单条大小和 TTL 一起限制占用，进程重启后清空。
"""

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, Optional, Tuple

import time

# 每个聊天最多暂存的原始结果条数，超出后丢弃最早的
MAX_STORED_RESULTS_PER_SESSION = 20
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_ITEM_BYTES = 512 * 1024
TTL_SECONDS = 7200


@dataclass(frozen=True, slots=True)
class StoredToolResult:
    """一条暂存的工具原始结果。"""

    result_id: str
    tool_name: str
    content: str
    created_at: datetime


class ToolResultStore:
    """按全局字节预算暂存工具原始结果。"""

    def __init__(
        self,
        *,
        max_total_bytes: int = MAX_TOTAL_BYTES,
        max_item_bytes: int = MAX_ITEM_BYTES,
        ttl_seconds: float = TTL_SECONDS,
        max_results_per_session: int = MAX_STORED_RESULTS_PER_SESSION,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self._max_total_bytes = max_total_bytes
        self._max_item_bytes = max_item_bytes
        self._ttl_seconds = ttl_seconds
        self._max_results_per_session = max_results_per_session
        self._clock = clock or time.monotonic
        self._results_by_session: Dict[str, "OrderedDict[str, StoredToolResult]"] = {}
        self._next_index_by_session: Dict[str, int] = {}
        self._global_order: "OrderedDict[Tuple[str, str], Tuple[int, float]]" = OrderedDict()
        self._total_bytes = 0

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    def save(self, session_id: str, tool_name: str, content: str) -> str:
        """暂存一条原始结果，返回在该聊天内唯一的短编号（如 ``r3``）。"""

        self._purge_expired()
        content, size = self._limit_content(content)
        next_index = self._next_index_by_session.get(session_id, 0) + 1
        self._next_index_by_session[session_id] = next_index
        result_id = f"r{next_index}"
        session_results = self._results_by_session.setdefault(session_id, OrderedDict())
        session_results[result_id] = StoredToolResult(
            result_id=result_id,
            tool_name=tool_name,
            content=content,
            created_at=datetime.now(),
        )
        self._global_order[(session_id, result_id)] = (size, self._clock())
        self._total_bytes += size
        while len(session_results) > self._max_results_per_session:
            oldest_result_id, _oldest = session_results.popitem(last=False)
            self._drop(session_id, oldest_result_id)
        while self._total_bytes > self._max_total_bytes and self._global_order:
            oldest_session_id, oldest_result_id = next(iter(self._global_order))
            self._drop(oldest_session_id, oldest_result_id)
        return result_id

    def get(self, session_id: str, result_id: str) -> Optional[StoredToolResult]:
        """按编号取回原始结果；已被淘汰、过期或进程重启后不存在时返回 None。"""

        self._purge_expired()
        normalized_result_id = result_id.strip()
        session_results = self._results_by_session.get(session_id)
        if session_results is None:
            return None
        stored = session_results.get(normalized_result_id)
        if stored is None:
            return None
        session_results.move_to_end(normalized_result_id)
        self._global_order.move_to_end((session_id, normalized_result_id))
        return stored

    def clear_session(self, session_id: str) -> None:
        """删除一个会话暂存的全部原始结果，并扣减全局字节计数。"""

        session_results = self._results_by_session.get(session_id)
        if not session_results:
            return
        for result_id in list(session_results):
            self._drop(session_id, result_id)

    def _limit_content(self, content: str) -> Tuple[str, int]:
        encoded = content.encode("utf-8")
        if len(encoded) <= self._max_item_bytes:
            return content, len(encoded)
        end = self._max_item_bytes
        if end <= 0:
            return "", 0
        # 回退到最后一个完整 UTF-8 字符边界，避免截断后再二次编码计算字节数。
        start = end - 1
        while start > 0 and (encoded[start] & 0xC0) == 0x80:
            start -= 1
        lead = encoded[start]
        if lead < 0x80:
            char_len = 1
        elif lead < 0xE0:
            char_len = 2
        elif lead < 0xF0:
            char_len = 3
        else:
            char_len = 4
        valid_end = end if start + char_len <= end else start
        return encoded[:valid_end].decode("utf-8"), valid_end

    def _purge_expired(self) -> None:
        now = self._clock()
        expired_keys = [
            (session_id, result_id)
            for (session_id, result_id), (_size, stored_at) in self._global_order.items()
            if now - stored_at >= self._ttl_seconds
        ]
        for session_id, result_id in expired_keys:
            self._drop(session_id, result_id)

    def _drop(self, session_id: str, result_id: str) -> None:
        meta = self._global_order.pop((session_id, result_id), None)
        if meta is not None:
            size, _stored_at = meta
            self._total_bytes -= size
        session_results = self._results_by_session.get(session_id)
        if session_results is None:
            return
        session_results.pop(result_id, None)
        if not session_results:
            self._results_by_session.pop(session_id, None)


tool_result_store = ToolResultStore()
