"""Maisaka Planner 仅返回推理内容时的单次续写与重试恢复测试。"""

from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, Mock

import asyncio
import pytest

from src.common.data_models.llm_service_data_models import LLMResponseResult
from src.llm_models.model_client.base_client import GenerationAttempt, GenerationTrace
from src.llm_models.payload_content.context_item import (
    ContextItemBuilder,
    ContextItemMeta,
    ContextToolCall,
    FunctionCallItem,
    ModelOutputItem,
    ReasoningItem,
    ReasoningRepresentation,
    RoleType,
    UserMessageItem,
)
from src.llm_models.payload_content.tool_option import ToolOption
from src.maisaka import chat_loop_service as chat_loop_module
from src.maisaka.chat_loop_service import MaisakaChatLoopService
from src.plugin_runtime.host.hook_dispatcher import HookDispatchResult


def _make_reasoning_item(item_id: str = "reason-1", text: str = "先思考一下当前上下文") -> ReasoningItem:
    return ReasoningItem(
        meta=ContextItemMeta.create(item_id=item_id),
        text_parts=(text,),
        representation=ReasoningRepresentation.RAW_TEXT,
    )


def _make_tool_call_item(func_name: str = "wait", item_id: str = "call-1") -> FunctionCallItem:
    return FunctionCallItem(
        meta=ContextItemMeta.create(item_id=item_id, logical_turn_id="turn-1"),
        tool_call=ContextToolCall.create(call_id=item_id, func_name=func_name, args={}),
    )


def _make_trace(status: str = "completed") -> GenerationTrace:
    return GenerationTrace(
        provider="test-provider",
        endpoint="https://api.example.com/v1/responses",
        model="reasoning-model",
        response_id="resp-1",
        status=status,
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        prompt_cache_hit_tokens=2,
        prompt_cache_miss_tokens=8,
        output_item_ids=("reason-1",),
    )


def _make_attempt(attempt_id: str, purpose: str = "planner") -> GenerationAttempt:
    return GenerationAttempt(
        attempt_id=attempt_id,
        workflow_purpose=purpose,
        workflow_attempt=1,
        provider_attempt=1,
        model_attempt=1,
        status="succeeded",
        started_at="2026-12-10T00:00:00Z",
        duration_ms=12.0,
        provider="test-provider",
        endpoint="https://api.example.com/v1/responses",
        model="reasoning-model",
        client_type="openai_responses",
        operation="responses.create",
        wire_protocol="responses",
    )


def _make_result(
    output_items: tuple[ModelOutputItem, ...],
    *,
    model_name: str = "reasoning-model",
    prompt_tokens: int = 100,
    completion_tokens: int = 20,
    prompt_cache_hit_tokens: int = 10,
    prompt_cache_miss_tokens: int = 90,
    prompt_cache_reported: bool = False,
    trace_status: Optional[str] = "completed",
    attempt_id: str = "att-1",
) -> LLMResponseResult:
    return LLMResponseResult(
        output_items=output_items,
        generation_trace=_make_trace(trace_status) if trace_status is not None else None,
        generation_attempts=(_make_attempt(attempt_id),),
        model_name=model_name,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        prompt_cache_hit_tokens=prompt_cache_hit_tokens,
        prompt_cache_miss_tokens=prompt_cache_miss_tokens,
        prompt_cache_reported=prompt_cache_reported,
    )


def _prepare_service(
    monkeypatch: pytest.MonkeyPatch,
    *,
    supports_continuation: bool,
    responses: List[LLMResponseResult],
    interrupt_on_first_call: bool = False,
) -> tuple[MaisakaChatLoopService, List[Dict[str, Any]], List[str]]:
    monkeypatch.setattr(chat_loop_module.global_config.debug, "save_maisaka_reasoning", False)
    monkeypatch.setattr(chat_loop_module.global_config.agent, "planner_enabled", False)
    monkeypatch.setattr(chat_loop_module, "complete_missing_planner_action", AsyncMock(return_value=None))

    warnings: List[str] = []
    monkeypatch.setattr(chat_loop_module.logger, "warning", warnings.append)

    service = MaisakaChatLoopService(
        chat_system_prompt="你是测试助手",
        session_id="session-reasoning-test",
        is_group_chat=False,
    )
    service._interrupt_flag = asyncio.Event()
    monkeypatch.setattr(
        service,
        "_get_runtime_manager",
        lambda: SimpleNamespace(
            has_hook_handlers=lambda _name: False,
            invoke_hook=AsyncMock(side_effect=lambda name, **kwargs: HookDispatchResult(name, kwargs)),
        ),
    )

    recorded_calls: List[Dict[str, Any]] = []
    queue = list(responses)
    client_stub = SimpleNamespace(supports_reasoning_continuation=supports_continuation)

    async def generate_response_with_context(*, context_factory: Any, options: Any) -> LLMResponseResult:
        messages = context_factory(client_stub)
        recorded_calls.append({"messages": list(messages), "options": options})
        if interrupt_on_first_call and len(recorded_calls) == 1 and service._interrupt_flag is not None:
            service._interrupt_flag.set()
        return queue.pop(0)

    monkeypatch.setattr(
        service,
        "_get_llm_chat_client",
        lambda _request_kind: SimpleNamespace(generate_response_with_context=generate_response_with_context),
    )
    return service, recorded_calls, warnings


def _tools() -> List[ToolOption]:
    return [ToolOption(name="wait", description="wait tool", parameters_schema_override={"type": "object"})]


@pytest.mark.parametrize("trace_status", ["completed", None])
@pytest.mark.asyncio
async def test_planner_reasoning_only_continues_in_place_when_supported(
    monkeypatch: pytest.MonkeyPatch,
    trace_status: Optional[str],
) -> None:
    initial_reasoning = _make_reasoning_item(text="分析上下文后再调用工具")
    first = _make_result(
        (initial_reasoning,),
        model_name="pinned-reasoning-model",
        prompt_tokens=100,
        completion_tokens=20,
        prompt_cache_hit_tokens=30,
        prompt_cache_miss_tokens=70,
        prompt_cache_reported=False,
        trace_status=trace_status,
        attempt_id="att-1",
    )
    second = _make_result(
        (_make_tool_call_item("wait"),),
        model_name="pinned-reasoning-model",
        prompt_tokens=150,
        completion_tokens=15,
        prompt_cache_hit_tokens=50,
        prompt_cache_miss_tokens=100,
        prompt_cache_reported=True,
        trace_status="completed",
        attempt_id="att-2",
    )
    service, recorded_calls, warnings = _prepare_service(
        monkeypatch,
        supports_continuation=True,
        responses=[first, second],
    )

    response = await service.chat_loop_step(
        [],
        preselected_history=([], "test"),
        injected_user_messages=["你好"],
        tool_definitions=_tools(),
    )

    assert len(recorded_calls) == 2
    assert recorded_calls[1]["messages"][-1] == initial_reasoning
    assert recorded_calls[1]["options"].model_name == "pinned-reasoning-model"
    assert [call.func_name for call in response.tool_calls] == ["wait"]
    assert response.prompt_tokens == 250
    assert response.completion_tokens == 35
    assert response.total_tokens == 285
    assert response.prompt_cache_hit_tokens == 80
    assert response.prompt_cache_miss_tokens == 170
    assert [attempt.workflow_purpose for attempt in response.generation_attempts] == [
        "planner.reasoning_initial",
        "planner.reasoning_continuation",
    ]
    assert len(warnings) == 1


@pytest.mark.parametrize(
    ("supports_continuation", "trace_status"),
    [
        (False, "completed"),
        (True, "incomplete"),
    ],
)
@pytest.mark.asyncio
async def test_planner_reasoning_only_retries_with_user_prompt_when_in_place_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    supports_continuation: bool,
    trace_status: Optional[str],
) -> None:
    initial_reasoning = _make_reasoning_item(text="只思考了没有调用工具")
    first = _make_result(
        (initial_reasoning,),
        model_name="planner-model",
        prompt_tokens=80,
        completion_tokens=12,
        prompt_cache_hit_tokens=0,
        prompt_cache_miss_tokens=80,
        trace_status=trace_status,
        attempt_id="att-1",
    )
    second = _make_result(
        (_make_tool_call_item("wait"),),
        model_name="planner-model",
        prompt_tokens=110,
        completion_tokens=18,
        prompt_cache_hit_tokens=20,
        prompt_cache_miss_tokens=90,
        trace_status="completed",
        attempt_id="att-2",
    )
    service, recorded_calls, warnings = _prepare_service(
        monkeypatch,
        supports_continuation=supports_continuation,
        responses=[first, second],
    )

    response = await service.chat_loop_step(
        [],
        preselected_history=([], "test"),
        injected_user_messages=["你好"],
        tool_definitions=_tools(),
    )

    assert len(recorded_calls) == 2
    second_messages = recorded_calls[1]["messages"]
    assert not any(isinstance(item, ReasoningItem) for item in second_messages)
    assert isinstance(second_messages[-1], UserMessageItem)
    assert "内部推理" in str(second_messages[-1])
    assert [call.func_name for call in response.tool_calls] == ["wait"]
    assert response.prompt_tokens == 190
    assert response.completion_tokens == 30
    assert response.total_tokens == 220
    assert [attempt.workflow_purpose for attempt in response.generation_attempts] == [
        "planner.reasoning_initial",
        "planner.reasoning_retry",
    ]
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_planner_reasoning_only_stops_after_single_followup_and_logs_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _make_result((_make_reasoning_item("r1", "第一次思考"),), attempt_id="att-1")
    second = _make_result((_make_reasoning_item("r2", "第二次思考"),), attempt_id="att-2")
    service, recorded_calls, warnings = _prepare_service(
        monkeypatch,
        supports_continuation=True,
        responses=[first, second],
    )

    response = await service.chat_loop_step(
        [],
        preselected_history=([], "test"),
        injected_user_messages=["你好"],
        tool_definitions=_tools(),
    )

    assert len(recorded_calls) == 2
    assert response.tool_calls == []
    assert response.content is None
    assert response.prompt_tokens == 200
    assert response.completion_tokens == 40
    assert response.total_tokens == 240
    assert len(warnings) == 2
    assert "仍无有效行动" in warnings[1]


@pytest.mark.asyncio
async def test_planner_reasoning_only_skips_recovery_when_interrupted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _make_result((_make_reasoning_item(),), attempt_id="att-1")
    service, recorded_calls, warnings = _prepare_service(
        monkeypatch,
        supports_continuation=True,
        responses=[first],
        interrupt_on_first_call=True,
    )

    response = await service.chat_loop_step(
        [],
        preselected_history=([], "test"),
        injected_user_messages=["你好"],
        tool_definitions=_tools(),
    )

    assert len(recorded_calls) == 1
    assert response.tool_calls == []
    assert warnings == []


@pytest.mark.parametrize(
    ("request_kind", "output_builder"),
    [
        ("planner", lambda: (_make_tool_call_item("wait"),)),
        (
            "planner",
            lambda: (
                _make_reasoning_item(),
                ContextItemBuilder().set_role(RoleType.Assistant).add_text_content("直接回复内容").build(),
            ),
        ),
        ("sub_agent", lambda: (_make_reasoning_item(),)),
    ],
)
@pytest.mark.asyncio
async def test_planner_reasoning_only_skips_normal_or_non_planner_responses(
    monkeypatch: pytest.MonkeyPatch,
    request_kind: str,
    output_builder: Any,
) -> None:
    first = _make_result(output_builder(), attempt_id="att-1")
    service, recorded_calls, warnings = _prepare_service(
        monkeypatch,
        supports_continuation=True,
        responses=[first],
    )
    monkeypatch.setattr(service, "_resolve_enable_visual_message", Mock(return_value=False))

    await service.chat_loop_step(
        [],
        preselected_history=([], "test"),
        request_kind=request_kind,
        injected_user_messages=["你好"],
        tool_definitions=_tools(),
    )

    assert len(recorded_calls) == 1
    assert warnings == []
