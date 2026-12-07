"""LLM 客户端连接池关闭、缓存统计短路与图片限额先截断。"""

from io import BytesIO
from typing import Any, List, cast

import asyncio
import base64
import hashlib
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

    async def generate_response_async(self, **kwargs: Any) -> LLMResponseResult:
        del kwargs
        return self.result

    async def generate_response_with_context_async(self, **kwargs: Any) -> LLMResponseResult:
        context_factory = kwargs["context_factory"]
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
async def test_disabled_cache_stats_skip_prompt_and_wire_serialization(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(global_config.debug, "enable_llm_cache_stats", False)
    calls: list[str] = []

    def track_prompt(cls: type[LLMServiceClient], **kwargs: Any) -> str:
        del cls, kwargs
        calls.append("prompt")
        return "{}"

    def track_wire(cls: type[LLMServiceClient], value: Any, *, key: str = "") -> Any:
        del cls, key
        calls.append("wire")
        return value

    monkeypatch.setattr(LLMServiceClient, "_build_cache_stats_prompt_text", classmethod(track_prompt))
    monkeypatch.setattr(LLMServiceClient, "_sanitize_wire_value_for_cache_stats", classmethod(track_wire))
    if hasattr(LLMServiceClient, "_serialize_request_wire_payload"):
        monkeypatch.setattr(
            LLMServiceClient,
            "_serialize_request_wire_payload",
            classmethod(track_wire),
        )

    real_sha256 = hashlib.sha256

    def track_sha256(data: bytes) -> Any:
        calls.append("sha256")
        return real_sha256(data)

    monkeypatch.setattr("src.services.llm_service.hashlib.sha256", track_sha256)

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

    await client.generate_response("你好")

    async def context_factory(model_client: object, model_info: object = None) -> List[ContextItem]:
        del model_client, model_info
        return [ContextItemBuilder().add_text_content("上下文").build()]

    await client.generate_response_with_context(context_factory)
    await client.generate_response_for_image("看图", _png((8, 8), "red"), "png")

    assert orchestrator.context_factory_calls == 1
    assert calls == []


def test_sanitize_redacts_anthropic_base64_data_field() -> None:
    image_data = "A" * 80
    payload = {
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
    }

    sanitized = LLMServiceClient._sanitize_wire_value_for_cache_stats(payload)
    source = sanitized["messages"][0]["content"][0]["source"]
    digest = hashlib.sha256(image_data.encode("utf-8")).hexdigest()

    assert source["type"] == "base64"
    assert source["media_type"] == "image/png"
    assert source["data"] == f"<redacted_base64:sha256:{digest}>"
    assert image_data not in json.dumps(sanitized, ensure_ascii=False)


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
