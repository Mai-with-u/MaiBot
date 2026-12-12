from email.parser import BytesParser
from email.policy import default
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple, cast

import base64
import io
import json
import wave

import httpx
import pytest
from openai.types.chat import ChatCompletion
from openai.types.chat.chat_completion_chunk import ChoiceDelta

from src.config.model_configs import APIProvider, ModelInfo, ReasoningParseMode, ToolArgumentParseMode
from src.llm_models.model_client.base_client import AudioTranscriptionRequest, ResponseRequest
from src.llm_models.model_client.image_embedding_protocols import (
    _COMPATIBLE_IMAGE_EMBEDDING_PRESETS,
    CompatibleImageEmbeddingPreset,
    register_compatible_image_embedding_preset,
    resolve_compatible_image_embedding_input,
)
from src.llm_models.model_client.openai_client import OpenaiClient, _OpenAIStreamAccumulator
from src.llm_models.model_client.openai_dialects import (
    _ASR_PROTOCOLS,
    _CHAT_DIALECTS,
    _TTS_PROTOCOLS,
    CHAT_COMPLETIONS_ASR_PROTOCOL,
    OpenAIAsrProtocolSpec,
    OpenAITtsProtocolSpec,
    register_openai_asr_protocol,
    register_openai_tts_protocol,
    resolve_chat_dialect_options,
    resolve_openai_asr_request,
    resolve_tts_official_base_url,
)
from src.llm_models.model_client.openai_responses_client import OpenAIResponsesClient
from src.llm_models.payload_content.context_item import (
    AssistantMessageItem,
    ContextItemBuilder,
    ContextItemMeta,
    ContextTextPart,
    ProviderReplayFragment,
    ProviderScope,
    ReasoningItem,
    ReasoningRepresentation,
    build_provider_endpoint_fingerprint,
)
from src.llm_models.payload_content.tool_option import ToolOption


def _make_wav(seconds: int = 1) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(16000 * seconds * 2))
    return output.getvalue()


def _make_chat_response(
    *,
    content: str = "最终回答",
    reasoning_attrs: Dict[str, Any] | None = None,
) -> ChatCompletion:
    message = SimpleNamespace(content=content, tool_calls=None, **(reasoning_attrs or {}))
    return cast(
        ChatCompletion,
        SimpleNamespace(
            choices=[SimpleNamespace(message=message, finish_reason="stop")],
            model="test-chat",
            usage=None,
        ),
    )


def _sample_tool_options() -> List[ToolOption]:
    return [
        ToolOption(
            name="ping",
            description="测试工具",
            parameters_schema_override={"type": "object", "properties": {}, "required": []},
        )
    ]


# ============================================================================
# Chat Completions 方言测试
# ============================================================================


@pytest.mark.asyncio
async def test_chat_dialect_deepseek_defaults_and_explicit_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_payloads: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "chat-1",
                "object": "chat.completion",
                "created": 1,
                "model": "deepseek-reasoner",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "完成", "reasoning_content": "内部推理"},
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient",
            lambda **kwargs: http_client,
        )
        ds_client = OpenaiClient(
            APIProvider(name="ds", base_url="https://api.deepseek.com/v1", api_key="ds-key")
        )
        model = ModelInfo(
            name="ds-model",
            model_type="llm",
            model_identifier="deepseek-reasoner",
            api_provider="ds",
        )
        ds_scope = ProviderScope(
            schema_version=1,
            client_type="openai",
            provider_name="ds",
            endpoint_fingerprint=build_provider_endpoint_fingerprint("openai", str(ds_client.client.base_url)),
            model_identifier="deepseek-reasoner",
        )
        items = [
            ContextItemBuilder().add_text_content("问题").build(),
            ReasoningItem(
                meta=ContextItemMeta.create(logical_turn_id="turn-ds"),
                text_parts=("上一轮推理",),
                representation=ReasoningRepresentation.RAW_TEXT,
                replay=ProviderReplayFragment.from_payload(ds_scope, {"reasoning_content": "上一轮推理"}),
            ),
            AssistantMessageItem(
                meta=ContextItemMeta.create(logical_turn_id="turn-ds"),
                parts=(ContextTextPart(text="上轮回答"),),
            ),
        ]

        # 1) 官方域名默认开启 replay_reasoning_content 与 deepseek_web_search 工具合并
        await ds_client.get_response(
            ResponseRequest(
                model_info=model,
                context_items=items,
                tool_options=_sample_tool_options(),
                extra_params={"tools": [{"type": "deepseek_web_search"}]},
            )
        )
        first = captured_payloads[-1]
        assert first["messages"][1]["reasoning_content"] == "上一轮推理"
        assert [t["type"] for t in first["tools"]] == ["function", "deepseek_web_search"]

        # 2) 官方域名显式传 False 关闭两者
        await ds_client.get_response(
            ResponseRequest(
                model_info=model,
                context_items=items,
                tool_options=_sample_tool_options(),
                extra_params={
                    "replay_reasoning_content": False,
                    "merge_extra_tools": False,
                    "tools": [{"type": "deepseek_web_search"}],
                },
            )
        )
        second = captured_payloads[-1]
        assert "reasoning_content" not in second["messages"][1]
        assert [t["type"] for t in second["tools"]] == ["function"]
        assert "replay_reasoning_content" not in second
        assert "merge_extra_tools" not in second

        # 3) 中转/自定义代理域名默认不开启，但可通过 extra_params 显式开启且控制键不泄露
        proxy_client = OpenaiClient(
            APIProvider(name="proxy", base_url="https://relay.example.com/v1", api_key="p-key")
        )
        proxy_scope = ProviderScope(
            schema_version=1,
            client_type="openai",
            provider_name="proxy",
            endpoint_fingerprint=build_provider_endpoint_fingerprint("openai", str(proxy_client.client.base_url)),
            model_identifier="deepseek-reasoner",
        )
        proxy_items = [
            ContextItemBuilder().add_text_content("问题").build(),
            ReasoningItem(
                meta=ContextItemMeta.create(logical_turn_id="turn-proxy"),
                text_parts=("代理推理",),
                representation=ReasoningRepresentation.RAW_TEXT,
                replay=ProviderReplayFragment.from_payload(proxy_scope, {"reasoning_content": "代理推理"}),
            ),
            AssistantMessageItem(
                meta=ContextItemMeta.create(logical_turn_id="turn-proxy"),
                parts=(ContextTextPart(text="上轮"),),
            ),
        ]
        await proxy_client.get_response(
            ResponseRequest(
                model_info=model,
                context_items=proxy_items,
                tool_options=_sample_tool_options(),
                extra_params={
                    "replay_reasoning_content": True,
                    "merge_extra_tools": True,
                    "reasoning_field": "custom_thought",
                    "tools": [{"type": "web_search"}],
                },
            )
        )
        third = captured_payloads[-1]
        assert third["messages"][1]["reasoning_content"] == "代理推理"
        assert [t["type"] for t in third["tools"]] == ["function", "web_search"]
        assert "replay_reasoning_content" not in third
        assert "merge_extra_tools" not in third
        assert "reasoning_field" not in third


def test_chat_dialect_reasoning_field_and_invalid_control_types(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(_CHAT_DIALECTS, "__keep", _CHAT_DIALECTS["deepseek"])

    # Groq / OpenRouter 预设优先读取 reasoning 字段
    groq_client = OpenaiClient(APIProvider(name="groq", base_url="https://api.groq.com/openai/v1", api_key="g-key"))
    req = ResponseRequest(
        model_info=ModelInfo(name="g", model_type="llm", model_identifier="qwen-qwq", api_provider="groq"),
        context_items=[],
    )
    parser = groq_client._build_default_response_parser(req)
    parsed_groq, _ = parser(_make_chat_response(reasoning_attrs={"reasoning": "来自groq", "reasoning_content": "次选"}))
    assert parsed_groq.reasoning_content == "来自groq"

    # 自定义 reasoning_field 优先于默认键（兼容非流式与流式）
    custom_client = OpenaiClient(APIProvider(name="custom", base_url="https://custom.example/v1", api_key="c-key"))
    custom_req = ResponseRequest(
        model_info=ModelInfo(name="c", model_type="llm", model_identifier="m1", api_provider="custom"),
        context_items=[],
        extra_params={"reasoning_field": "thought_chain"},
    )
    custom_parser = custom_client._build_default_response_parser(custom_req)
    parsed_custom, _ = custom_parser(
        _make_chat_response(reasoning_attrs={"thought_chain": "专属字段", "reasoning_content": "普通字段"})
    )
    assert parsed_custom.reasoning_content == "专属字段"

    stream_handler = custom_client._build_default_stream_response_handler(custom_req)
    assert callable(stream_handler)
    chat_options, _ = resolve_chat_dialect_options(custom_client.chat_dialect, custom_req.extra_params)
    accumulator = _OpenAIStreamAccumulator(
        reasoning_parse_mode=ReasoningParseMode.AUTO,
        tool_argument_parse_mode=ToolArgumentParseMode.AUTO,
        reasoning_key=chat_options.reasoning_keys,
        logical_turn_id="turn-stream-field",
    )
    accumulator.process_delta(ChoiceDelta.model_construct(thought_chain="流式专属", content="正文"))
    assert accumulator.build_response().reasoning_content == "流式专属"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_extra",
    [
        {"replay_reasoning_content": "true"},
        {"replay_reasoning_content": 1},
        {"merge_extra_tools": "yes"},
        {"reasoning_field": ""},
        {"reasoning_field": 123},
    ],
)
async def test_chat_dialect_rejects_invalid_control_options(
    bad_extra: Dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(500)))
    monkeypatch.setattr("src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient", lambda **kwargs: http_client)
    client = OpenaiClient(APIProvider(name="custom", base_url="https://custom.example/v1", api_key="c-key"))
    try:
        with pytest.raises(ValueError):
            await client.get_response(
                ResponseRequest(
                    model_info=ModelInfo(name="c", model_type="llm", model_identifier="m1", api_provider="custom"),
                    context_items=[ContextItemBuilder().add_text_content("hi").build()],
                    extra_params=bad_extra,
                )
            )
    finally:
        await http_client.aclose()


# ============================================================================
# ASR 方言测试
# ============================================================================


@pytest.mark.asyncio
async def test_asr_protocol_registry_and_custom_path_override(monkeypatch: pytest.MonkeyPatch) -> None:
    wav = _make_wav()
    monkeypatch.setattr(
        "src.llm_models.model_client.openai_dialects._ASR_PROTOCOLS",
        dict(_ASR_PROTOCOLS),
    )

    register_openai_asr_protocol(
        OpenAIAsrProtocolSpec(
            name="acme_asr",
            endpoint_path="/acme/recognize",
            operation="acme.asr",
            send_model=True,
            matches_model=lambda base, _kind, model_id: "acme.example" in base and model_id == "acme-v1",
        )
    )

    seen: List[Tuple[str, Dict[str, bytes]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        message = BytesParser(policy=default).parsebytes(
            f"Content-Type: {request.headers['Content-Type']}\r\n\r\n".encode() + request.content
        )
        fields: Dict[str, bytes] = {}
        for part in message.iter_parts():
            name = part.get_param("name", header="content-disposition")
            payload = part.get_payload(decode=True)
            if isinstance(name, str) and isinstance(payload, bytes):
                fields[name] = payload
        seen.append((request.url.path, fields))
        return httpx.Response(200, json={"text": "识别成功"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient",
            lambda **kwargs: http_client,
        )
        # 1) 自定义注册预设自动匹配
        acme_client = OpenaiClient(APIProvider(name="acme", api_key="k", base_url="https://acme.example/v1"))
        acme_model = ModelInfo(name="a", api_provider="acme", model_type="asr", model_identifier="acme-v1")
        resp1 = await acme_client.get_audio_transcriptions(
            AudioTranscriptionRequest(acme_model, base64.b64encode(wav).decode())
        )
        assert resp1.content == "识别成功"
        assert seen[0][0] == "/v1/acme/recognize"
        assert "model" in seen[0][1]

        # 2) asr_protocol="deepseek" 与 audio_transcription_path 组合覆盖路径（仍使用 deepseek 预处理与不传 model）
        relay_client = OpenAIResponsesClient(
            APIProvider(name="relay", api_key="k", base_url="https://relay.example/v1")
        )
        relay_model = ModelInfo(
            name="r",
            api_provider="relay",
            model_type="asr",
            model_identifier="custom-ds-asr",
            extra_params={"asr_protocol": "deepseek", "audio_transcription_path": "/proxy/asr"},
        )
        resp2 = await relay_client.get_audio_transcriptions(
            AudioTranscriptionRequest(
                relay_model,
                base64.b64encode(wav).decode(),
                extra_params=dict(relay_model.extra_params),
            )
        )
        assert resp2.content == "识别成功"
        assert seen[1][0] == "/v1/proxy/asr"
        assert "model" not in seen[1][1]
        assert "asr_protocol" not in seen[1][1]
        assert "audio_transcription_path" not in seen[1][1]

        # 3) 未知 asr_protocol 抛 ValueError
        with pytest.raises(ValueError, match="未知的 ASR 协议"):
            await relay_client.get_audio_transcriptions(
                AudioTranscriptionRequest(
                    relay_model,
                    base64.b64encode(wav).decode(),
                    extra_params={"asr_protocol": "missing_proto"},
                )
            )


# ============================================================================
# TTS 方言测试
# ============================================================================


@pytest.mark.asyncio
async def test_tts_supports_standard_openai_declarative_template_and_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wav = _make_wav()
    monkeypatch.setattr(
        "src.llm_models.model_client.openai_dialects._TTS_PROTOCOLS",
        dict(_TTS_PROTOCOLS),
    )

    captured: List[Tuple[str, Dict[str, Any], str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append((request.url.path, body, request.headers.get("accept", "")))
        if body.get("response_format") == "mp3":
            return httpx.Response(200, content=b"ID3mp3bytes")
        return httpx.Response(200, content=wav)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient",
            lambda **kwargs: http_client,
        )
        client = OpenaiClient(APIProvider(name="openai", api_key="k", base_url="https://api.openai.com/v1"))

        # 1) 标准 OpenAI 模型开箱即用
        audio_std = await client.synthesize_speech("gpt-4o-mini-tts", "你好世界", "alloy")
        assert audio_std.media_type == "audio/wav" and audio_std.data == wav
        assert captured[-1][0] == "/v1/audio/speech"
        assert captured[-1][1] == {"model": "gpt-4o-mini-tts", "input": "你好世界", "voice": "alloy", "response_format": "wav"}
        assert captured[-1][2] == "audio/wav"

        # 标准模型未传 voice_id 时报错
        with pytest.raises(ValueError, match="voice_id"):
            await client.synthesize_speech("tts-1", "你好", None)

        # 2) 声明式 tts_path + tts_body + mp3 格式
        audio_custom = await client.synthesize_speech(
            "custom-tts",
            "自定义文本",
            "narrator",
            extra_params={
                "tts_path": "/speech/synth",
                "tts_body": {
                    "model_name": "{model}",
                    "content": "{text}",
                    "speaker": "{voice_id}",
                    "response_format": "mp3",
                },
            },
        )
        assert audio_custom.media_type == "audio/mpeg" and audio_custom.data == b"ID3mp3bytes"
        assert captured[-1][0] == "/v1/speech/synth"
        assert captured[-1][1] == {
            "model_name": "custom-tts",
            "content": "自定义文本",
            "speaker": "narrator",
            "response_format": "mp3",
        }
        assert captured[-1][2] == "audio/mpeg"

        # 3) 注册自定义 TTS 协议预设并生效
        register_openai_tts_protocol(
            OpenAITtsProtocolSpec(
                name="acme_tts",
                endpoint_path="/acme/tts",
                build_body=lambda model, text, voice, extra: {**extra, "m": model, "t": text, "v": voice},
                official_base_url="https://tts.acme.example/v1",
                matches_model=lambda _base, model: model == "acme-tts-1",
            )
        )
        assert resolve_tts_official_base_url("acme-tts-1") == "https://tts.acme.example/v1"
        assert resolve_tts_official_base_url("deepseek-tts") == "https://api.deepseek.com"
        assert resolve_tts_official_base_url("step-tts-mini") == "https://api.stepfun.com/v1"
        assert resolve_tts_official_base_url("tts-1") is None

        audio_reg = await client.synthesize_speech("acme-tts-1", "注册协议", "v1")
        assert audio_reg.data == wav
        assert captured[-1][0] == "/v1/acme/tts"
        assert captured[-1][1] == {"m": "acme-tts-1", "t": "注册协议", "v": "v1"}

        with pytest.raises(ValueError, match="未知的 TTS 协议"):
            await client.synthesize_speech("tts-1", "hi", "alloy", extra_params={"tts_protocol": "unknown"})


# ============================================================================
# 嵌入兼容预设注册表测试
# ============================================================================


def test_compatible_image_embedding_preset_registry_returns_isolated_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.llm_models.model_client.image_embedding_protocols._COMPATIBLE_IMAGE_EMBEDDING_PRESETS",
        dict(_COMPATIBLE_IMAGE_EMBEDDING_PRESETS),
    )
    assert resolve_compatible_image_embedding_input("https://api.siliconflow.cn/v1") == {"image": "{data_uri}"}

    register_compatible_image_embedding_preset(
        CompatibleImageEmbeddingPreset(
            name="custom_compat",
            matches_base_url=lambda host, path: host == "embed.acme.test" and path == "/v1",
            input_template={"nested": {"img": "{base64}"}},
        )
    )
    first = resolve_compatible_image_embedding_input("https://embed.acme.test/v1")
    assert first == {"nested": {"img": "{base64}"}}
    assert first is not None
    first["nested"]["img"] = "mutated"
    second = resolve_compatible_image_embedding_input("https://embed.acme.test/v1")
    assert second == {"nested": {"img": "{base64}"}}


def test_resolve_openai_asr_request_matches_mimo_and_preserves_chat_completions_format() -> None:
    mimo_spec = resolve_openai_asr_request(
        base_url="https://relay.example/v1",
        model_type="asr",
        model_identifier="mimo-v2.5-asr",
        extra_params=None,
    )
    assert mimo_spec.protocol == CHAT_COMPLETIONS_ASR_PROTOCOL
    assert mimo_spec.request_format == "chat_completions_input_audio"
    assert mimo_spec.endpoint == "/chat/completions"

    host_spec = resolve_openai_asr_request(
        base_url="https://api.xiaomimimo.com/v1",
        model_type="asr",
        model_identifier="speech-asr-preview",
        extra_params=None,
    )
    assert host_spec.protocol == CHAT_COMPLETIONS_ASR_PROTOCOL
    assert host_spec.request_format == "chat_completions_input_audio"

    default_spec = resolve_openai_asr_request(
        base_url="https://api.openai.com/v1",
        model_type="asr",
        model_identifier="gpt-transcribe",
        extra_params=None,
    )
    assert default_spec.protocol == "openai"
    assert default_spec.request_format == "multipart"
