from email.parser import BytesParser
from email.policy import default
from types import SimpleNamespace
from typing import Any, ClassVar, Dict, List, cast
from unittest.mock import AsyncMock, Mock

import base64
import io
import json
import wave

import httpx
import pytest

from src.chat.message_receive.chat_manager import BotChatSession
from src.chat.replyer import maisaka_generator_base as generator_module
from src.chat.replyer.maisaka_generator_base import BaseMaisakaReplyGenerator, MaisakaReplyContext
from src.chat.replyer.prompt_profiles import (
    _REPLY_PROMPT_PROFILES,
    ReplyPromptProfileSpec,
    is_dedicated_replyer_model,
    register_reply_prompt_profile,
    resolve_reply_prompt_profile,
    select_dedicated_replyer_test_model,
)
from src.common.data_models.llm_service_data_models import LLMResponseResult
from src.common.prompt_i18n import load_prompt
from src.config.model_configs import APIProvider, ModelInfo, provider_configuration_errors
from src.desktop_pet.service import desktop_pet_service
from src.llm_models.model_client.anthropic_client import AnthropicClient
from src.llm_models.model_client.base_client import (
    AudioTranscriptionRequest,
    BaseClient,
    ClientProviderRegistration,
    EmbeddingRequest,
    ImageEmbeddingRequest,
    ResponseRequest,
    client_registry,
    client_supports_reasoning_continuation,
    client_type_requires_base_url,
)
from src.llm_models.model_client.gemini_client import GeminiClient
from src.llm_models.model_client.openai_client import OpenaiClient
from src.llm_models.model_client.openai_responses_client import OpenAIResponsesClient
from src.llm_models.payload_content.context_item import (
    ContextItemBuilder,
    ContextItemMeta,
    ReasoningItem,
    ReasoningRepresentation,
)
from src.plugin_runtime.host.hook_dispatcher import HookDispatchResult


def _make_wav() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(32000))
    return buf.getvalue()


def test_reply_prompt_profile_resolution_and_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.chat.replyer.prompt_profiles._REPLY_PROMPT_PROFILES",
        dict(_REPLY_PROMPT_PROFILES),
    )

    # 显式 prompt_profile 优先于名称/标识推断
    renamed_model = ModelInfo(
        model_type="llm",
        name="my-renamed-chat",
        model_identifier="deepseek-chat",
        api_provider="custom",
        extra_params={"prompt_profile": "mai_replier"},
    )
    assert resolve_reply_prompt_profile(renamed_model).name == "mai_replier"
    assert is_dedicated_replyer_model(renamed_model) is True

    # Dict 格式（WebUI 配置）与 ModelInfo 格式保持一致的分隔符归一化
    for raw in ("v2p1-raw", "v2p1_raw", "v2p1_contract", "mai_replier_v7", "mai-replier-today"):
        assert is_dedicated_replyer_model({"model_identifier": raw}) is True
    assert is_dedicated_replyer_model({"name": "mai-replier", "model_identifier": "custom-id"}) is True

    for bad_profile in ("", 123, "unknown_profile"):
        bad_model = ModelInfo(
            model_type="llm",
            name="m",
            model_identifier="id",
            api_provider="p",
            extra_params={"prompt_profile": bad_profile},
        )
        with pytest.raises(ValueError):
            resolve_reply_prompt_profile(bad_model)

    # 连接测试模型选择不再写死在路由中
    models = [
        {"name": "today", "model_type": "llm", "model_identifier": "mai_replier_today"},
        {"name": "default", "model_type": "llm", "model_identifier": "mai_replier"},
    ]
    selected = select_dedicated_replyer_test_model("https://openzako.ai/v1/", models)
    assert selected is not None
    assert selected[0].name == "mai_replier"
    assert selected[1] == models[1]
    assert select_dedicated_replyer_test_model("https://api.openai.com/v1", models) is None

    # 注册自定义档位可不改核心代码自动匹配
    register_reply_prompt_profile(
        ReplyPromptProfileSpec(
            name="custom_role",
            uses_mai_replier_templates=False,
            allows_super_creative_mode=False,
            blocked_phrases=("禁止词",),
            blocked_phrase_retry_reason="命中禁止词",
            matches_model=lambda name, _mid: name == "role-special",
        )
    )
    assert resolve_reply_prompt_profile({"name": "role-special", "model_identifier": "x"}).name == "custom_role"


@pytest.mark.asyncio
async def test_prompt_profile_extra_param_never_leaks_to_openai_or_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wav = _make_wav()
    seen: List[tuple[str, Dict[str, Any] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        content_type = request.headers.get("content-type", "")
        if "multipart/form-data" in content_type:
            msg = BytesParser(policy=default).parsebytes(
                f"Content-Type: {content_type}\r\n\r\n".encode() + request.content
            )
            fields = {
                part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
                for part in msg.iter_parts()
            }
            assert b"prompt_profile" not in fields and "prompt_profile" not in fields
            seen.append((request.url.path, None))
            return httpx.Response(200, json={"text": "ok"})

        body = json.loads(request.content.decode("utf-8"))
        assert "prompt_profile" not in body
        seen.append((request.url.path, body))
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]})
        if request.url.path.endswith("/responses"):
            return httpx.Response(
                200,
                json={
                    "id": "resp-1",
                    "object": "response",
                    "created_at": 1,
                    "status": "completed",
                    "model": "gpt-5",
                    "output": [
                        {
                            "id": "msg-1",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": "responses ok", "annotations": []}],
                        }
                    ],
                },
            )
        if request.url.path.endswith("/audio/speech"):
            return httpx.Response(200, content=wav)
        return httpx.Response(
            200,
            json={
                "id": "chat-1",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-4o",
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "hi"}}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        monkeypatch.setattr(
            "src.llm_models.model_client.openai_client.DefaultAsyncHttpxClient",
            lambda **kwargs: http_client,
        )
        provider = APIProvider(name="oai", base_url="https://api.openai.com/v1", api_key="k")
        chat_client = OpenaiClient(provider)
        responses_client = OpenAIResponsesClient(provider)

        extra = {"prompt_profile": "mai_replier"}
        await chat_client.get_response(
            ResponseRequest(
                model_info=ModelInfo(name="m", model_type="llm", model_identifier="gpt-4o", api_provider="oai"),
                context_items=[ContextItemBuilder().add_text_content("hello").build()],
                extra_params=dict(extra),
            )
        )
        await responses_client.get_response(
            ResponseRequest(
                model_info=ModelInfo(name="m", model_type="llm", model_identifier="gpt-5", api_provider="oai"),
                context_items=[ContextItemBuilder().add_text_content("hello").build()],
                extra_params=dict(extra),
            )
        )
        await chat_client.get_embedding(
            EmbeddingRequest(
                model_info=ModelInfo(name="e", model_type="embedding", model_identifier="emb", api_provider="oai"),
                embedding_input="hello",
                extra_params=dict(extra),
            )
        )
        await chat_client.get_image_embedding(
            ImageEmbeddingRequest(
                model_info=ModelInfo(
                    name="ie", model_type="image_embedding", model_identifier="v-emb", api_provider="oai"
                ),
                image_bytes=b"img",
                mime_type="image/png",
                preprocess_version="v1",
                extra_params={"image_embedding_input": "{data_uri}", **extra},
            )
        )
        await chat_client.synthesize_speech("tts-1", "你好", "alloy", extra_params=dict(extra))
        await chat_client.get_audio_transcriptions(
            AudioTranscriptionRequest(
                model_info=ModelInfo(name="a", model_type="asr", model_identifier="asr-1", api_provider="oai"),
                audio_base64=base64.b64encode(wav).decode(),
                extra_params={"audio_transcription_path": "/custom/asr", **extra},
            )
        )
    assert len(seen) == 6


def test_client_capability_flags_drive_base_url_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    assert BaseClient.requires_base_url is True
    assert GeminiClient.requires_base_url is False
    assert BaseClient.supports_reasoning_continuation is False
    assert AnthropicClient.supports_reasoning_continuation is False
    assert GeminiClient.supports_reasoning_continuation is False
    assert OpenaiClient.supports_reasoning_continuation is False
    assert OpenAIResponsesClient.supports_reasoning_continuation is True

    assert client_type_requires_base_url("gemini") is False
    assert client_type_requires_base_url("openai") is True
    assert provider_configuration_errors(APIProvider(name="gem", base_url="", client_type="gemini")) == []
    assert provider_configuration_errors(APIProvider(name="oai", base_url="", client_type="openai")) != []

    class CustomOptionalUrlClient(BaseClient):
        requires_base_url: ClassVar[bool] = False

        async def get_response(self, request):
            raise NotImplementedError

        async def get_embedding(self, request):
            raise NotImplementedError

        async def get_audio_transcriptions(self, request):
            raise NotImplementedError

        def get_support_image_formats(self) -> List[str]:
            return []

    monkeypatch.setattr(client_registry, "client_registry", dict(client_registry.client_registry))
    client_registry.register_provider(
        ClientProviderRegistration(client_type="custom.no_url", factory=CustomOptionalUrlClient, builtin=True)
    )
    assert client_type_requires_base_url("custom.no_url") is False
    assert (
        provider_configuration_errors(APIProvider(name="custom", base_url="", client_type="custom.no_url")) == []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("client_type", ["openai", "anthropic", "gemini"])
async def test_replyer_regenerates_on_reasoning_only_for_non_continuation_clients(
    monkeypatch: pytest.MonkeyPatch,
    client_type: str,
) -> None:
    monkeypatch.setattr(generator_module.global_config.debug, "save_maisaka_reasoning", False)
    monkeypatch.setattr(generator_module.global_config.experimental, "super_creative_mode", False)
    monkeypatch.setattr(generator_module.global_config.debug, "gemini_reply_compatibility", False)
    monkeypatch.setattr(generator_module.global_config.personality, "multiple_probability", 0)
    monkeypatch.setattr(generator_module, "resolve_enable_visual_planner", lambda: False)
    monkeypatch.setattr(desktop_pet_service, "notify_thinking", AsyncMock())

    model_info = ModelInfo(
        model_type="llm",
        name="custom-replyer",
        model_identifier="generic-model",
        api_provider="test-provider",
        extra_params={"prompt_profile": "mai_replier"},
    )
    reasoning_only = LLMResponseResult(
        output_items=(
            ReasoningItem(
                meta=ContextItemMeta.create(item_id="r1"),
                text_parts=("思考内容",),
                representation=ReasoningRepresentation.RAW_TEXT,
            ),
        ),
        model_name="custom-replyer",
    )
    bad_phrase = LLMResponseResult.from_portable_output(response="请发个句号给我", model_name="custom-replyer")
    final_ok = LLMResponseResult.from_portable_output(response="正常回复正文", model_name="custom-replyer")
    queue = [reasoning_only, bad_phrase, final_ok]
    seen_prompts: List[str] = []

    async def generate_response_with_context(context_factory, options):
        del options
        client = SimpleNamespace(api_provider=SimpleNamespace(client_type=client_type))
        assert client_supports_reasoning_continuation(client) is False
        items = await context_factory(client, model_info)
        seen_prompts.append(str(items[-1]))
        return queue.pop(0)

    model = SimpleNamespace(task_name="replyer", generate_response_with_context=generate_response_with_context)
    generator = BaseMaisakaReplyGenerator(
        chat_stream=cast(BotChatSession, SimpleNamespace(session_id="test-session", is_group_session=True)),
        llm_client_cls=lambda **kwargs: model,
        load_prompt_func=load_prompt,
    )
    monkeypatch.setattr(generator, "_persist_reply_preview", Mock())
    monkeypatch.setattr(generator, "_build_chat_attention_block", lambda session_id: "")
    monkeypatch.setattr(generator, "_build_reply_context", AsyncMock(return_value=MaisakaReplyContext()))
    monkeypatch.setattr(
        generator,
        "_get_runtime_manager",
        lambda: SimpleNamespace(
            has_hook_handlers=lambda _name: True,
            invoke_hook=AsyncMock(side_effect=lambda name, **kw: HookDispatchResult(name, kw)),
        ),
    )

    assert generator.generation_dependencies(model_info) == ("reply_target",)
    success, result = await generator.generate_reply_with_context(
        reply_reason="测试恢复",
        stream_id="test-session",
        chat_history=[],
    )
    assert success is True
    assert result.completion.response_text == "正常回复正文"
    assert len(seen_prompts) == 3
