from types import SimpleNamespace
from typing import Any, Dict, List, cast
from unittest.mock import AsyncMock, Mock

import pytest

from src.chat.message_receive.chat_manager import BotChatSession
from src.chat.replyer import maisaka_generator_base as generator_module
from src.chat.replyer.maisaka_generator_base import BaseMaisakaReplyGenerator, MaisakaReplyContext
from src.common.data_models.llm_service_data_models import LLMResponseResult, PromptMessage
from src.common.data_models.reply_generation_data_models import ReplyGenerationResult
from src.common.prompt_i18n import load_prompt
from src.config.model_configs import ModelInfo
from src.desktop_pet.service import desktop_pet_service
from src.llm_models.model_client.base_client import GenerationAttempt, GenerationTrace
from src.llm_models.payload_content.context_item import (
    ContextItem,
    ContextItemBuilder,
    ContextItemMeta,
    ReasoningItem,
    ReasoningRepresentation,
    RoleType,
)
from src.plugin_runtime.host.hook_dispatcher import HookAbortedError, HookDispatchResult


def test_normal_replyer_persistence_returns_generation_link(monkeypatch):
    generator = object.__new__(generator_module.BaseMaisakaReplyGenerator)
    generator.request_type = "maisaka.replyer"
    monkeypatch.setattr(generator, "_resolve_session_id", lambda stream_id: stream_id)
    monkeypatch.setattr(generator_module.global_config.debug, "save_maisaka_reasoning", True)
    uri = "/api/webui/config/maisaka-prompt-preview?path=replyer%2Fsession%2F123.json"
    preview = SimpleNamespace(
        preview_web_uri=uri,
        payload={"request_items": [{"saved": "request"}], "output_items": [{"saved": "output"}]},
    )
    save = Mock(return_value=preview)
    monkeypatch.setattr(generator_module.PromptCLIVisualizer, "build_prompt_preview_access", save)
    result = ReplyGenerationResult(success=True)
    result.request_messages = cast(
        List[PromptMessage],
        [ContextItemBuilder().set_role(RoleType.User).add_text_content("你好").build()],
    )
    generator._persist_reply_preview(result, stream_id="session", reply_reason="")
    assert result.prompt_html_uri == uri
    assert result.request_messages == preview.payload["request_items"]
    assert result.output_items == preview.payload["output_items"]
    save.assert_called_once()
    assert save.call_args.kwargs["category"] == "replyer"
    assert save.call_args.kwargs["request_kind"] == "maisaka.replyer"


def test_persist_reply_preview_syncs_sanitized_generation_attempts(monkeypatch):
    generator = object.__new__(generator_module.BaseMaisakaReplyGenerator)
    generator.request_type = "maisaka.replyer"
    monkeypatch.setattr(generator, "_resolve_session_id", lambda stream_id: stream_id)
    monkeypatch.setattr(generator_module.global_config.debug, "save_maisaka_reasoning", True)
    sanitized_attempts = [{"attempt_id": "a1", "request_items": [{"sanitized": True}], "output_items": []}]
    preview = SimpleNamespace(
        preview_web_uri="/api/webui/config/maisaka-prompt-preview?path=replyer%2Fsession%2F456.json",
        payload={
            "request_items": [{"saved": "request"}],
            "output_items": [{"saved": "output"}],
            "generation_attempts": sanitized_attempts,
        },
    )
    monkeypatch.setattr(generator_module.PromptCLIVisualizer, "build_prompt_preview_access", Mock(return_value=preview))
    result = ReplyGenerationResult(
        success=True,
        generation_attempts=[{"attempt_id": "a1", "request_items": [{"raw": True}]}],
    )

    generator._persist_reply_preview(result, stream_id="session", reply_reason="")

    assert result.generation_attempts == sanitized_attempts


def _extract_serialized_item_text(item: Dict[str, Any]) -> str:
    return "".join(
        str(part.get("text", ""))
        for part in item.get("parts", [])
        if isinstance(part, dict) and part.get("type") == "text"
    )


def _make_generator_for_attempts(
    monkeypatch,
    *,
    responses: List[LLMResponseResult],
    supports_continuation: bool = False,
    hook_handler=None,
) -> BaseMaisakaReplyGenerator:
    monkeypatch.setattr(generator_module.global_config.debug, "save_maisaka_reasoning", False)
    monkeypatch.setattr(generator_module.global_config.experimental, "super_creative_mode", False)
    monkeypatch.setattr(generator_module.global_config.debug, "gemini_reply_compatibility", False)
    monkeypatch.setattr(generator_module.global_config.personality, "multiple_probability", 0)
    monkeypatch.setattr(generator_module, "resolve_enable_visual_planner", lambda: False)
    monkeypatch.setattr(desktop_pet_service, "notify_thinking", AsyncMock())

    model_info = ModelInfo(
        model_type="llm",
        name="reply-model",
        model_identifier="provider-model",
        api_provider="test-provider",
    )
    queue = list(responses)

    async def generate_response_with_context(context_factory, options):
        del options
        client = SimpleNamespace(supports_reasoning_continuation=supports_continuation)
        await context_factory(client, model_info)
        return queue.pop(0)

    model = SimpleNamespace(task_name="replyer", generate_response_with_context=generate_response_with_context)
    generator = BaseMaisakaReplyGenerator(
        chat_stream=cast(BotChatSession, SimpleNamespace(session_id="test-session", is_group_session=True)),
        llm_client_cls=lambda **kwargs: model,
        load_prompt_func=load_prompt,
    )
    monkeypatch.setattr(generator, "_build_chat_attention_block", lambda session_id: "")
    monkeypatch.setattr(generator, "_build_reply_context", AsyncMock(return_value=MaisakaReplyContext()))

    async def invoke_hook(name: str, **kwargs: Any) -> HookDispatchResult:
        if hook_handler is not None:
            hook_handler(name, kwargs)
        return HookDispatchResult(hook_name=name, kwargs=kwargs)

    runtime = SimpleNamespace(has_hook_handlers=lambda _name: True, invoke_hook=invoke_hook)
    monkeypatch.setattr(generator, "_get_runtime_manager", lambda: runtime)
    return generator


@pytest.mark.asyncio
async def test_before_model_request_only_rebuilds_changed_items(monkeypatch: pytest.MonkeyPatch) -> None:
    generator = _make_generator_for_attempts(monkeypatch, responses=[])
    original: List[ContextItem] = [ContextItemBuilder().set_role(RoleType.User).add_text_content("原文").build()]
    serialized = generator_module.serialize_prompt_items(original)
    result = HookDispatchResult(
        "maisaka.replyer.before_model_request",
        kwargs={"items": serialized, "item_schema_version": generator_module.CONTEXT_ITEM_SCHEMA_VERSION},
    )
    runtime = SimpleNamespace(has_hook_handlers=lambda _: True, invoke_hook=AsyncMock(return_value=result))
    monkeypatch.setattr(generator, "_get_runtime_manager", lambda: runtime)
    restore = Mock(wraps=generator_module.deserialize_prompt_items)
    monkeypatch.setattr(generator_module, "deserialize_prompt_items", restore)

    async def apply_hook() -> List[ContextItem]:
        return await generator._invoke_before_model_request_hook(
            request_messages=original,
            session_id="session",
            active_task_name="replyer",
            active_model_name=None,
            model_info=None,
            attempt=1,
            retry_count=0,
            reply_message=None,
            reply_reason="",
            selected_expression_ids=[],
            reply_tool_args={},
            prompt_profile="default",
        )

    assert await apply_hook() is original
    result.modified = True
    result.kwargs["reply_reason"] = "只改原因"
    assert await apply_hook() is original
    restore.assert_not_called()

    changed = [ContextItemBuilder().set_role(RoleType.User).add_text_content("改写").build()]
    result.kwargs["items"] = generator_module.serialize_prompt_items(changed)
    assert await apply_hook() == changed
    restore.assert_called_once()
    result.kwargs["items"] = "无效"
    with pytest.raises(ValueError, match="必须是列表"):
        await apply_hook()
    result.modified = False
    result.aborted = True
    with pytest.raises(HookAbortedError):
        await apply_hook()
    runtime.invoke_hook.side_effect = RuntimeError("Hook 调用失败")
    with pytest.raises(RuntimeError, match="Hook 调用失败"):
        await apply_hook()


@pytest.mark.asyncio
async def test_multi_attempt_hook_retry_preserves_distinct_attempt_snapshots(monkeypatch):
    def make_attempt(attempt_id: str, workflow_attempt: int) -> GenerationAttempt:
        return GenerationAttempt(
            attempt_id=attempt_id,
            workflow_purpose="replyer",
            workflow_attempt=workflow_attempt,
            provider_attempt=1,
            model_attempt=1,
            status="succeeded",
            started_at="2026-12-09T00:00:00Z",
            duration_ms=10.0,
            provider="test-provider",
            endpoint="https://api.example.com/v1?api_key=secret",
            model="reply-model",
            client_type="openai",
            operation="responses.create",
            wire_protocol="openai_responses",
        )

    def make_trace(response_id: str) -> GenerationTrace:
        return GenerationTrace(
            provider="test-provider",
            endpoint="https://api.example.com/v1?api_key=secret",
            model="reply-model",
            response_id=response_id,
            status="completed",
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            prompt_cache_hit_tokens=2,
            prompt_cache_miss_tokens=8,
            output_item_ids=(f"out-{response_id}",),
        )

    r1 = LLMResponseResult.from_portable_output(
        response="第一轮不当回复",
        model_name="reply-model",
        generation_trace=make_trace("resp-1"),
        generation_attempts=(make_attempt("att-1", 1),),
    )
    r2 = LLMResponseResult.from_portable_output(
        response="第二轮合规回复",
        model_name="reply-model",
        generation_trace=make_trace("resp-2"),
        generation_attempts=(make_attempt("att-2", 2),),
    )

    hook_calls = 0

    def hook_handler(name: str, kwargs: Dict[str, Any]) -> None:
        nonlocal hook_calls
        if name == "maisaka.replyer.after_response":
            hook_calls += 1
            if hook_calls == 1:
                kwargs.update(retry=True, retry_reason="换一种说法")

    generator = _make_generator_for_attempts(monkeypatch, responses=[r1, r2], hook_handler=hook_handler)
    success, result = await generator.generate_reply_with_context(
        reply_reason="测试重试",
        stream_id="test-session",
        chat_history=[],
    )

    assert success is True
    assert len(result.generation_attempts) == 2
    att1, att2 = result.generation_attempts
    assert att1["trace"]["response_id"] == "resp-1"
    assert att2["trace"]["response_id"] == "resp-2"
    assert att1["trace"]["endpoint"] == "https://api.example.com/v1?api_key=%5BREDACTED%5D"
    assert _extract_serialized_item_text(att1["output_items"][0]) == "第一轮不当回复"
    assert _extract_serialized_item_text(att2["output_items"][0]) == "第二轮合规回复"
    assert len(att2["request_items"]) >= len(att1["request_items"])
    att2_request_text = "\n".join(_extract_serialized_item_text(item) for item in att2["request_items"])
    att1_request_text = "\n".join(_extract_serialized_item_text(item) for item in att1["request_items"])
    assert "换一种说法" in att2_request_text
    assert "换一种说法" not in att1_request_text


@pytest.mark.asyncio
async def test_single_attempt_omits_duplicate_per_attempt_snapshots(monkeypatch):
    r1 = LLMResponseResult.from_portable_output(
        response="单轮回复",
        model_name="reply-model",
        generation_trace=GenerationTrace(
            provider="test-provider",
            endpoint="https://api.example.com/v1",
            model="reply-model",
            response_id="resp-single",
            status="completed",
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            prompt_cache_hit_tokens=0,
            prompt_cache_miss_tokens=10,
            output_item_ids=("out-single",),
        ),
        generation_attempts=(
            GenerationAttempt(
                attempt_id="att-single",
                workflow_purpose="replyer",
                workflow_attempt=1,
                provider_attempt=1,
                model_attempt=1,
                status="succeeded",
                started_at="2026-12-09T00:00:00Z",
                duration_ms=8.0,
                provider="test-provider",
                endpoint="https://api.example.com/v1",
                model="reply-model",
                client_type="openai",
                operation="responses.create",
                wire_protocol="openai_responses",
            ),
        ),
    )

    generator = _make_generator_for_attempts(monkeypatch, responses=[r1])
    success, result = await generator.generate_reply_with_context(
        reply_reason="单轮测试",
        stream_id="test-session",
        chat_history=[],
    )

    assert success is True
    assert len(result.generation_attempts) == 1
    assert "request_items" not in result.generation_attempts[0]
    assert "output_items" not in result.generation_attempts[0]
    assert "trace" not in result.generation_attempts[0]


@pytest.mark.asyncio
async def test_reasoning_continuation_captures_initial_and_continued_snapshots(monkeypatch):
    reasoning_only = LLMResponseResult(
        output_items=(
            ReasoningItem(
                meta=ContextItemMeta.create(item_id="rs-1"),
                text_parts=("先想一想",),
                representation=ReasoningRepresentation.RAW_TEXT,
            ),
        ),
        model_name="reply-model",
        generation_trace=GenerationTrace(
            provider="test-provider",
            endpoint="https://api.example.com/v1",
            model="reply-model",
            response_id="resp-reason-only",
            status="completed",
            prompt_tokens=10,
            completion_tokens=4,
            total_tokens=14,
            prompt_cache_hit_tokens=0,
            prompt_cache_miss_tokens=10,
            output_item_ids=("rs-1",),
        ),
        generation_attempts=(
            GenerationAttempt(
                attempt_id="att-reason-1",
                workflow_purpose="replyer",
                workflow_attempt=1,
                provider_attempt=1,
                model_attempt=1,
                status="succeeded",
                started_at="2026-12-09T00:00:00Z",
                duration_ms=12.0,
                provider="test-provider",
                endpoint="https://api.example.com/v1",
                model="reply-model",
                client_type="openai_responses",
                operation="responses.create",
                wire_protocol="openai_responses",
            ),
        ),
    )
    continued = LLMResponseResult.from_portable_output(
        response="续写后的最终回复",
        model_name="reply-model",
        generation_trace=GenerationTrace(
            provider="test-provider",
            endpoint="https://api.example.com/v1",
            model="reply-model",
            response_id="resp-continued",
            status="completed",
            prompt_tokens=14,
            completion_tokens=6,
            total_tokens=20,
            prompt_cache_hit_tokens=10,
            prompt_cache_miss_tokens=4,
            output_item_ids=("out-cont",),
        ),
        generation_attempts=(
            GenerationAttempt(
                attempt_id="att-cont-2",
                workflow_purpose="replyer",
                workflow_attempt=1,
                provider_attempt=1,
                model_attempt=1,
                status="succeeded",
                started_at="2026-12-09T00:00:01Z",
                duration_ms=9.0,
                provider="test-provider",
                endpoint="https://api.example.com/v1",
                model="reply-model",
                client_type="openai_responses",
                operation="responses.create",
                wire_protocol="openai_responses",
            ),
        ),
    )

    generator = _make_generator_for_attempts(
        monkeypatch,
        responses=[reasoning_only, continued],
        supports_continuation=True,
    )
    success, result = await generator.generate_reply_with_context(
        reply_reason="推理续写",
        stream_id="test-session",
        chat_history=[],
    )

    assert success is True
    assert len(result.generation_attempts) == 2
    initial_attempt, continuation_attempt = result.generation_attempts
    assert initial_attempt["workflow_purpose"] == "replyer.reasoning_initial"
    assert continuation_attempt["workflow_purpose"] == "replyer.reasoning_continuation"
    assert initial_attempt["trace"]["response_id"] == "resp-reason-only"
    assert continuation_attempt["trace"]["response_id"] == "resp-continued"
    assert initial_attempt["output_items"][0]["item_type"] == "ReasoningItem"
    assert _extract_serialized_item_text(continuation_attempt["output_items"][0]) == "续写后的最终回复"
    assert len(continuation_attempt["request_items"]) > len(initial_attempt["request_items"])

