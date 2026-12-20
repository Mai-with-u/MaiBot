from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from src.chat.debounce import MessageDebouncer
from src.chat.heart_flow.heartFC_utils import CycleDetail
from src.core.tooling import ToolAvailabilityContext, ToolExecutionResult, ToolInvocation
from src.llm_models.payload_content.context_item import (
    ContextItemMeta,
    ContextToolCall,
    FunctionCallItem,
    UserMessageItem,
)
from src.llm_models.payload_content.tool_option import ToolCall, ToolOption
from src.maisaka.builtin_tool import get_builtin_tools
from src.maisaka.builtin_tool.context import BuiltinToolRuntimeContext
from src.maisaka.builtin_tool.wait import handle_tool
from src.maisaka.chat_loop_service import ChatResponse
from src.maisaka.context.history import normalize_tool_call_result_pairs
from src.maisaka.context.messages import (
    InternalContextMessage,
    LLMContextMessage,
    ModelOutputContextMessage,
    ToolResultMessage,
)
from src.maisaka.reasoning_engine import CycleRuntimeState, MaisakaReasoningEngine
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.maisaka.scenes.group_scheduling import GroupTurnScheduler


@pytest.mark.parametrize("draw,accepted", [(0.1, True), (0.9, False)])
def test_group_wait_uses_view_frequency(monkeypatch, draw, accepted):
    messages = [SimpleNamespace(message_id="one", platform="qq", received_at=None)]
    runtime = SimpleNamespace(
        _STATE_WAIT="wait",
        _agent_state="wait",
        _pending_wait_started_at=None,
        _get_message_quiet_period_remaining_seconds=lambda: 0.0,
        _is_reply_frequency_silent=lambda: False,
        _get_pending_message_count=lambda: len(messages),
        _get_effective_reply_frequency=lambda: 0.5,
        _has_forced_turn_trigger=lambda: False,
        _max_context_size=50,
        message_cache=messages,
        _last_processed_index=0,
        log_prefix="test",
        _fixed_message_debouncer=MessageDebouncer(),
    )
    scheduler = GroupTurnScheduler(cast(MaisakaHeartFlowChatting, runtime))
    monkeypatch.setattr(scheduler, "_arm_silence_check", Mock())
    monkeypatch.setattr("src.maisaka.scenes.group_scheduling.filter_external_messages", lambda messages, **kw: messages)
    monkeypatch.setattr("src.maisaka.scenes.group_scheduling.random.random", lambda: draw)
    assert scheduler._evaluate(len(messages)).should_trigger is accepted
    assert not scheduler._evaluate(len(messages)).should_trigger


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [None, "wait"])
async def test_stale_wait_decision_is_not_executed(tool):
    engine = object.__new__(MaisakaReasoningEngine)
    engine._turn_passive_replyer = False
    engine._active_logical_turn_id = "turn"
    engine._build_tool_availability_context = Mock(return_value=ToolAvailabilityContext())
    runtime = SimpleNamespace(
        _has_pending_messages=lambda: True, _wait_for_message_quiet_period=AsyncMock(), _chat_history=[]
    )
    engine._runtime = cast(MaisakaHeartFlowChatting, runtime)
    response = SimpleNamespace(tool_calls=[] if tool is None else [SimpleNamespace(func_name=tool)])
    state = SimpleNamespace()
    assert not await engine._handle_planner_response_actions(
        response=cast(ChatResponse, response),
        cycle_detail=cast(CycleDetail, None),
        state=cast(CycleRuntimeState, state),
        planner_extra_lines=[],
    )
    runtime._wait_for_message_quiet_period.assert_awaited_once()
    assert state.cycle_end.reason == "tool_continue"
    assert runtime._chat_history


@pytest.mark.parametrize("is_group_chat", [False, True])
def test_wait_replaces_stop_in_ordinary_chat(is_group_chat: bool) -> None:
    context = ToolAvailabilityContext(is_group_chat=is_group_chat)
    names = set()
    for tool in get_builtin_tools(context):
        if isinstance(tool, ToolOption):
            names.add(tool.name)
            continue
        names.add(tool["name"])
    assert {"reply", "wait"} <= names
    assert "stop" not in names


@pytest.mark.asyncio
@pytest.mark.parametrize("private_screen", [False, True])
async def test_untimed_wait_ends_ordinary_planner_turn(private_screen: bool) -> None:
    engine = object.__new__(MaisakaReasoningEngine)
    engine._turn_passive_replyer = False
    engine._build_tool_availability_context = Mock(return_value=ToolAvailabilityContext())
    runtime = SimpleNamespace(
        _has_pending_messages=lambda: False,
        _end_planner_continuation=Mock(),
        _reset_consecutive_wait_count=Mock(),
        _enter_stop_state=Mock(),
        _chat_history=[],
    )
    engine._runtime = cast(MaisakaHeartFlowChatting, runtime)
    engine._emit_planner_progress = AsyncMock()
    response = SimpleNamespace(tool_calls=[SimpleNamespace(func_name="wait", args={})], private_screen=private_screen)
    state = CycleRuntimeState()

    assert await engine._handle_planner_response_actions(
        response=cast(ChatResponse, response),
        cycle_detail=cast(CycleDetail, None),
        state=state,
        planner_extra_lines=[],
    )
    runtime._enter_stop_state.assert_called_once_with()
    assert state.cycle_end == engine._cycle_end_for_pause_tool("wait:end")
    assert runtime._chat_history == []
    assert state.private_screen_tool_names == (["wait"] if private_screen else [])


@pytest.mark.asyncio
async def test_blocked_wait_does_not_take_the_shortcut(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = object.__new__(MaisakaReasoningEngine)
    engine._turn_passive_replyer = False
    scope = ToolAvailabilityContext(session_id="session")
    engine._build_tool_availability_context = Mock(return_value=scope)
    blocked_tools = Mock(return_value={"wait"})
    monkeypatch.setattr("src.maisaka.reasoning_engine.get_blocked_builtin_tools", blocked_tools)
    runtime = SimpleNamespace(
        _has_pending_messages=Mock(return_value=True),
        _wait_for_message_quiet_period=AsyncMock(),
        _enter_stop_state=Mock(),
        _chat_history=[],
    )
    engine._runtime = cast(MaisakaHeartFlowChatting, runtime)
    engine._get_planner_content = Mock(return_value="")
    engine._should_replace_reasoning = Mock(return_value=False)
    engine._emit_planner_progress = AsyncMock()
    engine._handle_tool_calls = AsyncMock(return_value=(False, "", [], []))
    call = SimpleNamespace(func_name="wait", args={}, call_id="wait-call")
    response = cast(ChatResponse, SimpleNamespace(tool_calls=[call], raw_messages=[]))
    cycle_detail = cast(CycleDetail, SimpleNamespace(time_records={}))
    state = CycleRuntimeState()

    assert not await engine._handle_planner_response_actions(
        response=response, cycle_detail=cycle_detail, state=state, planner_extra_lines=[]
    )
    blocked_tools.assert_called_once_with(scope)
    engine._handle_tool_calls.assert_awaited_once_with([call], "", cycle_detail, state)
    runtime._wait_for_message_quiet_period.assert_not_awaited()
    runtime._enter_stop_state.assert_not_called()


@pytest.mark.asyncio
async def test_wait_seconds_and_validation():
    runtime = SimpleNamespace(_enter_counted_wait_state=Mock(return_value=1))
    ctx = SimpleNamespace(
        runtime=runtime, engine=SimpleNamespace(active_logical_turn_id="turn"), build_success_result=Mock()
    )
    invocation = SimpleNamespace(arguments={"seconds": 60}, call_id="call", tool_name="wait")
    await handle_tool(cast(BuiltinToolRuntimeContext, ctx), cast(ToolInvocation, invocation))
    assert runtime._enter_counted_wait_state.call_args.kwargs["seconds"] == 60
    invocation.arguments = {"seconds": -1}
    with pytest.raises(ValueError):
        await handle_tool(cast(BuiltinToolRuntimeContext, ctx), cast(ToolInvocation, invocation))


@pytest.mark.asyncio
async def test_private_resume_wait_filters_self_messages_and_defers_running_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typing import Any

    from src.maisaka.scenes.private_scene import PrivateTurnScheduler

    monkeypatch.setattr(
        "src.maisaka.turn_trigger.messages.get_online_bot_accounts",
        lambda _platform: {"bot-1"},
    )

    def _make_message(user_id: str) -> Any:
        return SimpleNamespace(
            platform="qq",
            message_info=SimpleNamespace(user_info=SimpleNamespace(user_id=user_id)),
        )

    runtime = SimpleNamespace(
        _STATE_STOP="stop",
        _STATE_WAIT="wait",
        _agent_state="wait",
        _pending_wait_started_at=None,
        _message_turn_scheduled=False,
        log_prefix="[private]",
        message_cache=[_make_message("bot-1")],
        _last_processed_index=0,
        _has_forced_turn_trigger=Mock(return_value=False),
        _get_pending_message_count=Mock(return_value=1),
        _get_effective_reply_frequency=Mock(return_value=1.0),
        _is_reply_frequency_silent=Mock(return_value=False),
        _get_debounce_remaining_seconds=Mock(return_value=0.0),
        _get_message_quiet_period_remaining_seconds=Mock(return_value=0.0),
        _enter_running_state=Mock(),
        _enter_stop_state=Mock(),
        _fixed_message_debouncer=SimpleNamespace(consume=Mock()),
        _cancel_wait_timeout_task=Mock(),
        _update_stage_status=Mock(),
        _enqueue_message_turn=Mock(),
    )
    scheduler = PrivateTurnScheduler(cast(Any, runtime))

    scheduler.schedule_message_turn()
    runtime._enter_running_state.assert_not_called()
    runtime._cancel_wait_timeout_task.assert_not_called()
    runtime._enqueue_message_turn.assert_not_called()

    runtime.message_cache.append(_make_message("user-1"))
    runtime._get_pending_message_count.return_value = 2
    scheduler.schedule_message_turn()

    assert runtime._agent_state == "wait"
    runtime._enter_running_state.assert_not_called()
    runtime._cancel_wait_timeout_task.assert_called_once_with()
    runtime._enqueue_message_turn.assert_called_once_with()


@pytest.mark.asyncio
async def test_pause_execution_completes_remaining_batch_receipts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.maisaka.reasoning_engine.global_config.capabilities.tool_result_condense", False)
    history: list[LLMContextMessage] = [
        ModelOutputContextMessage(
            output_item=FunctionCallItem(
                meta=ContextItemMeta.create(logical_turn_id="turn-1", timestamp=datetime.now()),
                tool_call=ContextToolCall(call_id="call-wait", func_name="wait", args_json=b"{}"),
            )
        ),
        ModelOutputContextMessage(
            output_item=FunctionCallItem(
                meta=ContextItemMeta.create(logical_turn_id="turn-1", timestamp=datetime.now()),
                tool_call=ContextToolCall(call_id="call-after", func_name="remember_fact", args_json=b"{}"),
            )
        ),
    ]
    invoke = AsyncMock(
        return_value=ToolExecutionResult(
            tool_name="wait",
            success=True,
            content="waiting",
            metadata={"pause_execution": True},
        )
    )
    runtime = SimpleNamespace(
        _tool_registry=SimpleNamespace(invoke=invoke),
        _update_stage_status=Mock(),
        _reset_consecutive_wait_count=Mock(),
        is_action_tool_currently_available=lambda _: True,
        log_prefix="test",
    )
    engine = MaisakaReasoningEngine(cast(MaisakaHeartFlowChatting, runtime))
    engine._turn_passive_replyer = False
    engine._active_logical_turn_id = "turn-1"
    engine._build_tool_execution_context = Mock()
    engine._build_tool_availability_context = Mock()
    engine._log_tool_call_source = Mock()
    engine._build_tool_invocation = lambda tool_call, latest_thought: ToolInvocation(
        tool_name=tool_call.func_name, arguments={}
    )
    engine._record_tool_execution_effects = AsyncMock()
    engine._append_tool_post_history_messages = Mock()
    engine._emit_planner_progress = AsyncMock()

    async def display(**kwargs: Any) -> None:
        kwargs["tool_monitor_results"].append({})

    engine._append_tool_display_results = display

    def append_result(tool_call: ToolCall, result: ToolExecutionResult, **_kwargs: Any) -> None:
        history.append(
            ToolResultMessage(
                content=result.get_history_content(),
                timestamp=datetime.now(),
                tool_call_id=tool_call.call_id,
                logical_turn_id="turn-1",
                tool_name=tool_call.func_name,
                success=result.success,
            )
        )

    engine._append_tool_execution_result = append_result  # type: ignore[method-assign]
    calls = [
        ToolCall(call_id="call-wait", func_name="wait", args={}),
        ToolCall(call_id="call-after", func_name="remember_fact", args={}),
    ]
    paused, reason, _, _ = await engine._handle_tool_calls(
        calls,
        "thought",
        cast(CycleDetail, SimpleNamespace()),
        CycleRuntimeState(),
    )
    assert paused is True
    assert reason == "wait"
    assert invoke.await_count == 1
    result_ids = [msg.tool_call_id for msg in history if isinstance(msg, ToolResultMessage)]
    assert result_ids == ["call-wait", "call-after"]

    normalized, stats = normalize_tool_call_result_pairs(history, pending_call_ids=set())
    assert stats["removed_messages"] == 0
    assert len(normalized) == 4


@pytest.mark.asyncio
async def test_planner_replan_appends_user_role_internal_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.maisaka.reasoning_engine.load_prompt", lambda _name: "新消息已到达，重新规划")
    runtime = SimpleNamespace(
        _has_pending_messages=Mock(return_value=True),
        _wait_for_message_quiet_period=AsyncMock(),
        _chat_history=[],
        _enter_stop_state=Mock(),
        _end_planner_continuation=Mock(),
        _update_stage_status=Mock(),
    )
    engine = MaisakaReasoningEngine(cast(MaisakaHeartFlowChatting, runtime))
    engine._turn_passive_replyer = False
    engine._active_logical_turn_id = "turn-replan"
    engine._should_replace_reasoning = lambda current_content: False
    state = CycleRuntimeState(
        response=ChatResponse(
            output_items=(),
            request_messages=[],
            selected_history_count=0,
            tool_count=0,
            prompt_tokens=1,
            built_message_count=1,
            completion_tokens=1,
            total_tokens=2,
        )
    )

    assert state.response is not None
    should_continue = await engine._handle_planner_response_actions(
        response=state.response,
        cycle_detail=cast(CycleDetail, SimpleNamespace(time_records={})),
        state=state,
        planner_extra_lines=[],
    )
    assert should_continue is False
    assert state.cycle_end.reason == "tool_continue"
    replan_msg = runtime._chat_history[0]
    assert isinstance(replan_msg, InternalContextMessage)
    assert replan_msg.role == "user"
    assert replan_msg.source == "planner_replan"
    assert isinstance(replan_msg.to_context_item(), UserMessageItem)
