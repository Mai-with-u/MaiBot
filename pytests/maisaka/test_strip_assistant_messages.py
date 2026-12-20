"""验证 strip_assistant_messages 开关及非被动 Planner 零工具调用告警。"""

from datetime import datetime
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock, Mock

import pytest

from src.chat.heart_flow.heartFC_utils import CycleDetail
from src.common.data_models.message_component_data_model import MessageSequence, TextComponent
from src.llm_models.payload_content.context_item import (
    AssistantMessageItem,
    ContextImagePart,
    ContextItem,
    ContextItemBuilder,
    ContextItemMeta,
    ContextToolCall,
    FunctionCallItem,
    FunctionCallOutputItem,
    ReasoningItem,
    ReasoningRepresentation,
    RoleType,
    UserMessageItem,
)
from src.llm_models.payload_content.tool_option import ToolOption
from src.maisaka import chat_loop_service as chat_loop_module
from src.maisaka import reasoning_engine as engine_module
from src.maisaka.chat_loop_service import ChatResponse, MaisakaChatLoopService
from src.maisaka.context.messages import (
    LLMContextMessage,
    ModelOutputContextMessage,
    SessionBackedMessage,
    ToolResultMessage,
)
from src.maisaka.focus.group_runtime import FocusChatLoopService
from src.maisaka.reasoning_engine import CycleRuntimeState, MaisakaReasoningEngine
from src.plugin_runtime.host.hook_dispatcher import HookDispatchResult


def _make_user_history_message(text: str = "今天天气真好") -> SessionBackedMessage:
    session_message = SimpleNamespace(
        message_id="msg-1",
        session_id="session-strip",
        timestamp=datetime(2026, 12, 10, 12, 0, 0),
        processed_plain_text=text,
        raw_message=MessageSequence(components=[TextComponent(text)]),
        is_notify=False,
        is_public_notice=False,
        platform="qq",
        source="qq:group",
    )
    session_message.message_info = SimpleNamespace(
        user_info=SimpleNamespace(user_id="user-1", user_nickname="测试用户", user_cardname=""),
        group_info=SimpleNamespace(group_id="group-1", group_name="测试群"),
    )
    return SessionBackedMessage.from_session_message(
        session_message,  # type: ignore[arg-type]
        raw_message=session_message.raw_message,
        visible_text=text,
    )


def _make_history() -> List[LLMContextMessage]:
    user_msg = _make_user_history_message("有人在吗")
    plain_turn = "turn-plain"
    tool_turn = "turn-tool"
    plain_reasoning = ReasoningItem(
        meta=ContextItemMeta.create(item_id="r-plain", logical_turn_id=plain_turn),
        text_parts=("这轮不该说话",),
        representation=ReasoningRepresentation.RAW_TEXT,
    )
    plain_assistant = ContextItemBuilder().set_role(RoleType.Assistant).set_meta(
        ContextItemMeta.create(item_id="a-plain", logical_turn_id=plain_turn)
    ).add_text_content("决策：保持安静，不调用工具").build()
    assert isinstance(plain_assistant, AssistantMessageItem)

    tool_reasoning = ReasoningItem(
        meta=ContextItemMeta.create(item_id="r-tool", logical_turn_id=tool_turn),
        text_parts=("查询后决定等待",),
        representation=ReasoningRepresentation.RAW_TEXT,
    )
    tool_call = FunctionCallItem(
        meta=ContextItemMeta.create(item_id="fc-tool", logical_turn_id=tool_turn),
        tool_call=ContextToolCall.create(call_id="call-1", func_name="wait", args={"seconds": 30}),
    )
    tool_result = ToolResultMessage(
        content="ok",
        timestamp=datetime(2026, 12, 10, 12, 1, 0),
        tool_call_id="call-1",
        logical_turn_id=tool_turn,
        tool_name="wait",
        success=True,
    )
    return [
        user_msg,
        ModelOutputContextMessage(plain_reasoning),
        ModelOutputContextMessage(plain_assistant),
        ModelOutputContextMessage(tool_reasoning),
        ModelOutputContextMessage(tool_call),
        tool_result,
    ]


def _setup_loop_service(
    monkeypatch: pytest.MonkeyPatch,
    *,
    service: MaisakaChatLoopService,
    strip_enabled: bool,
    passive_replyer: bool = False,
) -> List[List[ContextItem]]:
    monkeypatch.setattr(chat_loop_module.global_config.capabilities, "strip_assistant_messages", strip_enabled)
    monkeypatch.setattr(chat_loop_module.global_config.experimental, "passive_replyer", passive_replyer)
    monkeypatch.setattr(chat_loop_module.global_config.debug, "save_maisaka_reasoning", False)
    monkeypatch.setattr(chat_loop_module.global_config.agent, "planner_enabled", False)
    monkeypatch.setattr(chat_loop_module, "complete_missing_planner_action", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "_resolve_enable_visual_message", lambda _kind: False)
    monkeypatch.setattr(
        service,
        "_get_runtime_manager",
        lambda: SimpleNamespace(
            has_hook_handlers=lambda _name: False,
            invoke_hook=AsyncMock(side_effect=lambda name, **kwargs: HookDispatchResult(name, kwargs)),
        ),
    )

    seen_requests: List[List[ContextItem]] = []
    client_stub = SimpleNamespace(supports_reasoning_continuation=False)

    async def generate_response_with_context(*, context_factory: Any, options: Any) -> Any:
        del options
        items = context_factory(client_stub)
        seen_requests.append(list(items))
        return SimpleNamespace(
            output_items=(
                FunctionCallItem(
                    meta=ContextItemMeta.create(item_id="out-call", logical_turn_id="turn-next"),
                    tool_call=ContextToolCall.create(call_id="next-call", func_name="wait", args={}),
                ),
            ),
            generation_trace=None,
            generation_attempts=(),
            model_name="deepseek-v4-flash",
            prompt_tokens=50,
            completion_tokens=10,
            total_tokens=60,
            prompt_cache_hit_tokens=0,
            prompt_cache_miss_tokens=50,
            prompt_cache_reported=False,
            request_snapshot=None,
        )

    monkeypatch.setattr(
        service,
        "_get_llm_chat_client",
        lambda _kind: SimpleNamespace(generate_response_with_context=generate_response_with_context),
    )
    return seen_requests


def _tools() -> List[ToolOption]:
    return [ToolOption(name="wait", description="wait", parameters_schema_override={"type": "object"})]


@pytest.mark.parametrize("rewrite", [False, True])
@pytest.mark.asyncio
async def test_planner_only_reapplies_image_limit_to_changed_items(
    monkeypatch: pytest.MonkeyPatch, rewrite: bool
) -> None:
    service = MaisakaChatLoopService(session_id="session-visual", is_group_chat=False)
    seen = _setup_loop_service(monkeypatch, service=service, strip_enabled=False)
    monkeypatch.setattr(service, "_resolve_enable_visual_message", lambda _: True)
    monkeypatch.setattr(chat_loop_module.global_config.visual, "max_image_num", 1)
    limit = Mock(wraps=chat_loop_module.limit_latest_images_in_messages)
    monkeypatch.setattr(chat_loop_module, "limit_latest_images_in_messages", limit)

    async def hook(name: str, **kwargs: Any) -> HookDispatchResult:
        if name == "maisaka.planner.before_request" and rewrite:
            user = ContextItemBuilder().set_role(RoleType.User)
            user.add_image_content("png", "YQ==").add_image_content("png", "Yg==")
            kwargs["items"] = chat_loop_module.serialize_prompt_items([user.build()])
            return HookDispatchResult(name, kwargs, modified=True)
        return HookDispatchResult(name, kwargs)

    runtime = SimpleNamespace(has_hook_handlers=lambda _: True, invoke_hook=hook)
    monkeypatch.setattr(service, "_get_runtime_manager", lambda: runtime)
    await service.chat_loop_step([], preselected_history=([], "test"), system_prompt="测试", tool_definitions=_tools())
    assert limit.call_count == (2 if rewrite else 1)
    if rewrite:
        assert [
            part.image_base64
            for item in seen[0]
            if isinstance(item, UserMessageItem)
            for part in item.parts
            if isinstance(part, ContextImagePart)
        ] == ["Yg=="]


@pytest.mark.parametrize("service_cls", [MaisakaChatLoopService, FocusChatLoopService])
@pytest.mark.asyncio
async def test_strip_assistant_messages_enabled_removes_plain_text_but_preserves_tool_turns(
    monkeypatch: pytest.MonkeyPatch,
    service_cls: type[MaisakaChatLoopService],
) -> None:
    service = service_cls(chat_system_prompt="系统提示", session_id="session-strip", is_group_chat=False)
    seen = _setup_loop_service(monkeypatch, service=service, strip_enabled=True)
    history = _make_history()

    response = await service.chat_loop_step(
        history,
        preselected_history=(history, "test"),
        tool_definitions=_tools(),
    )

    sent_items = seen[0]
    assert not any(isinstance(item, AssistantMessageItem) for item in sent_items)
    assert any(isinstance(item, FunctionCallItem) for item in sent_items)
    assert any(isinstance(item, FunctionCallOutputItem) for item in sent_items)
    assert any(isinstance(item, UserMessageItem) for item in sent_items)
    reasoning_ids = [item.meta.logical_turn_id for item in sent_items if isinstance(item, ReasoningItem)]
    assert reasoning_ids == ["turn-tool"]
    assert response.built_message_count == len(sent_items)


@pytest.mark.asyncio
async def test_strip_assistant_messages_respects_default_passive_and_non_planner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history = _make_history()

    # 1) 默认关闭：保留 AssistantMessageItem
    default_service = MaisakaChatLoopService(chat_system_prompt="系统提示", session_id="s1", is_group_chat=False)
    default_seen = _setup_loop_service(monkeypatch, service=default_service, strip_enabled=False)
    await default_service.chat_loop_step(history, preselected_history=(history, "test"), tool_definitions=_tools())
    assert any(isinstance(item, AssistantMessageItem) for item in default_seen[0])

    # 2) 被动回复模式：即使开启也保留 AssistantMessageItem
    passive_service = MaisakaChatLoopService(chat_system_prompt="系统提示", session_id="s2", is_group_chat=True)
    passive_seen = _setup_loop_service(
        monkeypatch, service=passive_service, strip_enabled=True, passive_replyer=True
    )
    await passive_service.chat_loop_step(history, preselected_history=(history, "test"), tool_definitions=_tools())
    assert any(isinstance(item, AssistantMessageItem) for item in passive_seen[0])

    # 3) 非 planner 请求：不剥离 AssistantMessageItem
    sub_service = MaisakaChatLoopService(chat_system_prompt="系统提示", session_id="s3", is_group_chat=False)
    sub_seen = _setup_loop_service(monkeypatch, service=sub_service, strip_enabled=True)
    await sub_service.chat_loop_step(
        history,
        preselected_history=(history, "test"),
        request_kind="sub_agent",
        tool_definitions=_tools(),
    )
    assert any(isinstance(item, AssistantMessageItem) for item in sub_seen[0])


@pytest.mark.asyncio
async def test_non_passive_planner_toolless_turn_logs_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    warnings: List[str] = []
    monkeypatch.setattr(engine_module.logger, "warning", warnings.append)

    runtime = SimpleNamespace(
        log_prefix="[test]",
        _chat_history=[],
        _has_pending_messages=Mock(return_value=False),
        _end_planner_continuation=Mock(),
        _reset_consecutive_wait_count=Mock(),
        _enter_stop_state=Mock(),
        _update_stage_status=Mock(),
    )
    engine = MaisakaReasoningEngine(runtime)  # type: ignore[arg-type]
    engine._turn_passive_replyer = False
    engine._should_replace_reasoning = Mock(return_value=False)
    engine._emit_planner_progress = AsyncMock()

    assistant_only = ContextItemBuilder().set_role(RoleType.Assistant).add_text_content("决策：保持安静").build()
    response = ChatResponse(
        output_items=(assistant_only,),  # type: ignore[arg-type]
        request_messages=[],
        selected_history_count=0,
        tool_count=1,
        prompt_tokens=10,
        built_message_count=1,
        completion_tokens=5,
        total_tokens=15,
    )
    cycle_detail = CycleDetail(cycle_id=1)  # type: ignore[call-arg]
    state = CycleRuntimeState()

    paused = await engine._handle_planner_response_actions(
        response=response,
        cycle_detail=cycle_detail,
        state=state,
        planner_extra_lines=[],
    )

    assert paused is True
    assert state.cycle_end.reason == "planner_no_tool_end"
    assert len(warnings) == 1
    assert "未返回工具调用" in warnings[0]
    assert "保持安静" in warnings[0]
