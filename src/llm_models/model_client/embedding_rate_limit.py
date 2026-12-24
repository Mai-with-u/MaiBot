from collections import deque
from threading import Lock
from typing import Deque, Dict, Tuple

import asyncio
import time

from src.common.logger import get_logger

logger = get_logger("embedding_rate_limit")

# 单位：秒。估算平均发送间隔时只统计最近该窗口内的发送记录：_times 最多保留
# 32 条且不限时间跨度，稀疏流量（如 A_Memorix 每 180s 一次的健康探测）会把
# 跨小时的历史跨度误当成发送节奏，一次 429 就推算出数百秒的间隔。
_RECENT_WINDOW_SECONDS = 60.0
# 单位：秒。窗口内发送记录不足两条（或时间跨度为零）时的默认间隔：此时近期
# 发送速率未知，按一个保守的小间隔起步，减速一次后即为 1 秒。
_MIN_DEFAULT_INTERVAL = 0.5
# 单位：秒。减速后的间隔上限：429 只应把节奏放慢到温和退避，不应把请求挂起
# 数百秒、拖垮共享该限速器的交互路径（存在 300 秒量级的硬超时）。
_MAX_INTERVAL = 5.0
# 单位：秒。距最近一次 429 超过该窗口仍未再触发时视为限速已解除，下次请求
# 前清零减速状态，避免减速只在进程重启时才会消失。
_RECOVERY_WINDOW_SECONDS = 300.0


class EmbeddingRateLimit:
    """同一供应商和模型共享发送节奏，允许主循环与 WebUI 循环同时使用。"""

    def __init__(self) -> None:
        self._lock = Lock()
        self._times: Deque[float] = deque(maxlen=32)
        self._last_429 = 0.0
        self.interval = 0.0
        self.halvings = 0

    def _recover_if_quiet(self, now: float) -> None:
        """距最近一次 429 已超过恢复窗口时清零减速状态。调用方需持有 _lock。"""
        if self.interval and now - self._last_429 > _RECOVERY_WINDOW_SECONDS:
            self.interval = 0.0
            self.halvings = 0

    def _recent_interval(self, now: float) -> float:
        """按最近窗口内的发送记录估算平均发送间隔。调用方需持有 _lock。"""
        recent = [t for t in self._times if now - t <= _RECENT_WINDOW_SECONDS]
        if len(recent) < 2:
            return _MIN_DEFAULT_INTERVAL
        # 首末差除以段数得到平均发送间隔；并发请求同时发出时跨度为零，
        # 与样本不足一样退回默认值，避免估算出零间隔让减速失效。
        return max((recent[-1] - recent[0]) / (len(recent) - 1), _MIN_DEFAULT_INTERVAL)

    async def wait(self) -> Tuple[int, float]:
        started = time.monotonic()
        while True:
            # 不预订未来时隙：醒来后重新检查，避免排队请求沿用减速前的间隔。
            with self._lock:
                now = time.monotonic()
                self._recover_if_quiet(now)
                delay = self._times[-1] + self.interval - now if self._times and self.interval else 0.0
                if delay <= 0:
                    self._times.append(now)
                    return self.halvings, now - started
            # 单次睡眠不超过间隔上限：每次醒来都重新校验（含恢复检查），
            # 因此任何陈旧的大 delay 都不会在无感知的情况下被一次性睡满。
            await asyncio.sleep(min(delay, _MAX_INTERVAL))

    def reduce(self, generation: int) -> None:
        with self._lock:
            now = time.monotonic()
            # 每次收到 429 都刷新恢复计时的起点，即使本次因代数守卫不再减速。
            self._last_429 = now
            # 同一代并发请求只减速一次；两次以后保持 1/4 的估算发送速度。
            if generation != self.halvings or self.halvings >= 2:
                return
            interval = self.interval or self._recent_interval(now)
            self.interval = min(interval * 2, _MAX_INTERVAL)
            self.halvings += 1
            interval, halvings = self.interval, self.halvings
        logger.warning(f"Embedding HTTP 429，发送速度减半 ({halvings}/2): 间隔={interval:.3f}s")


_limits: Dict[Tuple[str, str, str], EmbeddingRateLimit] = {}
_limits_lock = Lock()


def get_embedding_rate_limit(provider: str, base_url: str, model: str) -> EmbeddingRateLimit:
    key = (provider, base_url.rstrip("/"), model)
    with _limits_lock:
        if key not in _limits:
            _limits[key] = EmbeddingRateLimit()
        return _limits[key]
