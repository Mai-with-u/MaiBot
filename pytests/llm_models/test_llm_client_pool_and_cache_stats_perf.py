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
