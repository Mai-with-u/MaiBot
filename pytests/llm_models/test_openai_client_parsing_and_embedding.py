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
) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    async def fake_create(*args: Any, **kwargs: Any) -> Any:
        captured["args"] = args
        captured["kwargs"] = kwargs
        raise RuntimeError("stop after capture")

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
    return captured["kwargs"]


@pytest.mark.asyncio
@pytest.mark.parametrize("image", [False, True])
async def test_embedding_defaults_encoding_format_to_float(monkeypatch: pytest.MonkeyPatch, image: bool) -> None:
    kwargs = await _capture_embedding_call(monkeypatch, image=image, extra_params={})

    assert "encoding_format" not in kwargs
    assert kwargs["extra_body"]["encoding_format"] == "float"


@pytest.mark.asyncio
@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize("encoding_format", ["float", "base64"])
async def test_embedding_keeps_explicit_encoding_format_in_extra_body(
    monkeypatch: pytest.MonkeyPatch,
    image: bool,
    encoding_format: str,
) -> None:
    kwargs = await _capture_embedding_call(
        monkeypatch,
        image=image,
        extra_params={"encoding_format": encoding_format},
    )

    assert "encoding_format" not in kwargs
    assert kwargs["extra_body"]["encoding_format"] == encoding_format


@pytest.mark.asyncio
@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize("encoding_format", [None, "", "omit"])
async def test_embedding_omit_encoding_format_passes_sdk_omit_in_extra_body(
    monkeypatch: pytest.MonkeyPatch,
    image: bool,
    encoding_format: Any,
) -> None:
    kwargs = await _capture_embedding_call(
        monkeypatch,
        image=image,
        extra_params={"encoding_format": encoding_format},
    )

    assert "encoding_format" not in kwargs
    assert kwargs["extra_body"]["encoding_format"] is omit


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
async def test_embedding_protocols_reject_bad_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json={"data": {"other": [1.0]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient",
            lambda **kwargs: http_client,
        )
        client = OpenaiClient(APIProvider(name="acme", base_url="https://acme.embed.test", api_key="test-key"))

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


@pytest.mark.asyncio
async def test_openai_and_responses_streams_close_on_same_tick_or_stalled_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from src.llm_models.exceptions import ReqAbortException
    from src.llm_models.model_client.base_client import ResponseRequest
    from src.llm_models.model_client.openai_responses_client import OpenAIResponsesClient
    from src.llm_models.payload_content.context_item import ContextItemBuilder

    class _FakeStream:
        def __init__(self, first_chunk: Any = None) -> None:
            self.closed = False
            self._first_chunk = first_chunk
            self._yielded = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self._first_chunk is not None and not self._yielded:
                self._yielded = True
                return self._first_chunk
            await asyncio.sleep(10)
            raise StopAsyncIteration

        async def close(self) -> None:
            self.closed = True

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(500))) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient",
            lambda **kwargs: http_client,
        )
        provider = APIProvider(name="oai", base_url="https://api.openai.com/v1", api_key="test-key")
        openai_client = OpenaiClient(provider)
        responses_client = OpenAIResponsesClient(provider)

        # 1) OpenaiClient: 收到部分正文后在静默流等待中被中断，应释放流且保留 partial_output
        chunk = SimpleNamespace(
            model="gpt-4o",
            usage=None,
            choices=[SimpleNamespace(delta=ChoiceDelta.model_construct(content="半截回复"), finish_reason=None)],
        )
        stalled_openai_stream = _FakeStream(first_chunk=chunk)
        openai_flag = asyncio.Event()

        async def _fake_chat_create(**_kwargs: Any):
            return stalled_openai_stream

        monkeypatch.setattr(openai_client.client.chat.completions, "create", _fake_chat_create)
        stream_model = ModelInfo(
            name="m", model_type="llm", model_identifier="gpt-4o", api_provider="oai", force_stream_mode=True
        )
        req_task = asyncio.create_task(
            openai_client.get_response(
                ResponseRequest(
                    model_info=stream_model,
                    context_items=[ContextItemBuilder().add_text_content("hi").build()],
                    interrupt_flag=openai_flag,
                )
            )
        )
        await asyncio.sleep(0.02)
        openai_flag.set()
        with pytest.raises(ReqAbortException) as abort_exc:
            await req_task
        assert stalled_openai_stream.closed is True
        assert abort_exc.value.partial_output is not None
        assert abort_exc.value.partial_output.content == "半截回复"

        # 2) OpenAIResponsesClient: 开流与中断同 tick 完成时，仍必须关闭流
        responses_stream = _FakeStream()
        open_fut: asyncio.Future[_FakeStream] = asyncio.get_running_loop().create_future()
        resp_flag = asyncio.Event()

        async def _fake_resp_create(**_kwargs: Any):
            return await open_fut

        monkeypatch.setattr(responses_client.client.responses, "create", _fake_resp_create)
        resp_task = asyncio.create_task(
            responses_client.get_response(
                ResponseRequest(
                    model_info=stream_model,
                    context_items=[ContextItemBuilder().add_text_content("hi").build()],
                    interrupt_flag=resp_flag,
                )
            )
        )
        await asyncio.sleep(0)
        open_fut.set_result(responses_stream)
        resp_flag.set()
        with pytest.raises(ReqAbortException):
            await resp_task
        assert responses_stream.closed is True


@pytest.mark.asyncio
async def test_responses_client_uses_adapter_skeleton_for_generation_trace_and_turn_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.llm_models.model_client.base_client import ResponseRequest
    from src.llm_models.model_client.openai_responses_client import OpenAIResponsesClient
    from src.llm_models.payload_content.context_item import ContextItemBuilder

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(500))) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient",
            lambda **kwargs: http_client,
        )
        provider = APIProvider(
            name="resp-p", base_url="https://api.openai.com/v1", api_key="test-key", client_type="openai_responses"
        )
        client = OpenAIResponsesClient(provider)

        async def _fake_create(**_kwargs: Any) -> Dict[str, Any]:
            return {
                "id": "resp_123",
                "status": "completed",
                "model": "gpt-5",
                "output": [
                    {
                        "type": "message",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "收到"}],
                    }
                ],
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 25,
                    "total_tokens": 125,
                    "input_tokens_details": {"cached_tokens": 40},
                },
            }

        monkeypatch.setattr(client.client.responses, "create", _fake_create)
        response = await client.get_response(
            ResponseRequest(
                model_info=ModelInfo(name="r", model_type="llm", model_identifier="gpt-5", api_provider="resp-p"),
                context_items=[ContextItemBuilder().add_text_content("hi").build()],
                logical_turn_id="turn-xyz",
            )
        )
        assert response.generation_trace is not None
        assert response.generation_trace.response_id == "resp_123"
        assert response.generation_trace.prompt_tokens == 100
        assert response.generation_trace.completion_tokens == 25
        assert response.generation_trace.total_tokens == 125
        assert response.generation_trace.prompt_cache_hit_tokens == 40
        assert response.generation_trace.prompt_cache_miss_tokens == 60
        assert response.output_items[0].meta.logical_turn_id == "turn-xyz"


@pytest.mark.asyncio
async def test_anthropic_stream_empty_input_json_delta_falls_back_to_empty_object() -> None:
    from src.llm_models.model_client import anthropic_client

    async def events():
        yield {"type": "message_start", "message": {"usage": {"input_tokens": 10, "output_tokens": 1}}}
        yield {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "t1", "name": "ping", "input": {}}}
        yield {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": ""}}
        yield {"type": "content_block_stop", "index": 0}
        yield {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 5}}
        yield {"type": "message_stop"}

    message = await anthropic_client._collect_stream(events())
    assert message["content"][0]["input"] == {}


def test_dead_code_removed_from_openai_client_and_context_protocol() -> None:
    from src.llm_models.model_client import openai_client as openai_client_module
    from src.llm_models.payload_content import context_protocol

    assert not hasattr(openai_client_module, "_build_image_content_part")
    assert not hasattr(OpenaiClient, "reasoning_keys")
    assert not hasattr(OpenaiClient, "reasoning_key")
    assert not hasattr(context_protocol, "prune_context_items_for_history")
    assert not hasattr(context_protocol, "select_context_items_with_protocol_closure")
    assert not hasattr(context_protocol.ContextProtocolMode, "HISTORY")
    assert hasattr(context_protocol, "validate_context_items")
    assert hasattr(context_protocol, "analyze_context_item_relations")
