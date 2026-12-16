"""LLM 客户端连接池关闭、缓存统计短路与图片限额先截断。"""

from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, cast

import asyncio
import base64
import inspect
import json

from PIL import Image

import pytest

from src.common.data_models.llm_service_data_models import LLMResponseResult
from src.config.config import config_manager, global_config
from src.llm_models.image_normalizer import normalize_context_images
from src.llm_models.model_client.base_client import BaseClient, ClientRegistry
from src.llm_models.payload_content.context_item import (
    ContextContentPart,
    ContextImagePart,
    ContextItem,
    ContextItemBuilder,
    ContextTextPart,
    UserMessageItem,
)
from src.llm_models.utils_model import LLMOrchestrator
from src.services import llm_cache_stats
from src.services.llm_service import LLMServiceClient


class _ClosableClient(BaseClient):
    """只记录 aclose 是否被调度，不发起网络请求。"""

    def __init__(self) -> None:
        self.closed = False
        self.close_calls = 0

    async def aclose(self) -> None:
        self.closed = True
        self.close_calls += 1

    async def get_response(self, request: Any) -> Any:
        raise NotImplementedError

    async def get_embedding(self, request: Any) -> Any:
        raise NotImplementedError

    async def get_audio_transcriptions(self, request: Any) -> Any:
        raise NotImplementedError

    def get_support_image_formats(self) -> List[str]:
        return ["png"]


def _png(size: tuple[int, int], color: str) -> str:
    output = BytesIO()
    Image.new("RGB", size, color).save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode("ascii")


def _image_part(part: ContextContentPart) -> ContextImagePart:
    if not isinstance(part, ContextImagePart):
        raise TypeError("内容必须是图片")
    return part


def _text_part(part: ContextContentPart) -> ContextTextPart:
    if not isinstance(part, ContextTextPart):
        raise TypeError("内容必须是文本")
    return part


def _user_message(item: ContextItem) -> UserMessageItem:
    if not isinstance(item, UserMessageItem):
        raise TypeError("结果必须是用户消息")
    return item


def _user_image(image_base64: str) -> UserMessageItem:
    return _user_message(ContextItemBuilder().add_image_base64_part("png", image_base64).build())


class _Orchestrator:
    def __init__(self, result: LLMResponseResult) -> None:
        self.result = result
        self.context_factory_calls = 0
        self.context_factory = None

    async def generate_response_async(self, **kwargs: Any) -> LLMResponseResult:
        del kwargs
        return self.result

    async def generate_response_with_context_async(self, **kwargs: Any) -> LLMResponseResult:
        context_factory = kwargs["context_factory"]
        self.context_factory = context_factory
        produced = context_factory(object())
        if inspect.isawaitable(produced):
            await produced
        self.context_factory_calls += 1
        return self.result

    async def generate_response_for_image(self, **kwargs: Any) -> LLMResponseResult:
        del kwargs
        return self.result


def _service_client(result: LLMResponseResult) -> tuple[LLMServiceClient, _Orchestrator]:
    client = LLMServiceClient.__new__(LLMServiceClient)
    client.task_name = "replyer"
    client.request_type = "perf.cache_stats"
    client.session_id = "session"
    orchestrator = _Orchestrator(result)
    client._orchestrator = cast(LLMOrchestrator, orchestrator)
    return client, orchestrator


@pytest.mark.asyncio
async def test_clear_client_instance_cache_closes_running_loop_clients() -> None:
    registry = ClientRegistry()
    try:
        loop = asyncio.get_running_loop()
        running_client = _ClosableClient()
        registry.client_instance_cache[loop] = {"running-provider": running_client}

        registry.clear_client_instance_cache()
        await asyncio.wait_for(_wait_until(lambda: running_client.closed), timeout=1)
        assert running_client.close_calls == 1
        assert "running-provider" not in registry.client_instance_cache.get(loop, {})

        closed_loop = asyncio.new_event_loop()
        closed_client = _ClosableClient()
        try:
            registry.client_instance_cache[closed_loop] = {"closed-provider": closed_client}
            closed_loop.close()
            registry.clear_client_instance_cache()
        finally:
            if not closed_loop.is_closed():
                closed_loop.close()
        await asyncio.sleep(0)
        assert closed_client.closed is False
        assert closed_client.close_calls == 0
    finally:
        config_manager.unregister_reload_callback(registry.clear_client_instance_cache)


async def _wait_until(predicate: Any) -> None:
    while not predicate():
        await asyncio.sleep(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_wire", [True, False])
async def test_stats_use_the_actual_request_and_preserve_factory(
    monkeypatch: pytest.MonkeyPatch, with_wire: bool
) -> None:
    monkeypatch.setattr(global_config.debug, "enable_llm_cache_stats", True)
    events: List[Dict[str, Any]] = []
    monkeypatch.setattr(llm_cache_stats, "_append_jsonl_line", events.append)
    wire = {"messages": ["实际发送"]} if with_wire else None
    result = LLMResponseResult(
        model_name="demo",
        prompt_tokens=7,
        prompt_cache_hit_tokens=3,
        prompt_cache_miss_tokens=4,
        wire_protocol="test",
        request_wire_payload=wire,
    )
    client, orchestrator = _service_client(result)

    def factory(_: object) -> List[ContextItem]:
        return [ContextItemBuilder().add_text_content("原始上下文").build()]

    await client.generate_response("原始提示词")
    await client.generate_response_with_context(factory, session_id="other")
    await client.generate_response_for_image("看图", _png((8, 8), "red"), "png")
    assert orchestrator.context_factory is factory
    assert orchestrator.context_factory_calls == 1
    assert [event["session_id"] for event in events] == ["session", "other", "session"]
    expected_hash = llm_cache_stats._compute_prefix_hash(result)
    for event in events:
        assert event["prompt_tokens"] == 7
        assert event["prompt_cache_hit_tokens"] == 3
        assert event["prompt_cache_miss_tokens"] == 4
        assert event["prefix_hash"] == expected_hash
        if with_wire:
            assert len(event["prefix_hash"]) == 64
        else:
            assert event["prefix_hash"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "enabled,task,kind", [(False, "replyer", "chat"), (True, "vlm", "chat"), (True, "planner", "reply.effect_judge")]
)
async def test_excluded_cache_stats_skip_serialization(
    monkeypatch: pytest.MonkeyPatch, enabled: bool, task: str, kind: str
) -> None:
    monkeypatch.setattr(global_config.debug, "enable_llm_cache_stats", enabled)
    monkeypatch.setattr(llm_cache_stats, "_compute_prefix_hash", lambda _: pytest.fail("不应序列化请求"))
    monkeypatch.setattr(llm_cache_stats, "_append_jsonl_line", lambda _: pytest.fail("不应统计此请求"))

    result = LLMResponseResult(
        model_name="demo",
        prompt_tokens=3,
        prompt_cache_hit_tokens=1,
        prompt_cache_miss_tokens=2,
        wire_protocol="anthropic_messages",
        request_wire_payload={
            "source": {"type": "base64", "media_type": "image/png", "data": "A" * 64},
        },
    )
    client, orchestrator = _service_client(result)
    client.task_name = task
    client.request_type = kind

    await client.generate_response("你好")

    async def context_factory(model_client: object, model_info: object = None) -> List[ContextItem]:
        del model_client, model_info
        return [ContextItemBuilder().add_text_content("上下文").build()]

    await client.generate_response_with_context(context_factory)
    await client.generate_response_for_image("看图", _png((8, 8), "red"), "png")

    assert orchestrator.context_factory_calls == 1


@pytest.mark.asyncio
async def test_jsonl_summary_writes_only_prefix_hash_not_raw_base64(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(global_config.debug, "enable_llm_cache_stats", True)
    monkeypatch.setattr(llm_cache_stats, "CACHE_STATS_DIR", tmp_path)
    image_data = "A" * 80
    result = LLMResponseResult(
        model_name="demo",
        prompt_tokens=10,
        prompt_cache_hit_tokens=6,
        prompt_cache_miss_tokens=4,
        wire_protocol="anthropic_messages",
        request_wire_payload={
            "messages": [
                {
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/png",
                                "data": image_data,
                            },
                        }
                    ]
                }
            ]
        },
    )

    await llm_cache_stats.record_llm_cache_usage(result, "replyer", "chat", "session-1")

    files = list(tmp_path.glob("usage_*.jsonl"))
    assert len(files) == 1
    raw_line = files[0].read_text(encoding="utf-8").strip()
    assert image_data not in raw_line
    record = json.loads(raw_line)
    assert record["task_name"] == "replyer"
    assert record["prompt_cache_hit_tokens"] == 6
    assert record["prompt_cache_miss_tokens"] == 4
    assert len(record["prefix_hash"]) == 64


def test_normalize_context_images_truncates_before_pil(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[bytes] = []
    real_open = Image.open

    def tracking_open(stream: BytesIO, *args: Any, **kwargs: Any) -> Image.Image:
        opened.append(stream.getvalue())
        return real_open(stream, *args, **kwargs)

    monkeypatch.setattr("src.llm_models.image_normalizer.Image.open", tracking_open)

    older_base64 = _png((80, 80), "red")
    newer_base64 = _png((40, 40), "blue")
    older_bytes = base64.b64decode(older_base64)
    newer_bytes = base64.b64decode(newer_base64)
    older = _user_image(older_base64)
    newer = _user_image(newer_base64)

    limited = normalize_context_images([older, newer], max_images=1, max_side=10, min_side=1)

    assert _image_part(older.parts[0]).image_base64 == older_base64
    assert _text_part(_user_message(limited[0]).parts[0]).text == "[图片因模型数量限制已省略]"
    assert older_bytes not in opened
    assert newer_bytes in opened
    assert opened == [newer_bytes]

    opened.clear()
    compliant_base64 = _png((20, 20), "green")
    compliant = _user_image(compliant_base64)
    kept = normalize_context_images([compliant], max_images=0, max_side=100, min_side=1)
    assert opened == []
    assert kept[0] is compliant


def test_image_normalizer_peeks_header_before_digest_and_enforces_byte_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.llm_models import image_normalizer

    with image_normalizer._image_part_cache_lock:
        image_normalizer._image_part_cache.clear()
        image_normalizer._image_part_cache_bytes = 0

    digest_calls: list[int] = []
    real_digest = image_normalizer._fast_digest

    def tracking_digest(value: str) -> str:
        digest_calls.append(len(value))
        return real_digest(value)

    monkeypatch.setattr(image_normalizer, "_fast_digest", tracking_digest)

    # 合规图片在头探测命中后直接透传，不拷贝哈希也不写入缓存
    compliant = ContextImagePart("png", _png((20, 20), "green"))
    assert image_normalizer.normalize_image_part(compliant, max_side=100, min_side=1) == [compliant]
    assert digest_calls == []
    assert len(image_normalizer._image_part_cache) == 0

    # 需要缩图的非透传图片按字节预算 LRU 淘汰
    first = ContextImagePart("png", _png((80, 80), "red"))
    second = ContextImagePart("png", _png((80, 80), "blue"))
    out1 = image_normalizer.normalize_image_part(first, max_side=24, min_side=1)
    assert len(out1) == 1
    first_bytes = sum(len(item.image_base64) for item in out1)
    assert image_normalizer._image_part_cache_bytes == first_bytes
    budget = first_bytes + 16
    monkeypatch.setattr(image_normalizer, "_IMAGE_PART_CACHE_MAX_BYTES", budget)

    out2 = image_normalizer.normalize_image_part(second, max_side=24, min_side=1)
    assert len(out2) == 1
    assert 0 < image_normalizer._image_part_cache_bytes <= budget
    assert len(image_normalizer._image_part_cache) == 1
    assert image_normalizer._cache_get((real_digest(first.image_base64), "png", 24, 1)) is None

    # 单条目自身超出字节预算时直接跳过缓存，不污染现有缓存
    monkeypatch.setattr(image_normalizer, "_IMAGE_PART_CACHE_MAX_BYTES", 8)
    third = ContextImagePart("png", _png((80, 80), "yellow"))
    assert len(image_normalizer.normalize_image_part(third, max_side=24, min_side=1)) == 1
    assert image_normalizer._cache_get((real_digest(third.image_base64), "png", 24, 1)) is None
    assert len(image_normalizer._image_part_cache) == 1


@pytest.mark.asyncio
async def test_client_registry_reload_filters_scope_fingerprint_and_drains_inflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import warnings

    from src.config.model_configs import APIProvider
    from src.llm_models.model_client.base_client import _CLIENT_LIFECYCLES, _CLIENT_LIFECYCLES_LOCK

    registry = ClientRegistry()
    try:
        loop = asyncio.get_running_loop()
        p_keep = APIProvider(name="keep-p", base_url="https://keep.invalid/v1", api_key="k1")
        p_change = APIProvider(name="change-p", base_url="https://change.invalid/v1", api_key="k1")

        keep_client = _ClosableClient()
        keep_client.api_provider = p_keep
        change_client = _ClosableClient()
        change_client.api_provider = p_change
        registry._store_cached_client("keep-p", keep_client, fingerprint=None)
        registry._store_cached_client("change-p", change_client, fingerprint=None)

        model_cfg = type(
            "FakeModelCfg",
            (),
            {
                "api_providers": [
                    p_keep,
                    p_change.model_copy(update={"api_key": "k2"}),
                ]
            },
        )()
        monkeypatch.setattr(config_manager, "model_config", model_cfg)

        # 仅 bot 配置重载时不得淘汰或关闭任何 LLM 客户端
        registry.clear_client_instance_cache(("bot",))
        await asyncio.sleep(0)
        assert not keep_client.closed
        assert not change_client.closed
        assert set(registry.client_instance_cache[loop].keys()) == {"keep-p", "change-p"}

        # 模拟 change_client 存在在途请求：淘汰后等待在途结束再关闭
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _inflight() -> None:
            async with change_client.use_request_slot():
                entered.set()
                await release.wait()

        inflight_task = asyncio.create_task(_inflight())
        await entered.wait()

        registry.clear_client_instance_cache(("model",))
        await asyncio.sleep(0)
        # keep_client 指纹未变保留在缓存中，change_client 已出队但因在途尚未关闭
        assert "keep-p" in registry.client_instance_cache[loop]
        assert "change-p" not in registry.client_instance_cache[loop]
        assert not keep_client.closed
        assert not change_client.closed
        with _CLIENT_LIFECYCLES_LOCK:
            assert _CLIENT_LIFECYCLES[change_client].in_flight == 1

        release.set()
        await inflight_task
        assert change_client.closed
        assert change_client.close_calls == 1

        # 已关闭循环调度的 aclose 不得创建未 await 的协程
        closed_loop = asyncio.new_event_loop()
        closed_loop.close()
        stale_client = _ClosableClient()
        with warnings.catch_warnings(record=True) as recorded:
            warnings.simplefilter("always")
            registry._schedule_client_aclose(closed_loop, stale_client)
        assert not any("never awaited" in str(w.message) for w in recorded)
    finally:
        config_manager.unregister_reload_callback(registry.clear_client_instance_cache)


@pytest.mark.asyncio
async def test_embedding_rate_limit_window_clamp_recovery_and_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.llm_models.model_client import embedding_rate_limit as erl

    now = 1000.0
    monkeypatch.setattr(erl.time, "monotonic", lambda: now)

    limiter = erl.EmbeddingRateLimit()
    gen0, _ = await limiter.wait()
    # 空闲 600s 后窗口内仅剩最新时间戳，触发 429 时回退最小减速间隔而非锁死为 600s
    now += 600.0
    gen1, _ = await limiter.wait()
    limiter.reduce(gen1)
    assert gen1 == gen0
    assert limiter.interval == erl.MIN_REDUCED_INTERVAL * 2
    assert limiter.halvings == 1

    # 极端高频突发时受 MIN_REDUCED_INTERVAL 下限约束
    fast_limiter = erl.EmbeddingRateLimit()
    g_fast0, _ = await fast_limiter.wait()
    now += 0.001
    await fast_limiter.wait()
    fast_limiter.reduce(g_fast0)
    assert fast_limiter.interval == erl.MIN_REDUCED_INTERVAL

    # 窗口内间隔 50s 触发 429 应受 MAX_REDUCED_INTERVAL 上限约束
    clamped = erl.EmbeddingRateLimit()
    g_clamp0, _ = await clamped.wait()
    now += 50.0
    await clamped.wait()
    clamped.reduce(g_clamp0)
    assert clamped.halvings == 1
    assert clamped.interval == erl.MAX_REDUCED_INTERVAL
    g_clamp1 = clamped._generation
    now += clamped.interval
    await clamped.wait()
    clamped.reduce(g_clamp1)
    assert clamped.halvings == 2
    assert clamped.interval == erl.MAX_REDUCED_INTERVAL

    # 连续成功达阈值可恢复一档，随后冷却时间到期完全恢复至 0
    gen_active = clamped._generation
    for _ in range(erl.RECOVERY_SUCCESS_THRESHOLD):
        clamped.record_success(gen_active)
    assert clamped.halvings == 1
    assert clamped.interval == erl.MAX_REDUCED_INTERVAL / 2

    now += erl.RECOVERY_COOLDOWN_SECONDS
    await clamped.wait()
    assert clamped.halvings == 0
    assert clamped.interval == 0.0

    # 配置重载应清空全局限流器映射
    erl.get_embedding_rate_limit("p", "https://e.invalid", "m")
    assert erl._limits
    erl.clear_embedding_rate_limits()
    assert erl._limits == {}
