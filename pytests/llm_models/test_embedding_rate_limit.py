"""回归 issue #2226：embedding 限速器按近期流量估算间隔并在静默后自动恢复。

用假时钟同时接管模块内的 time.monotonic 与 asyncio.sleep，测试不真实睡眠。
"""

from types import SimpleNamespace
from typing import List

import pytest

from src.llm_models.model_client import embedding_rate_limit
from src.llm_models.model_client.embedding_rate_limit import (
    _MAX_INTERVAL,
    _MIN_DEFAULT_INTERVAL,
    _RECOVERY_WINDOW_SECONDS,
    EmbeddingRateLimit,
)


class FakeClock:
    """可控时钟：读取时返回 now，睡眠时记录时长并把 now 推进同样多。"""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: List[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(embedding_rate_limit, "time", fake)
    monkeypatch.setattr(embedding_rate_limit, "asyncio", SimpleNamespace(sleep=fake.sleep))
    return fake


@pytest.mark.asyncio
async def test_sparse_history_429_uses_default_interval_not_history_span(clock: FakeClock) -> None:
    limiter = EmbeddingRateLimit()
    # 健康探测式稀疏流量：每 180 秒一次，_times 窗口跨约 1.6 小时。
    for _ in range(32):
        await limiter.wait()
        clock.now += 180.0
    generation, _ = await limiter.wait()
    limiter.reduce(generation)
    # 近期窗口内拿不到两条发送记录，按默认间隔减速，而不是把历史跨度当发送节奏。
    assert limiter.interval == pytest.approx(_MIN_DEFAULT_INTERVAL * 2)
    assert limiter.halvings == 1


@pytest.mark.asyncio
async def test_sparse_history_repeated_429_keeps_interval_within_cap(clock: FakeClock) -> None:
    limiter = EmbeddingRateLimit()
    for _ in range(32):
        await limiter.wait()
        clock.now += 180.0
    for _ in range(2):
        generation, _ = await limiter.wait()
        limiter.reduce(generation)
    assert limiter.halvings == 2
    assert limiter.interval <= _MAX_INTERVAL


@pytest.mark.asyncio
async def test_recovery_window_boundary(clock: FakeClock) -> None:
    limiter = EmbeddingRateLimit()
    generation, _ = await limiter.wait()
    limiter.reduce(generation)
    assert limiter.halvings == 1
    assert limiter.interval > 0.0
    # 恢复窗口之内：新请求仍沿用减速状态。
    clock.now += _RECOVERY_WINDOW_SECONDS - 1.0
    generation, _ = await limiter.wait()
    assert generation == 1
    assert limiter.halvings == 1
    # 超过恢复窗口：新请求到来前清零减速状态，恢复全速。
    clock.now += 2.0
    generation, waited = await limiter.wait()
    assert generation == 0
    assert limiter.interval == 0.0
    assert limiter.halvings == 0
    assert waited == 0.0
    assert clock.sleeps == []


@pytest.mark.asyncio
async def test_429_after_recovery_starts_fresh_slowdown(clock: FakeClock) -> None:
    limiter = EmbeddingRateLimit()
    generation, _ = await limiter.wait()
    limiter.reduce(generation)
    clock.now += _RECOVERY_WINDOW_SECONDS + 1.0
    generation, _ = await limiter.wait()
    assert generation == 0
    limiter.reduce(generation)
    assert limiter.halvings == 1
    assert limiter.interval > 0.0


@pytest.mark.asyncio
async def test_wait_segments_sleep_and_corrects_stale_huge_delay(clock: FakeClock) -> None:
    limiter = EmbeddingRateLimit()
    # 构造修复前的坏状态：间隔已被 429 推到数百秒且仍未恢复。
    limiter.interval = 700.0
    limiter.halvings = 2
    limiter._last_429 = clock.now
    limiter._times.append(clock.now)
    generation, waited = await limiter.wait()
    # 单次睡眠从不吃满大 delay，醒来后重新校验；跨过恢复窗口后提前返回。
    assert clock.sleeps
    assert all(delay <= _MAX_INTERVAL for delay in clock.sleeps)
    assert waited == sum(clock.sleeps) < 700.0
    assert generation == 0
    assert limiter.interval == 0.0
    assert limiter.halvings == 0


@pytest.mark.asyncio
async def test_dense_traffic_429_slows_to_half_real_rate(clock: FakeClock) -> None:
    limiter = EmbeddingRateLimit()
    # 稳定 1 秒一次的密集流量，全部落在估算窗口内。
    for _ in range(10):
        await limiter.wait()
        clock.now += 1.0
    generation, _ = await limiter.wait()
    limiter.reduce(generation)
    assert limiter.interval == pytest.approx(2.0)
    # 减速对后续请求生效：下次发送需等待约一个新间隔。
    clock.sleeps.clear()
    _, waited = await limiter.wait()
    assert clock.sleeps == [pytest.approx(2.0)]
    assert waited == pytest.approx(2.0)


@pytest.mark.asyncio
async def test_dense_traffic_interval_is_capped(clock: FakeClock) -> None:
    limiter = EmbeddingRateLimit()
    # 稳定 3 秒一次：减速一次翻倍到 6 秒，应被封顶。
    for _ in range(10):
        await limiter.wait()
        clock.now += 3.0
    generation, _ = await limiter.wait()
    limiter.reduce(generation)
    assert limiter.interval == _MAX_INTERVAL
