"""模型路由测试

验证 Gemini 提供商连接测试会使用查询参数传递 API Key，
并且不会回退到 OpenAI 兼容接口使用的 Bearer 认证方式。
"""

from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Dict, List, TypeVar, cast
from unittest.mock import AsyncMock, Mock

import base64
import importlib
import struct
import sys
import zlib

import pytest


def load_model_routes(monkeypatch: pytest.MonkeyPatch):
    """在导入路由前 stub 配置与认证依赖模块，避免测试时触发真实初始化。"""
    from src.config.model_configs import ModelTaskConfig

    class DummyConfigManager:
        def get_model_config(self):
            return SimpleNamespace(models=[], api_providers=[], model_task_config=ModelTaskConfig())

        def register_reload_callback(self, callback: Any) -> None:
            return None

    config_module = ModuleType("src.config.config")
    config_module.__dict__["MODEL_CONFIG_PATH"] = Path("model_config.toml")
    config_module.__dict__["config_manager"] = DummyConfigManager()
    config_module.__dict__["global_config"] = SimpleNamespace()
    monkeypatch.setitem(sys.modules, "src.config.config", config_module)

    sys.modules.pop("src.webui.routers.model", None)
    return importlib.import_module("src.webui.routers.model")


def stub_test_client(routes, monkeypatch: pytest.MonkeyPatch) -> Mock:
    def create_client(provider, *, force_new):
        assert force_new
        return SimpleNamespace(api_provider=provider, aclose=AsyncMock(), get_support_image_formats=lambda: ["png"])

    factory = Mock(side_effect=create_client)
    monkeypatch.setattr(routes.client_registry, "get_client_class_instance", factory)
    return factory


@pytest.mark.asyncio
@pytest.mark.parametrize("content, status", [(None, 500), ("[[models]", 500), ("models = []", 404)])
async def test_lookup_distinguishes_config_errors_from_unknown_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: str | None, status: int
) -> None:
    routes = load_model_routes(monkeypatch)
    path = tmp_path / "model_config.toml"
    monkeypatch.setattr(routes, "MODEL_CONFIG_PATH", path)
    monkeypatch.delenv("MAIBOT_SHARED_MODEL_CATALOG", raising=False)
    if content is not None:
        path.write_text(content, encoding="utf-8")
    with pytest.raises(routes.HTTPException) as model_error:
        await routes.test_model_capability(routes.ModelTestRequest(model_name="unknown"))
    with pytest.raises(routes.HTTPException) as provider_error:
        await routes.test_provider_connection_by_name(provider_name="unknown")
    for error in (model_error.value, provider_error.value):
        assert error.status_code == status
        if status == 500:
            assert isinstance(error.__cause__, (OSError, ValueError))


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", ["v2p1-raw", "mai_replier_v6", "mai_replier_v7", "mai_replier", "mai_replier_today"])
@pytest.mark.parametrize("response, expected_success", [("我也想出去走走了", True), ("  ", False)])
async def test_replyer_model_uses_chat_reply_instead_of_tools(
    monkeypatch: pytest.MonkeyPatch, identifier: str, response: str, expected_success: bool
) -> None:
    """专用回复模型应使用真实回复模板，正文为空才判失败，不要求工具调用。"""
    model_routes = load_model_routes(monkeypatch)
    stub_test_client(model_routes, monkeypatch)
    model = {"name": "V麦回复", "model_type": "llm", "model_identifier": identifier, "visual": True, "api_provider": "Fake"}
    provider = {"name": "Fake", "base_url": "https://saved.test/v1"}
    monkeypatch.setattr(model_routes, "read_effective_config", lambda path: {"models": [model], "api_providers": [provider]})
    from src.llm_models.model_client.base_client import APIResponse
    from src.llm_models.payload_content.context_item import build_portable_output_items, get_item_text

    messages = []

    async def attempt(self, api_provider, client, request, model_name):
        assert request.model_info.model_identifier == identifier
        assert request.trace_context.task_name == "replyer"
        assert request.tool_options is None
        assert api_provider is client.api_provider
        messages.extend(request.context_items)
        return APIResponse(output_items=build_portable_output_items(content=response, logical_turn_id="reply-test"))

    monkeypatch.setattr(model_routes.LLMOrchestrator, "_attempt_request_on_model_with_timeout", attempt)
    result = await model_routes.test_model_capability(model_routes.ModelTestRequest(model_name="V麦回复"))

    assert result.success is expected_success
    assert result.test_kind == "replyer"
    assert result.visual_tested is False
    assert result.tool_call_ok is False
    assert len(messages) == 2
    assert "麦麦" in get_item_text(messages[0])
    assert "散步" in get_item_text(messages[1])
    assert "{" not in get_item_text(messages[1])
    if not expected_success:
        assert result.error == "模拟 replyer 任务未返回回复正文"


@pytest.mark.asyncio
async def test_replyer_provider_connection_runs_reply_task(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """提供商连接按钮也通过实际回复验证，优先使用 mai_replier，不走通用网络探测。"""
    model_routes = load_model_routes(monkeypatch)
    (tmp_path / "model_config.toml").write_text(
        '''
[[api_providers]]
name = "renamed-provider"
base_url = "https://openzako.ai/v1/"
[[models]]
name = "mai_replier_today"
api_provider = "renamed-provider"
model_identifier = "mai_replier_today"
model_type = "llm"
[[models]]
name = "mai_replier"
api_provider = "renamed-provider"
model_identifier = "mai_replier"
model_type = "llm"
''', encoding="utf-8",
    )
    monkeypatch.setattr(model_routes, "MODEL_CONFIG_PATH", tmp_path / "model_config.toml")

    async def fake_model_test(model, provider):
        assert provider["name"] == model["api_provider"] == "renamed-provider"
        assert model["name"] == "mai_replier"
        return model_routes.ModelTestResponse(
            success=True, model_name=model["name"], visual_tested=False,
            tool_call_ok=False, test_kind="replyer", latency_ms=12.0,
        )

    async def unexpected_generic_test(**kwargs):
        pytest.fail("麦麦特调回复不应执行通用连接测试")

    monkeypatch.setattr(model_routes, "_test_configured_model", fake_model_test)
    monkeypatch.setattr(model_routes, "_test_provider_connection", unexpected_generic_test)
    result = await model_routes.test_provider_connection_by_name(provider_name="renamed-provider")
    assert result["network_ok"] is True
    assert result["api_key_valid"] is True
    assert result["latency_ms"] == 12.0


class FakeResponse:
    """简化版 HTTP 响应对象。"""

    def __init__(self, status_code: int):
        self.status_code = status_code


_ResponseT = TypeVar("_ResponseT")


def build_async_client_factory(
    responses: List[_ResponseT],
    calls: List[Dict[str, Any]],
):
    """构造一个可记录请求参数的 AsyncClient 替身。"""

    response_iter = iter(responses)

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any):
            self.args = args
            self.kwargs = kwargs

        async def __aenter__(self) -> "FakeAsyncClient":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

        async def get(
            self,
            url: str,
            headers: dict[str, Any] | None = None,
            params: dict[str, Any] | None = None,
        ) -> _ResponseT:
            calls.append(
                {
                    "url": url,
                    "headers": headers or {},
                    "params": params or {},
                }
            )
            return next(response_iter)

    return FakeAsyncClient


@pytest.mark.asyncio
async def test_test_provider_connection_uses_query_api_key_for_gemini(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gemini 连接测试应通过查询参数传递 API Key。"""
    model_routes = load_model_routes(monkeypatch)
    calls: list[dict[str, Any]] = []
    fake_client_class = build_async_client_factory(
        responses=[FakeResponse(200), FakeResponse(200)],
        calls=calls,
    )
    monkeypatch.setattr(model_routes.httpx, "AsyncClient", fake_client_class)

    result = await model_routes._test_provider_connection(
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_key="valid-gemini-key",
        client_type="gemini",
    )

    assert result["network_ok"] is True
    assert result["api_key_valid"] is True
    assert len(calls) == 2

    network_call = calls[0]
    validation_call = calls[1]

    assert network_call["url"] == "https://generativelanguage.googleapis.com/v1beta"
    assert network_call["headers"] == {}
    assert network_call["params"] == {}

    assert validation_call["url"] == "https://generativelanguage.googleapis.com/v1beta/models"
    assert validation_call["params"] == {"key": "valid-gemini-key"}
    assert validation_call["headers"] == {"Content-Type": "application/json"}
    assert "Authorization" not in validation_call["headers"]


@pytest.mark.asyncio
@pytest.mark.parametrize("base_url", ["https://example.com/v1", "http://localhost:11434/v1", "http://192.168.1.10:8000/v1"])
async def test_test_provider_connection_uses_bearer_auth_for_openai_compatible(
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
) -> None:
    """非 Gemini 提供商连接测试应继续使用 Bearer 认证。"""
    model_routes = load_model_routes(monkeypatch)
    calls: list[dict[str, Any]] = []
    fake_client_class = build_async_client_factory(
        responses=[FakeResponse(200), FakeResponse(200)],
        calls=calls,
    )
    monkeypatch.setattr(model_routes.httpx, "AsyncClient", fake_client_class)

    result = await model_routes._test_provider_connection(
        base_url=base_url,
        api_key="valid-openai-key",
        client_type="openai",
    )

    assert result["network_ok"] is True
    assert result["api_key_valid"] is True
    assert len(calls) == 2

    validation_call = calls[1]

    assert validation_call["url"] == f"{base_url}/models"
    assert validation_call["params"] == {}
    assert validation_call["headers"]["Content-Type"] == "application/json"
    assert validation_call["headers"]["Authorization"] == "Bearer valid-openai-key"


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key", ["", " "])
@pytest.mark.parametrize("auth_type", ["bearer", "header", "query", "none"])
async def test_empty_provider_key_fetches_models_without_authentication(monkeypatch, api_key, auth_type):
    model_routes = load_model_routes(monkeypatch)
    calls = []
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": [{"id": "local-model"}]})
    monkeypatch.setattr(model_routes.httpx, "AsyncClient", build_async_client_factory([response], calls))
    provider = {"name": "local", "base_url": "http://localhost:11434/v1", "api_key": api_key, "auth_type": auth_type}
    monkeypatch.setattr(model_routes, "read_effective_config", lambda path: {"api_providers": [provider]})
    result = await model_routes.get_provider_models(provider_name="local", parser="openai", endpoint="/models")
    assert result["models"][0]["id"] == "local-model"
    assert calls[0]["headers"] == {}
    assert calls[0]["params"] == {}


@pytest.mark.asyncio
async def test_test_provider_connection_by_name_forwards_provider_client_type(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """按提供商名称测试连接时，应透传配置中的 client_type。"""
    model_routes = load_model_routes(monkeypatch)
    config_path = tmp_path / "model_config.toml"
    config_path.write_text(
        """
[[api_providers]]
name = "Gemini"
base_url = "https://generativelanguage.googleapis.com/v1beta"
api_key = "valid-gemini-key"
client_type = "gemini"
""".strip(),
        encoding="utf-8",
    )

    monkeypatch.setattr(model_routes, "MODEL_CONFIG_PATH", tmp_path / "model_config.toml")

    captured_kwargs: dict[str, Any] = {}

    async def fake_test_provider_connection(**kwargs: Any) -> dict[str, Any]:
        captured_kwargs.update(kwargs)
        return {
            "network_ok": True,
            "api_key_valid": True,
            "latency_ms": 12.34,
            "error": None,
            "http_status": 200,
        }

    monkeypatch.setattr(model_routes, "_test_provider_connection", fake_test_provider_connection)

    result = await model_routes.test_provider_connection_by_name(provider_name="Gemini")

    assert result["network_ok"] is True
    assert result["api_key_valid"] is True
    provider = captured_kwargs["provider"]
    assert isinstance(provider, model_routes.APIProvider)
    assert provider.name == "Gemini"
    assert provider.base_url == "https://generativelanguage.googleapis.com/v1beta"
    assert provider.api_key == "valid-gemini-key"
    assert provider.client_type == "gemini"


@pytest.mark.asyncio
@pytest.mark.parametrize("visual", [True, False])
async def test_test_model_capability_requires_tool_call_and_keeps_visual_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, visual: bool,
) -> None:
    """对话模型应使用保存的厂商、模型和视觉配置，并调用测试工具。"""
    model_routes = load_model_routes(monkeypatch)
    from src.llm_models.model_client.base_client import APIResponse, UsageRecord
    from src.llm_models.payload_content.context_item import ContextImagePart, ContextToolCall, build_portable_output_items

    stub_test_client(model_routes, monkeypatch)
    config_path = tmp_path / "model_config.toml"
    config_path.write_text(
        f"""
[[api_providers]]
name = "Fake"
base_url = "https://saved.test/v1"

[[models]]
name = "chat-model"
model_identifier = "chat-model-id"
model_type = "llm"
api_provider = "Fake"
visual = {str(visual).lower()}

[model_task_config.embedding]
model_list = ["other-embed-model"]
""".strip(),
        encoding="utf-8",
    )
    monkeypatch.setattr(model_routes, "MODEL_CONFIG_PATH", config_path)

    async def attempt(self, provider, client, request, model_name):
        assert provider is client.api_provider
        assert provider.base_url == "https://saved.test/v1"
        assert model_name == "chat-model"
        assert request.model_info.model_identifier == "chat-model-id"
        assert request.trace_context.task_name == "webui_model_test"
        assert request.tool_options[0].name == model_routes.MODEL_TEST_TOOL_NAME
        assert any(isinstance(part, ContextImagePart) for part in request.context_items[0].parts) is visual
        call = ContextToolCall.create(
            call_id="call-1",
            func_name=model_routes.MODEL_TEST_TOOL_NAME,
            args={"status": "ok", "echo": "maibot model test", "saw_image": visual},
        )
        return APIResponse(
            output_items=build_portable_output_items(tool_calls=[call], logical_turn_id="chat-test"),
            usage=UsageRecord(model_name, provider.name, 10, 5, 15),
        )

    monkeypatch.setattr(model_routes.LLMOrchestrator, "_attempt_request_on_model_with_timeout", attempt)
    result = await model_routes.test_model_capability(model_routes.ModelTestRequest(model_name="chat-model"))

    assert result.success is True
    assert result.visual_tested is visual
    assert result.tool_call_ok is True
    assert result.total_tokens == 15


@pytest.mark.asyncio
@pytest.mark.parametrize("last_dimension", [8, 3])
async def test_test_model_capability_tests_embedding_task_model_via_embedding(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    last_dimension: int,
) -> None:
    """运行时尚未加载新模型时，三次请求仍复用已保存的厂商配置，测试结束后关闭客户端。"""
    model_routes = load_model_routes(monkeypatch)
    factory = stub_test_client(model_routes, monkeypatch)
    config_path = tmp_path / "model_config.toml"
    config_path.write_text(
        """
[[api_providers]]
name = "Fake"
base_url = "https://saved.test/v1"

[[models]]
name = "embed-model"
model_identifier = "embed-model-id"
model_type = "embedding"
api_provider = "Fake"

[model_task_config.embedding]
model_list = ["embed-model"]
""".strip(),
        encoding="utf-8",
    )

    monkeypatch.setattr(model_routes, "MODEL_CONFIG_PATH", tmp_path / "model_config.toml")

    calls = []

    async def attempt(self, provider, client, request, model_name):
        assert provider is client.api_provider
        assert provider.base_url == "https://saved.test/v1"
        assert model_name == "embed-model"
        assert request.model_info.model_identifier == "embed-model-id"
        calls.append((client, request.embedding_input))
        return SimpleNamespace(embedding=[0.1] * (last_dimension if len(calls) == 3 else 8))

    monkeypatch.setattr(model_routes.LLMOrchestrator, "_attempt_request_on_model_with_timeout", attempt)
    result = await model_routes.test_model_capability(model_routes.ModelTestRequest(model_name="embed-model"))

    factory.assert_called_once()
    client = calls[0][0]
    assert calls == [(client, text) for text in model_routes._EMBEDDING_TEST_TEXTS]
    client.aclose.assert_awaited_once()
    assert result.test_kind == "text_embedding"
    assert result.tool_call_ok is False
    assert result.visual_tested is False
    if last_dimension == 8:
        assert result.success is True
        assert result.response == "嵌入向量维度: 8"
    else:
        assert result.success is False
        assert "向量维度不一致" in result.error


@pytest.mark.asyncio
async def test_test_model_capability_tests_visual_embedding_via_images(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """model_type 为 image_embedding 的模型应发送图片测试，而非走对话或文本嵌入。"""
    model_routes = load_model_routes(monkeypatch)
    (tmp_path / "model_config.toml").write_text(
        '[[api_providers]]\nname = "Fake"\nbase_url = "https://saved.test/v1"\n'
        '[[models]]\nname = "my-vector"\nmodel_identifier = "custom-vector-model"\n'
        'model_type = "image_embedding"\napi_provider = "Fake"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(model_routes, "MODEL_CONFIG_PATH", tmp_path / "model_config.toml")
    images: list[bytes] = []

    stub_test_client(model_routes, monkeypatch)

    async def attempt(self, provider, client, request, model_name):
        assert model_name == "my-vector"
        images.append(request.image_bytes)
        return SimpleNamespace(embedding=[0.1, 0.2], request_protocol_hash="img")

    monkeypatch.setattr(model_routes.LLMOrchestrator, "_attempt_request_on_model_with_timeout", attempt)
    result = await model_routes.test_model_capability(model_routes.ModelTestRequest(model_name="my-vector"))

    assert result.success is True
    assert result.test_kind == "image_embedding"
    assert result.embedding_dimension == 2
    assert len(images) == 3
    assert images[0].startswith(b"\x89PNG\r\n\x1a\n")
    assert images[0] == images[1]
    assert images[0] != images[2]


def test_model_test_image_base64_is_valid_png(monkeypatch: pytest.MonkeyPatch) -> None:
    """内置视觉测试图应是可被服务商正常解析的有效 PNG。"""
    model_routes = load_model_routes(monkeypatch)
    image_bytes = base64.b64decode(model_routes.MODEL_TEST_IMAGE_BASE64)

    assert image_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert struct.unpack(">II", image_bytes[16:24]) == (32, 32)

    position = 8
    chunk_types: list[bytes] = []
    while position < len(image_bytes):
        chunk_length = struct.unpack(">I", image_bytes[position : position + 4])[0]
        chunk_type = image_bytes[position + 4 : position + 8]
        chunk_data = image_bytes[position + 8 : position + 8 + chunk_length]
        chunk_crc = struct.unpack(">I", image_bytes[position + 8 + chunk_length : position + 12 + chunk_length])[0]

        assert chunk_crc == zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF
        chunk_types.append(chunk_type)
        position += 12 + chunk_length

    assert chunk_types[0] == b"IHDR"
    assert b"IDAT" in chunk_types
    assert chunk_types[-1] == b"IEND"


@pytest.mark.asyncio
@pytest.mark.parametrize("parser_arg", [None, "gemini"])
async def test_get_provider_models_delegates_gemini_polymorphically(
    monkeypatch: pytest.MonkeyPatch,
    parser_arg: str | None,
) -> None:
    """Gemini 提供商省略 parser 或显式指定 parser='gemini' 时均走 GeminiClient 多态构造与解析。"""
    model_routes = load_model_routes(monkeypatch)
    calls: list[dict[str, Any]] = []
    payload = {
        "models": [
            {"name": "models/gemini-2.5-flash", "displayName": "Gemini 2.5 Flash"},
            {"name": "models/gemini-3-pro", "displayName": "Gemini 3 Pro"},
        ]
    }
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)
    monkeypatch.setattr(model_routes.httpx, "AsyncClient", build_async_client_factory([response], calls))
    provider = {
        "name": "Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "api_key": "gem-key",
        "client_type": "gemini",
    }
    monkeypatch.setattr(model_routes, "read_effective_config", lambda path: {"api_providers": [provider]})

    result = await model_routes.get_provider_models(
        provider_name="Gemini",
        parser=parser_arg,
        endpoint="/models",
    )

    assert len(calls) == 1
    assert str(calls[0]["url"]) == "https://generativelanguage.googleapis.com/v1beta/models"
    assert calls[0]["params"] == {"key": "gem-key"}
    assert calls[0]["headers"] == {}
    assert result["models"] == [
        {"id": "gemini-2.5-flash", "name": "Gemini 2.5 Flash", "owned_by": "google"},
        {"id": "gemini-3-pro", "name": "Gemini 3 Pro", "owned_by": "google"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "expected_url"),
    [
        ("https://api.deepseek.com/anthropic", "https://api.deepseek.com/models"),
        ("https://api.deepseek.com/anthropic/v1", "https://api.deepseek.com/models"),
        ("https://api.anthropic.com", "https://api.anthropic.com/v1/models"),
    ],
)
async def test_get_provider_models_delegates_anthropic_polymorphically(
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
    expected_url: str,
) -> None:
    """Anthropic（含 DeepSeek Messages）模型列表应通过 AnthropicClient 构造请求并解析。"""
    model_routes = load_model_routes(monkeypatch)
    calls: list[dict[str, Any]] = []
    payload = {"data": [{"id": "claude-sonnet-4", "display_name": "Claude Sonnet 4", "owned_by": "anthropic"}]}
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)
    monkeypatch.setattr(model_routes.httpx, "AsyncClient", build_async_client_factory([response], calls))
    provider = {"name": "Anthropic", "base_url": base_url, "api_key": "ant-key", "client_type": "anthropic"}
    monkeypatch.setattr(model_routes, "read_effective_config", lambda path: {"api_providers": [provider]})

    result = await model_routes.get_provider_models(provider_name="Anthropic")

    assert len(calls) == 1
    assert str(calls[0]["url"]) == expected_url
    assert calls[0]["headers"]["x-api-key"] == "ant-key"
    assert calls[0]["headers"]["anthropic-version"] == "2023-06-01"
    assert result["models"] == [{"id": "claude-sonnet-4", "name": "Claude Sonnet 4", "owned_by": "anthropic"}]


@pytest.mark.asyncio
async def test_get_models_by_url_rejects_unknown_client_type_or_parser(monkeypatch: pytest.MonkeyPatch) -> None:
    """未知 client_type 或未知 parser 均应返回 HTTP 400。"""
    model_routes = load_model_routes(monkeypatch)

    with pytest.raises(model_routes.HTTPException) as bad_client_exc:
        await model_routes.get_models_by_url(
            base_url="https://api.example.com/v1",
            api_key="k",
            client_type="unknown_client",
        )
    assert bad_client_exc.value.status_code == 400

    with pytest.raises(model_routes.HTTPException) as bad_parser_exc:
        await model_routes.get_models_by_url(
            base_url="https://api.example.com/v1",
            api_key="k",
            client_type="openai",
            parser="unknown_parser",
        )
    assert bad_parser_exc.value.status_code == 400


@pytest.mark.asyncio
async def test_test_configured_model_runs_plugin_provider_on_main_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WBE-P1-01：插件注册的 LLM Client 必须在主循环上创建、调用与关闭。"""
    from src.llm_models.model_client.base_client import APIResponse, ClientFactory, ClientProviderRegistration
    from src.llm_models.payload_content.context_item import build_portable_output_items

    model_routes = load_model_routes(monkeypatch)
    events: list[str] = []

    async def run_main(coro):
        events.append("main_loop:enter")
        try:
            return await coro
        finally:
            events.append("main_loop:exit")

    async def to_thread_probe(fn, *args, **kwargs):
        events.append(f"to_thread:{getattr(fn, '__name__', fn)}")
        return fn(*args, **kwargs)

    fake_client = SimpleNamespace(
        api_provider=None,
        aclose=AsyncMock(side_effect=lambda: events.append("client:aclose")),
        get_support_image_formats=lambda: ["png"],
    )

    def get_client(provider, *, force_new):
        assert force_new is True
        events.append("client:create")
        fake_client.api_provider = provider
        return fake_client

    async def attempt(self, api_provider, client, request, model_name):
        events.append("orchestrator:attempt")
        return APIResponse(output_items=build_portable_output_items(content="ok", logical_turn_id="plugin-test"))

    plugin_registration = ClientProviderRegistration(
        client_type="plugin.custom_llm",
        factory=cast(ClientFactory, lambda provider: fake_client),
        owner_plugin_id="plugin.provider",
    )
    monkeypatch.setattr(model_routes, "is_client_type_loaded", lambda ct: True)
    monkeypatch.setattr(model_routes.client_registry, "client_registry", {"plugin.custom_llm": plugin_registration})
    monkeypatch.setattr(model_routes.client_registry, "get_client_class_instance", get_client)
    monkeypatch.setattr(model_routes, "run_on_main_loop", run_main)
    monkeypatch.setattr(model_routes.asyncio, "to_thread", to_thread_probe)
    monkeypatch.setattr(model_routes.LLMOrchestrator, "_attempt_request_on_model_with_timeout", attempt)
    monkeypatch.setattr(model_routes, "_build_model_test_tools", lambda: [])

    result = await model_routes._test_configured_model(
        {
            "name": "插件回复模型",
            "model_type": "llm",
            "model_identifier": "mai_replier",
            "api_provider": "PluginProv",
        },
        {
            "name": "PluginProv",
            "base_url": "https://plugin.local/v1",
            "client_type": "plugin.custom_llm",
        },
    )

    assert result.success is True
    assert events[0] == "to_thread:_build_replyer_test_context_factory"
    assert events[1:3] == ["main_loop:enter", "client:create"]
    assert "to_thread:get_client_class_instance" not in events
    assert events[-2:] == ["client:aclose", "main_loop:exit"]
    assert events.index("main_loop:enter") < events.index("orchestrator:attempt") < events.index("client:aclose")


@pytest.mark.asyncio
async def test_test_provider_connection_forwards_provider_auth_headers_query_and_reuses_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WBE-P2-20：按保存配置透传鉴权头/自定义头/查询参数/模型列表路径并复用单 AsyncClient。"""
    import httpx

    model_routes = load_model_routes(monkeypatch)
    sentinel_ssl = object()
    monkeypatch.setattr(model_routes, "get_shared_ssl_context_async", AsyncMock(return_value=sentinel_ssl))

    calls: list[dict[str, Any]] = []
    client_inits: list[dict[str, Any]] = []
    base_client_factory = build_async_client_factory(
        responses=[FakeResponse(200), FakeResponse(200)],
        calls=calls,
    )

    class RecordingAsyncClient(base_client_factory):
        def __init__(self, *args: Any, **kwargs: Any):
            super().__init__(*args, **kwargs)
            client_inits.append(kwargs)

    monkeypatch.setattr(model_routes.httpx, "AsyncClient", RecordingAsyncClient)

    provider = model_routes.APIProvider(
        name="CustomAuth",
        base_url="https://api.example.com/v1/",
        api_key="secret-k",
        client_type="openai",
        auth_type="header",
        auth_header_name="X-Api-Key",
        auth_header_prefix="Token",
        default_headers={"X-Custom": "1"},
        default_query={"api-version": "2025-01"},
        model_list_endpoint="/custom/models",
    )
    result = await model_routes._test_provider_connection(provider=provider)

    assert result["network_ok"] is True
    assert result["api_key_valid"] is True
    assert len(client_inits) == 1
    assert client_inits[0]["verify"] is sentinel_ssl
    assert client_inits[0]["follow_redirects"] is False
    assert isinstance(client_inits[0]["timeout"], httpx.Timeout)
    assert len(calls) == 2
    assert calls[0]["url"] == "https://api.example.com/v1"
    assert calls[1]["url"] == "https://api.example.com/v1/custom/models"
    assert calls[1]["headers"]["X-Api-Key"] == "Token secret-k"
    assert calls[1]["headers"]["X-Custom"] == "1"
    assert calls[1]["params"] == {"api-version": "2025-01"}


@pytest.mark.asyncio
async def test_test_provider_connection_skips_key_probe_when_auth_type_is_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WBE-P2-20：auth_type='none' 时仅测网络连通性，不执行 API Key 探测。"""
    model_routes = load_model_routes(monkeypatch)
    monkeypatch.setattr(model_routes, "get_shared_ssl_context_async", AsyncMock(return_value=None))
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        model_routes.httpx,
        "AsyncClient",
        build_async_client_factory(responses=[FakeResponse(200)], calls=calls),
    )

    provider = model_routes.APIProvider(
        name="LocalOllama",
        base_url="http://127.0.0.1:11434/v1",
        api_key="ignored",
        client_type="openai",
        auth_type="none",
    )
    result = await model_routes._test_provider_connection(provider=provider)

    assert result["network_ok"] is True
    assert result["api_key_valid"] is None
    assert len(calls) == 1
