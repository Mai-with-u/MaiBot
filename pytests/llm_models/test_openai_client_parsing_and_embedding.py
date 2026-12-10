from types import SimpleNamespace
from typing import Any, Dict, Literal, Protocol, cast

import json

import httpx
import pytest
from openai import AsyncOpenAI, omit
from openai.types.chat import ChatCompletion
from openai.types.chat.chat_completion_chunk import ChoiceDelta

from src.config.model_configs import APIProvider, ModelInfo, ReasoningParseMode, ToolArgumentParseMode
from src.llm_models.exceptions import RespParseException
from src.llm_models.model_client.base_client import EmbeddingRequest, ImageEmbeddingRequest
from src.llm_models.model_client.image_embedding_protocols import (
    _NATIVE_EMBEDDING_PROTOCOLS,
    NativeEmbeddingProtocolSpec,
    register_native_embedding_protocol,
)
from src.llm_models.model_client.openai_client import (
    OpenaiClient,
    _OpenAIStreamAccumulator,
    _default_normal_response_parser,
)


MISTRAL_CONTENT = [
    {"type": "thinking", "thinking": [{"type": "text", "text": "先算乘法"}], "closed": True},
    {"type": "text", "text": "391"},
]


def _parse_mistral_message(parse_mode: ReasoningParseMode) -> Any:
    message = SimpleNamespace(content=MISTRAL_CONTENT, tool_calls=None)
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="stop")],
        model="mistral-small",
        usage=None,
    )
    parsed, _usage = _default_normal_response_parser(
        cast(ChatCompletion, response),
        reasoning_parse_mode=parse_mode,
        tool_argument_parse_mode=ToolArgumentParseMode.AUTO,
        reasoning_key="reasoning_content",
        logical_turn_id="turn-mistral",
        max_tokens=None,
        trace_context=None,
    )
    return parsed


def test_mistral_nested_thinking_blocks_split_reasoning_and_content() -> None:
    response = _parse_mistral_message(ReasoningParseMode.AUTO)

    assert response.reasoning_content == "先算乘法"
    assert response.content == "391"


def test_mistral_nested_thinking_is_hidden_when_parse_mode_is_none() -> None:
    response = _parse_mistral_message(ReasoningParseMode.NONE)

    assert response.reasoning_content is None
    assert response.content == "391"


def _accumulator(parse_mode: ReasoningParseMode = ReasoningParseMode.AUTO) -> _OpenAIStreamAccumulator:
    return _OpenAIStreamAccumulator(
        reasoning_parse_mode=parse_mode,
        tool_argument_parse_mode=ToolArgumentParseMode.AUTO,
        reasoning_key="reasoning_content",
        logical_turn_id="turn-stream",
    )


def test_stream_accumulator_keeps_nested_thinking_and_text_blocks() -> None:
    accumulator = _accumulator()
    accumulator.process_delta(
        ChoiceDelta.model_construct(
            content=[{"type": "thinking", "thinking": [{"type": "text", "text": "先算乘法"}], "closed": True}],
        )
    )
    accumulator.process_delta(ChoiceDelta.model_construct(content=[{"type": "text", "text": "391"}]))

    response = accumulator.build_response()

    assert response.reasoning_content == "先算乘法"
    assert response.content == "391"


def test_stream_accumulator_keeps_content_when_delta_also_has_reasoning() -> None:
    accumulator = _accumulator()
    accumulator.process_delta(ChoiceDelta.model_construct(content="391", reasoning_content="先算乘法"))

    response = accumulator.build_response()

    assert response.reasoning_content == "先算乘法"
    assert response.content == "391"


class _EmbeddingClient(Protocol):
    client: AsyncOpenAI

    async def _get_openai_compatible_image_embedding(
        self, request: ImageEmbeddingRequest, extra_params: Dict[str, Any]
    ) -> Any: ...

    async def _execute_embedding_request(self, request: EmbeddingRequest) -> Any: ...


def _embedding_model(model_type: Literal["embedding", "image_embedding"]) -> ModelInfo:
    return ModelInfo(
        name="embed-model",
        model_type=model_type,
        model_identifier="embed-id",
        api_provider="embed-provider",
    )


async def _capture_embedding_call(
    monkeypatch: pytest.MonkeyPatch,
    *,
    image: bool,
    extra_params: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    captured: dict[str, Any] = {}

    async def fake_create(*args: Any, **kwargs: Any) -> Any:
        captured["args"] = args
        captured["kwargs"] = kwargs
        raise RuntimeError("stop after capture")

    def fake_save(**kwargs: Any) -> None:
        captured["provider_request"] = kwargs["provider_request"]
        return None

    monkeypatch.setattr(
        "src.llm_models.model_client.openai_client.save_failed_request_snapshot",
        fake_save,
    )
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500)))
    monkeypatch.setattr(
        "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient",
        lambda **kwargs: http_client,
    )
    client = cast(
        _EmbeddingClient,
        OpenaiClient(APIProvider(name="embed-provider", base_url="https://embed.test/v1", api_key="test-key")),
    )
    monkeypatch.setattr(client.client.embeddings, "create", fake_create)
    model = _embedding_model("image_embedding" if image else "embedding")
    if image:
        request_extra = {"image_embedding_input": "{data_uri}", **extra_params}
        with pytest.raises(RuntimeError, match="stop after capture"):
            await client._get_openai_compatible_image_embedding(
                ImageEmbeddingRequest(
                    model_info=model,
                    image_bytes=b"png-bytes",
                    mime_type="image/png",
                    preprocess_version="v1",
                    extra_params=request_extra,
                ),
                request_extra,
            )
    else:
        with pytest.raises(RuntimeError, match="stop after capture"):
            await client._execute_embedding_request(
                EmbeddingRequest(model_info=model, embedding_input="你好", extra_params=dict(extra_params)),
            )
    assert captured["args"] == ()
    await http_client.aclose()
    return captured["kwargs"], captured["provider_request"]["request_kwargs"]["extra_body"]


@pytest.mark.asyncio
@pytest.mark.parametrize("image", [False, True])
async def test_embedding_defaults_encoding_format_to_float(monkeypatch: pytest.MonkeyPatch, image: bool) -> None:
    kwargs, snapshot_extra_body = await _capture_embedding_call(monkeypatch, image=image, extra_params={})

    assert "encoding_format" not in kwargs
    assert kwargs["extra_body"]["encoding_format"] == "float"
    assert snapshot_extra_body["encoding_format"] == "float"


@pytest.mark.asyncio
@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize("encoding_format", ["float", "base64"])
async def test_embedding_keeps_explicit_encoding_format_in_extra_body(
    monkeypatch: pytest.MonkeyPatch,
    image: bool,
    encoding_format: str,
) -> None:
    kwargs, snapshot_extra_body = await _capture_embedding_call(
        monkeypatch,
        image=image,
        extra_params={"encoding_format": encoding_format},
    )

    assert "encoding_format" not in kwargs
    assert kwargs["extra_body"]["encoding_format"] == encoding_format
    assert snapshot_extra_body["encoding_format"] == encoding_format


@pytest.mark.asyncio
@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize("encoding_format", [None, "", "omit"])
async def test_embedding_omit_encoding_format_stays_out_of_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    image: bool,
    encoding_format: Any,
) -> None:
    kwargs, snapshot_extra_body = await _capture_embedding_call(
        monkeypatch,
        image=image,
        extra_params={"encoding_format": encoding_format},
    )

    assert "encoding_format" not in kwargs
    assert kwargs["extra_body"]["encoding_format"] is omit
    serialized = json.dumps(snapshot_extra_body)
    assert "encoding_format" not in serialized
    assert "encoding_format" not in (snapshot_extra_body or {})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "expected_path", "response_json"),
    [
        (
            "https://ark.cn-beijing.volces.com/api/v3",
            "/api/v3/embeddings/multimodal",
            {"data": {"embedding": [0.1, 0.2]}, "usage": {"total_tokens": 12}},
        ),
        (
            "https://ark.cn-beijing.volces.com/api/coding/v3",
            "/api/coding/v3/embeddings/multimodal",
            {"data": {"embedding": [0.3, 0.4]}, "usage": {"total_tokens": 9}},
        ),
        (
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "/api/v1/services/embeddings/multimodal-embedding/multimodal-embedding",
            {"output": {"embeddings": [{"embedding": [0.5, 0.6]}]}, "usage": {"total_tokens": 15}},
        ),
    ],
)
async def test_multimodal_model_type_routes_text_and_image_to_same_native_protocol(
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
    expected_path: str,
    response_json: dict[str, Any],
) -> None:
    seen_requests: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((request.url.path, json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json=response_json)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient",
            lambda **kwargs: http_client,
        )
        client = OpenaiClient(APIProvider(name="multimodal", base_url=base_url, api_key="test-key"))
        model = ModelInfo(
            name="mm-embed",
            model_type="image_embedding",
            model_identifier="doubao-embedding-vision-251215",
            api_provider="multimodal",
        )
        text_resp = await client.get_embedding(EmbeddingRequest(model_info=model, embedding_input="记忆文本"))
        img_resp = await client.get_image_embedding(
            ImageEmbeddingRequest(
                model_info=model,
                image_bytes=b"png-bytes",
                mime_type="image/png",
                preprocess_version="v1",
            )
        )

    assert len(seen_requests) == 2
    assert seen_requests[0][0] == expected_path
    assert seen_requests[1][0] == expected_path
    assert text_resp.usage is not None and text_resp.usage.total_tokens == response_json["usage"]["total_tokens"]
    if expected_path.endswith("/embeddings/multimodal"):
        assert seen_requests[0][1]["input"] == [{"type": "text", "text": "记忆文本"}]
        assert seen_requests[1][1]["input"][0]["type"] == "image_url"
        assert text_resp.embedding == response_json["data"]["embedding"]
        assert img_resp.embedding == response_json["data"]["embedding"]
    else:
        assert seen_requests[0][1]["input"] == {"contents": [{"text": "记忆文本"}]}
        assert "image" in seen_requests[1][1]["input"]["contents"][0]
        assert text_resp.embedding == response_json["output"]["embeddings"][0]["embedding"]
        assert img_resp.embedding == response_json["output"]["embeddings"][0]["embedding"]


@pytest.mark.asyncio
async def test_standard_embedding_model_stays_on_embeddings_unless_protocol_explicitly_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, json.loads(request.content.decode("utf-8"))))
        if request.url.path.endswith("/embeddings/multimodal"):
            return httpx.Response(200, json={"data": {"embedding": [0.7, 0.8]}, "usage": {"total_tokens": 6}})
        return httpx.Response(
            200,
            json={
                "object": "list",
                "model": "text-embed",
                "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
                "usage": {"prompt_tokens": 3, "total_tokens": 3},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient",
            lambda **kwargs: http_client,
        )
        ark_client = OpenaiClient(
            APIProvider(name="ark", base_url="https://ark.cn-beijing.volces.com/api/v3", api_key="test-key")
        )
        standard_model = _embedding_model("embedding")
        standard_resp = await ark_client.get_embedding(
            EmbeddingRequest(
                model_info=standard_model,
                embedding_input="普通文本",
                extra_params={"image_embedding_input": {"image": "{data_uri}"}},
            )
        )
        assert calls[0][0] == "/api/v3/embeddings"
        assert "image_embedding_input" not in calls[0][1]
        assert standard_resp.embedding == [0.1, 0.2]

        proxy_client = OpenaiClient(
            APIProvider(name="proxy", base_url="https://proxy.example.com/api/v3", api_key="test-key")
        )
        explicit_native = await proxy_client.get_embedding(
            EmbeddingRequest(
                model_info=standard_model,
                embedding_input="走显式方舟协议",
                extra_params={"embedding_protocol": "ark"},
            )
        )
        assert calls[1][0] == "/api/v3/embeddings/multimodal"
        assert calls[1][1]["input"] == [{"type": "text", "text": "走显式方舟协议"}]
        assert explicit_native.embedding == [0.7, 0.8]

        mm_model = _embedding_model("image_embedding")
        forced_openai = await ark_client.get_embedding(
            EmbeddingRequest(
                model_info=mm_model,
                embedding_input="强制兼容端点",
                extra_params={"embedding_protocol": "openai"},
            )
        )
        assert calls[2][0] == "/api/v3/embeddings"
        assert forced_openai.embedding == [0.1, 0.2]


@pytest.mark.asyncio
async def test_declarative_custom_text_embedding_path_template_and_response_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            (request.url.path, json.loads(request.content.decode("utf-8")), dict(request.headers))
        )
        return httpx.Response(
            200,
            json={
                "output": {"embeddings": [{"embedding": [1.0, 2.0, 3.0]}]},
                "usage": {"total_tokens": 11},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient",
            lambda **kwargs: http_client,
        )
        client = OpenaiClient(APIProvider(name="custom", base_url="https://gateway.test/v1", api_key="test-key"))
        model = _embedding_model("embedding")
        resp = await client.get_embedding(
            EmbeddingRequest(
                model_info=model,
                embedding_input="自定义正文",
                extra_params={
                    "embedding_path": "/custom/embed",
                    "embedding_body": {
                        "input": [{"kind": "text", "value": "{text}"}],
                        "parameters": {"dimension": 3},
                    },
                    "embedding_response_path": "output.embeddings.0.embedding",
                    "encoding_format": "omit",
                    "headers": {"X-Custom": "yes"},
                },
            )
        )

    path, body, headers = captured[0]
    assert path == "/v1/custom/embed"
    assert headers["x-custom"] == "yes"
    assert body == {
        "model": "embed-id",
        "input": [{"kind": "text", "value": "自定义正文"}],
        "parameters": {"dimension": 3},
    }
    assert resp.embedding == [1.0, 2.0, 3.0]
    assert resp.usage is not None and resp.usage.total_tokens == 11


@pytest.mark.asyncio
async def test_protocol_registry_supports_custom_registered_spec_and_rejects_bad_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/custom-mm":
            body = json.loads(request.content.decode("utf-8"))
            assert body["text_payload"] == "注册表扩展"
            return httpx.Response(200, json={"vec": [0.9, 0.1]})
        return httpx.Response(200, json={"data": {"other": [1.0]}})

    custom_spec = NativeEmbeddingProtocolSpec(
        name="acme",
        matches_base_url=lambda host, path: host == "acme.embed.test",
        build_endpoint_url=lambda base: base.rstrip("/") + "/custom-mm",
        build_image_payload=lambda extra, model_id, uri: ({"model": model_id, "img": uri}, {}),
        build_text_payload=lambda extra, model_id, text: ({"model": model_id, "text_payload": text}, {}),
        extract_embedding=lambda raw: raw["vec"],
        extract_usage=lambda usage: None,
    )
    monkeypatch.setattr(
        "src.llm_models.model_client.image_embedding_protocols._NATIVE_EMBEDDING_PROTOCOLS",
        dict(_NATIVE_EMBEDDING_PROTOCOLS),
    )
    register_native_embedding_protocol(custom_spec)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient",
            lambda **kwargs: http_client,
        )
        client = OpenaiClient(APIProvider(name="acme", base_url="https://acme.embed.test", api_key="test-key"))
        resp = await client.get_embedding(
            EmbeddingRequest(
                model_info=_embedding_model("image_embedding"),
                embedding_input="注册表扩展",
            )
        )
        assert resp.embedding == [0.9, 0.1]

        with pytest.raises(ValueError, match="未知的嵌入原生协议"):
            await client.get_embedding(
                EmbeddingRequest(
                    model_info=_embedding_model("embedding"),
                    embedding_input="x",
                    extra_params={"embedding_protocol": "unknown_proto"},
                )
            )
        with pytest.raises(ValueError, match="同时配置"):
            await client.get_embedding(
                EmbeddingRequest(
                    model_info=_embedding_model("embedding"),
                    embedding_input="x",
                    extra_params={"embedding_protocol": "ark", "embedding_path": "/v1/other"},
                )
            )
        with pytest.raises(RespParseException):
            monkeypatch.setattr(
                "src.llm_models.model_client.openai_client.save_failed_request_snapshot",
                lambda **kwargs: None,
            )
            bad_client = OpenaiClient(
                APIProvider(name="bad", base_url="https://acme.embed.test", api_key="test-key")
            )
            await bad_client.get_embedding(
                EmbeddingRequest(
                    model_info=_embedding_model("embedding"),
                    embedding_input="x",
                    extra_params={"embedding_response_path": "missing.path"},
                )
            )


@pytest.mark.asyncio
async def test_image_embedding_error_mentions_embedding_protocol_and_template(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(500))) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient",
            lambda **kwargs: http_client,
        )
        client = OpenaiClient(APIProvider(name="relay", base_url="https://relay.example.com/v1", api_key="test-key"))

        with pytest.raises(ValueError) as exc_info:
            await client.get_image_embedding(
                ImageEmbeddingRequest(
                    model_info=_embedding_model("image_embedding"),
                    image_bytes=b"png-bytes",
                    mime_type="image/png",
                    preprocess_version="v1",
                )
            )

        message = str(exc_info.value)
        assert "embedding_protocol" in message
        assert "image_embedding_input" in message
