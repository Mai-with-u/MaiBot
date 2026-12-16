from collections import deque
from threading import Lock
from typing import Deque, Dict, Tuple

import asyncio
import time

from src.common.logger import get_logger

logger = get_logger("embedding_rate_limit")

RATE_WINDOW_SECONDS = 60.0
MIN_REDUCED_INTERVAL = 0.05
MAX_REDUCED_INTERVAL = 10.0
RECOVERY_SUCCESS_THRESHOLD = 10
RECOVERY_COOLDOWN_SECONDS = 60.0


class EmbeddingRateLimit:
    """同一供应商和模型共享发送节奏，允许主循环与 WebUI 循环同时使用。"""

    def __init__(self) -> None:
        self._lock = Lock()
        self._times: Deque[float] = deque(maxlen=32)
        self.interval = 0.0
        self.halvings = 0
        self._generation = 0
        self._consecutive_successes = 0
        self._last_reduced_at = 0.0

    def _prune_expired_locked(self, now: float) -> None:
        """移除超出统计窗口的旧请求时间戳，避免空闲后拉高平均间隔。"""
        cutoff = now - RATE_WINDOW_SECONDS
        while self._times and self._times[0] < cutoff:
            self._times.popleft()

    def _step_recovery_locked(self, *, now: float, steps: int, reason: str) -> None:
        previous_halvings = self.halvings
        if steps >= self.halvings:
            self.halvings = 0
            self.interval = 0.0
        else:
            self.halvings -= steps
            self.interval = max(MIN_REDUCED_INTERVAL, self.interval / (2**steps))
        self._consecutive_successes = 0
        self._last_reduced_at = now
        self._generation += 1
        logger.info(
            f"Embedding 限流恢复 ({reason}): 减速档位 {previous_halvings}/2 -> {self.halvings}/2, "
            f"间隔={self.interval:.3f}s"
        )

    def _recover_on_cooldown_locked(self, now: float) -> None:
        if self.halvings <= 0:
            return
        elapsed = now - self._last_reduced_at
        if elapsed < RECOVERY_COOLDOWN_SECONDS:
            return
        steps = int(elapsed // RECOVERY_COOLDOWN_SECONDS)
        if steps > 0:
            self._step_recovery_locked(now=now, steps=steps, reason=f"冷却 {elapsed:.1f}s")

    async def wait(self) -> Tuple[int, float]:
        started = time.monotonic()
        while True:
            # 不预订未来时隙：醒来后重新检查，避免排队请求沿用减速前的间隔。
            with self._lock:
                now = time.monotonic()
                self._prune_expired_locked(now)
                self._recover_on_cooldown_locked(now)
                delay = self._times[-1] + self.interval - now if self._times and self.interval > 0 else 0.0
                if delay <= 0:
                    self._times.append(now)
                    return self._generation, now - started
            await asyncio.sleep(delay)

    def reduce(self, generation: int) -> None:
        with self._lock:
            now = time.monotonic()
            self._prune_expired_locked(now)
            self._recover_on_cooldown_locked(now)
            # 同一代并发请求只减速一次；两次以后保持 1/4 的估算发送速度。
            if generation != self._generation or self.halvings >= 2:
                return
            if self.interval > 0.0:
                base_interval = self.interval
            elif len(self._times) >= 2:
                base_interval = max(0.0, now - self._times[0]) / len(self._times)
            else:
                base_interval = MIN_REDUCED_INTERVAL
            self.interval = min(MAX_REDUCED_INTERVAL, max(MIN_REDUCED_INTERVAL, base_interval * 2))
            self.halvings += 1
            self._generation += 1
            self._consecutive_successes = 0
            self._last_reduced_at = now
            interval, halvings = self.interval, self.halvings
        logger.warning(f"Embedding HTTP 429，发送速度减半 ({halvings}/2): 间隔={interval:.3f}s")

    def record_success(self, generation: int) -> None:
        """记录一次成功请求；连续成功达到阈值后逐步恢复发送节奏。"""
        with self._lock:
            now = time.monotonic()
            self._prune_expired_locked(now)
            self._recover_on_cooldown_locked(now)
            if self.halvings <= 0 or generation != self._generation:
                return
            self._consecutive_successes += 1
            if self._consecutive_successes >= RECOVERY_SUCCESS_THRESHOLD:
                self._step_recovery_locked(
                    now=now,
                    steps=1,
                    reason=f"连续成功 {RECOVERY_SUCCESS_THRESHOLD} 次",
                )


_limits: Dict[Tuple[str, str, str], EmbeddingRateLimit] = {}
_limits_lock = Lock()


def get_embedding_rate_limit(provider: str, base_url: str, model: str) -> EmbeddingRateLimit:
    key = (provider, base_url.rstrip("/"), model)
    with _limits_lock:
        if key not in _limits:
            _limits[key] = EmbeddingRateLimit()
        return _limits[key]


def clear_embedding_rate_limits() -> None:
    """清空进程内缓存的 Embedding 限流状态。"""
    with _limits_lock:
        _limits.clear()
