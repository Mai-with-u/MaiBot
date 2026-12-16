"""提供 Platform IO 的轻量入站消息去重能力。

当前实现基于 ``OrderedDict`` 维护固定 TTL 缓存：
- 插入时按键的插入顺序自然按过期时间递增排列
- 查询和写入时从队头 ``O(1)`` 惰性弹出已过期条目
- 容量超限时直接从队头 ``O(1)`` 淘汰最早过期的有效键
"""

from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Optional

import asyncio
import time


@dataclass(slots=True)
class InboundDelivery:
    """一次分发的提交状态，跨 Hook 重建消息和主循环切换保持不变。"""

    key: Optional[str]
    consumed: bool = False
    settled: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    loop: asyncio.AbstractEventLoop = field(default_factory=asyncio.get_running_loop, init=False)

    def confirm(self) -> None:
        """唤醒等待同一条消息的投递方，通知始终发回接收循环。"""
        if self.consumed:
            return
        self.consumed = True
        if asyncio.get_running_loop() is self.loop:
            self.settled.set()
        else:
            self.loop.call_soon_threadsafe(self.settled.set)


current_delivery: ContextVar[Optional[InboundDelivery]] = ContextVar("inbound_delivery", default=None)


def mark_inbound_consumed() -> None:
    """消息已入库或命令已交给执行器，之后的失败不能重放整条消息。"""
    delivery = current_delivery.get()
    if delivery is not None:
        delivery.confirm()


class MessageDeduplicator:
    """使用基于 TTL 的内存缓存进行入站消息去重。

    主要用于解决同一条外部消息被重复送入 Core 的问题，例如双路径并存、
    适配器重试、重连或重复回调等场景。Broker 可以借助这个组件在进入
    Core 前先拦住重复投递，避免重复处理、重复回复和重复入库。

    当前实现使用单个 ``OrderedDict`` 维护过期时间，借助固定 TTL 与单调时钟
    保证队头始终是最早过期的条目：

    - 单次 ``has_seen()`` 与 ``mark_seen()`` 摊还时间复杂度为 ``O(1)``
    - 空间复杂度为 ``O(n)``
    """

    def __init__(self, ttl_seconds: float = 300.0, max_entries: int = 10000) -> None:
        """初始化去重器。

        Args:
            ttl_seconds: 每个去重键在缓存中的保留时长，单位为秒。
            max_entries: 缓存允许保留的最大有效键数量，超出后会触发
                机会性淘汰。

        Raises:
            ValueError: 当 ``ttl_seconds`` 或 ``max_entries`` 非正数时抛出。
        """
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds 必须大于 0")
        if max_entries <= 0:
            raise ValueError("max_entries 必须大于 0")

        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._seen: OrderedDict[str, float] = OrderedDict()

    def has_seen(self, dedupe_key: str) -> bool:
        """查询已完成的消息，不提前占用去重窗口。"""
        self._purge_expired(time.monotonic())
        return dedupe_key in self._seen

    def mark_seen(self, dedupe_key: str) -> bool:
        """标记一条去重键已经出现过。

        Args:
            dedupe_key: 能稳定标识一条外部入站消息的去重键。

        Returns:
            bool: 若该键在当前 TTL 窗口内首次出现则返回 ``True``，
            否则返回 ``False``。
        """
        now = time.monotonic()
        self._purge_expired(now)

        expires_at = self._seen.get(dedupe_key)
        if expires_at is not None and expires_at > now:
            return False

        if len(self._seen) >= self._max_entries:
            self._seen.popitem(last=False)

        self._seen[dedupe_key] = now + self._ttl_seconds
        self._seen.move_to_end(dedupe_key)
        return True

    def clear(self) -> None:
        """清空全部去重缓存。"""
        self._seen.clear()

    def _purge_expired(self, now: float) -> None:
        """从队头清理已经过期的去重键。

        Args:
            now: 当前单调时钟时间戳。
        """
        while self._seen:
            oldest_key = next(iter(self._seen))
            if self._seen[oldest_key] > now:
                break
            self._seen.popitem(last=False)
