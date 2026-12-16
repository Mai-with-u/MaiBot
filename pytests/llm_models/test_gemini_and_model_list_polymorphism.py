from typing import Any, Dict

import pytest

from src.config.model_configs import APIProvider
from src.llm_models.model_client.anthropic_client import AnthropicClient
from src.llm_models.model_client.base_client import BaseClient
from src.llm_models.model_client.gemini_client import (
    THINKING_BUDGET_AUTO,
    THINKING_BUDGET_DISABLED,
    GeminiClient,
)
from src.llm_models.model_client.openai_client import OpenaiClient
from src.llm_models.model_client.openai_responses_client import OpenAIResponsesClient


@pytest.mark.parametrize(
    ("model_id", "extra_params", "expected"),
    [
        # 已知 2.5 模型保持范围裁剪和禁用控制
        ("gemini-2.5-flash", {"thinking_budget": 8192}, 8192),
        ("models/gemini-2.5-flash-preview", {"thinking_budget": 0}, THINKING_BUDGET_DISABLED),
        ("gemini-2.5-pro", {"thinking_budget": 0}, 128),
        ("gemini-2.5-pro-latest", {"thinking_budget": 999999}, 32768),
        ("gemini-2.5-flash-lite-001", {"thinking_budget": 64}, 512),
        # 未知/新模型不再被静默覆盖为 -1，直接透传用户值
        ("gemini-3-flash-preview", {"thinking_budget": 4096}, 4096),
        ("gemini-3-pro", {"thinking_budget": 0}, THINKING_BUDGET_DISABLED),
        ("models/custom-gemini-alias", {"thinking_budget": 1024}, 1024),
        # 未配置或非法值回到 AUTO (-1)
        ("gemini-3-flash-preview", None, THINKING_BUDGET_AUTO),
        ("gemini-3-flash-preview", {}, THINKING_BUDGET_AUTO),
        ("gemini-3-flash-preview", {"thinking_budget": None}, THINKING_BUDGET_AUTO),
        ("gemini-3-flash-preview", {"thinking_budget": True}, THINKING_BUDGET_AUTO),
        ("gemini-3-flash-preview", {"thinking_budget": False}, THINKING_BUDGET_AUTO),
        ("gemini-3-flash-preview", {"thinking_budget": -2}, THINKING_BUDGET_AUTO),
        ("gemini-3-flash-preview", {"thinking_budget": "bad"}, THINKING_BUDGET_AUTO),
    ],
)
def test_gemini_clamp_thinking_budget_preserves_unknown_model_values(
    model_id: str,
    extra_params: Dict[str, Any] | None,
    expected: int,
) -> None:
    assert GeminiClient.clamp_thinking_budget(extra_params, model_id) == expected


def test_model_list_request_polymorphism_across_clients() -> None:
    openai_provider = APIProvider(
        name="oai",
        base_url="https://api.openai.com/v1/",
        api_key="sk-oai",
        client_type="openai",
    )
    openai_req = OpenaiClient.build_model_list_request(openai_provider, "/models")
    assert openai_req.url == "https://api.openai.com/v1/models"
    assert openai_req.headers == {"Authorization": "Bearer sk-oai"}
    assert openai_req.params == {}

    responses_req = OpenAIResponsesClient.build_model_list_request(
        APIProvider(
            name="resp-header",
            base_url="https://custom.example/v1",
            api_key="hk-1",
            client_type="openai_responses",
            auth_type="header",
            auth_header_name="X-API-Key",
            auth_header_prefix="",
        ),
        "models",
    )
    assert responses_req.url == "https://custom.example/v1/models"
    assert responses_req.headers == {"X-API-Key": "hk-1"}
    assert responses_req.params == {}

    query_req = BaseClient.build_model_list_request(
        APIProvider(
            name="q",
            base_url="https://query.example/v1",
            api_key="qk-1",
            auth_type="query",
            auth_query_name="token",
        )
    )
    assert query_req.headers == {}
    assert query_req.params == {"token": "qk-1"}

    gemini_req = GeminiClient.build_model_list_request(
        APIProvider(
            name="gem",
            base_url="https://generativelanguage.googleapis.com/v1beta/",
            api_key="gk-1",
            client_type="gemini",
            default_headers={"X-Client": "maibot"},
            default_query={"pageSize": "50"},
        ),
        "/models",
    )
    assert gemini_req.url == "https://generativelanguage.googleapis.com/v1beta/models"
    assert gemini_req.headers == {"X-Client": "maibot"}
    assert gemini_req.params == {"pageSize": "50", "key": "gk-1"}

    deepseek_ant_req = AnthropicClient.build_model_list_request(
        APIProvider(
            name="ds-ant",
            base_url="https://api.deepseek.com/anthropic",
            api_key="ds-k",
            client_type="anthropic",
        ),
        "/models",
    )
    assert deepseek_ant_req.url == "https://api.deepseek.com/models"
    assert deepseek_ant_req.headers["x-api-key"] == "ds-k"
    assert deepseek_ant_req.headers["anthropic-version"] == "2023-06-01"

    std_ant_req = AnthropicClient.build_model_list_request(
        APIProvider(
            name="ant",
            base_url="https://api.anthropic.com",
            api_key="ant-k",
            client_type="anthropic",
        ),
        "/models",
    )
    assert std_ant_req.url == "https://api.anthropic.com/v1/models"


def test_model_list_response_parsing_polymorphism() -> None:
    openai_models = OpenaiClient.parse_model_list_response(
        {"data": [{"id": "gpt-4.1", "name": "GPT 4.1", "owned_by": "openai"}, {"invalid": True}]}
    )
    assert openai_models == [{"id": "gpt-4.1", "name": "GPT 4.1", "owned_by": "openai"}]

    gemini_models = GeminiClient.parse_model_list_response(
        {"models": [{"name": "models/gemini-3-flash", "displayName": "Gemini 3 Flash"}, {"name": "gemini-pro"}]}
    )
    assert gemini_models == [
        {"id": "gemini-3-flash", "name": "Gemini 3 Flash", "owned_by": "google"},
        {"id": "gemini-pro", "name": "gemini-pro", "owned_by": "google"},
    ]


def test_gemini_http_options_bind_shared_ssl_and_disable_sdk_retries() -> None:
    from src.common.http_client import get_shared_ssl_context
    from src.llm_models.model_client.gemini_client import _build_http_options

    provider = APIProvider(
        name="gem",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_key="gk",
        client_type="gemini",
        timeout=30,
    )
    options = _build_http_options(provider)
    shared_ssl = get_shared_ssl_context()
    assert options.client_args is not None and options.client_args["verify"] is shared_ssl
    assert options.async_client_args is not None
    assert options.async_client_args["ssl"] is shared_ssl
    assert options.async_client_args["verify"] is shared_ssl
    assert options.retry_options is not None and options.retry_options.attempts == 1


@pytest.mark.asyncio
async def test_gemini_maps_aiohttp_errors_and_closes_stream_on_interrupt() -> None:
    import asyncio
    import base64
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import aiohttp

    from src.config.model_configs import ModelInfo
    from src.llm_models.exceptions import NetworkConnectionError, ReqAbortException
    from src.llm_models.model_client.base_client import (
        AudioTranscriptionRequest,
        EmbeddingRequest,
        ResponseRequest,
    )
    from src.llm_models.payload_content.context_item import ContextItemBuilder

    provider = APIProvider(name="gem", base_url="https://example.invalid", api_key="gk", client_type="gemini")
    client = GeminiClient.__new__(GeminiClient)
    client.api_provider = provider
    model = ModelInfo(name="g", model_identifier="gemini-2.5-flash", api_provider="gem", model_type="llm")

    # aiohttp.ClientError 在 response/embedding/audio 三条链路均映射为可重试 NetworkConnectionError
    client.client = SimpleNamespace(  # type: ignore[assignment]
        aio=SimpleNamespace(
            models=SimpleNamespace(
                generate_content=AsyncMock(side_effect=aiohttp.ServerDisconnectedError()),
                embed_content=AsyncMock(side_effect=aiohttp.ClientPayloadError("truncated")),
            )
        )
    )
    with pytest.raises(NetworkConnectionError):
        await client.get_response(
            ResponseRequest(model_info=model, context_items=[ContextItemBuilder().add_text_content("hi").build()])
        )
    with pytest.raises(NetworkConnectionError):
        await client.get_embedding(EmbeddingRequest(model_info=model, embedding_input="hi"))
    with pytest.raises(NetworkConnectionError):
        await client.get_audio_transcriptions(
            AudioTranscriptionRequest(model_info=model, audio_base64=base64.b64encode(b"wav").decode("ascii"))
        )

    # 流式同 tick 打开 + 中断时仍必须关闭流且可打断静默流
    class _StalledStream:
        def __init__(self) -> None:
            self.closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(10)
            raise StopAsyncIteration

        async def aclose(self) -> None:
            self.closed = True

    stream_obj = _StalledStream()
    open_future: asyncio.Future[_StalledStream] = asyncio.get_running_loop().create_future()
    interrupt_flag = asyncio.Event()

    async def fake_generate_stream(**_kwargs: Any):
        return await open_future

    client.client = SimpleNamespace(  # type: ignore[assignment]
        aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=fake_generate_stream))
    )
    stream_model = model.model_copy(update={"force_stream_mode": True})
    req_task = asyncio.create_task(
        client.get_response(
            ResponseRequest(
                model_info=stream_model,
                context_items=[ContextItemBuilder().add_text_content("hi").build()],
                interrupt_flag=interrupt_flag,
            )
        )
    )
    await asyncio.sleep(0)
    open_future.set_result(stream_obj)
    interrupt_flag.set()
    with pytest.raises(ReqAbortException):
        await req_task
    assert stream_obj.closed is True
