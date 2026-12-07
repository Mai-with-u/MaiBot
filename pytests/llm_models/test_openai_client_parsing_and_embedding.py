from types import SimpleNamespace
from typing import Any, Dict, Literal, Protocol, cast

import json

import httpx
import pytest
from openai import AsyncOpenAI, omit
from openai.types.chat import ChatCompletion
from openai.types.chat.chat_completion_chunk import ChoiceDelta

from src.config.model_configs import APIProvider, ModelInfo, ReasoningParseMode, ToolArgumentParseMode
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
