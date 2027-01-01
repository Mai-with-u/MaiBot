"""相同参数重复调用工具时熔断，并在耗尽内部轮次前收束。"""

from types import SimpleNamespace
from typing import Any, Dict, List, cast
from unittest.mock import AsyncMock

import asyncio

import pytest

from src.chat.heart_flow.heartFC_utils import CycleDetail
from src.chat.message_receive.chat_manager import BotChatSession
from src.chat.message_receive.message import SessionMessage
from src.config.config import global_config
from src.core.tooling import ToolExecutionResult, ToolRegistry, ToolSpec
from src.llm_models.payload_content.context_item import ContextToolCall, build_portable_output_items
from src.maisaka.chat_loop_service import ChatResponse, MaisakaChatLoopService
from src.maisaka.context.messages import ToolResultMessage
from src.maisaka.reasoning_engine import MaisakaReasoningEngine, TurnStartContext
from src.maisaka.runtime import MaisakaHeartFlowChatting, PlannerInterruptController
from src.maisaka.turn_trigger.scheduler import MessageTurnScheduler

REPEAT_GUARD_TEXT = "本轮已连续使用相同参数调用 query_memory 超过上限，请勿重复查询；请立即根据现有信息回复用户，或调用 wait 结束本轮。"
MEMORY_ARGS = {
    "mode": "time",
    "time_start": "2026-12-01T00:00:00",
    "time_end": "2026-12-06T00:00:00",
}


def _action_spec(name: str, description: str) -> ToolSpec:
    spec = ToolSpec(
        name=name,
        description=description,
        provider_name="maisaka_builtin",
        provider_type="builtin",
        parameters_schema={"type": "object", "properties": {}},
    )
    spec.metadata.update(builtin_stage="action", visibility="visible")
    return spec


def _chat_response(*, content: str = "", tool_name: str = "", arguments: Dict[str, Any] | None = None, call_id: str = "") -> ChatResponse:
    tool_calls = ()
    if tool_name:
        tool_calls = (ContextToolCall.create(call_id=call_id, func_name=tool_name, args=arguments or {}),)
    return ChatResponse(
        output_items=build_portable_output_items(
            content=content or None,
            tool_calls=tool_calls,
            logical_turn_id="turn-1",
        ),
        request_messages=[],
        selected_history_count=0,
        tool_count=len(tool_calls),
        prompt_tokens=0,
        built_message_count=0,
        completion_tokens=0,
        total_tokens=0,
    )


async def _run_turn(monkeypatch: pytest.MonkeyPatch, planner) -> tuple[MaisakaHeartFlowChatting, MaisakaReasoningEngine, List[Dict[str, Any]], List[List[str]]]:
    monkeypatch.setattr(global_config.capabilities, "load_all_tools", False)
    monkeypatch.setattr(global_config.capabilities, "tool_result_condense", False)
    monkeypatch.setattr(global_config.experimental, "passive_replyer", False)
    chat = object.__new__(MaisakaHeartFlowChatting)
    chat.session_id = "real-session"
    chat.session_name = "测试"
    chat.log_prefix = "[测试]"
    chat.chat_stream = cast(
        BotChatSession, SimpleNamespace(is_group_session=False, group_id="", user_id="owner", platform="internal"),
    )
    chat._chat_history = []
    chat.message_cache = []
    chat._last_processed_index = 0
    chat._running = True
    chat._agent_state = chat._STATE_RUNNING
    chat._max_internal_rounds = 16
    chat._cycle_counter = 0
    chat._consecutive_wait_count = 0
    chat._planner_continuation_active = False
    chat._forced_turn_enabled = False
    chat.deferred_tool_specs_by_name = {}
    chat.discovered_tool_names = set()
    chat._current_action_tool_names = set()
    chat._internal_turn_queue = asyncio.Queue()
    chat._planner_interrupt = PlannerInterruptController()
    executed: List[Dict[str, Any]] = []
    seen_tools: List[List[str]] = []

    async def invoke(invocation, context):
        del context
        executed.append({"name": invocation.tool_name, "arguments": dict(invocation.arguments)})
        return ToolExecutionResult(tool_name=invocation.tool_name, success=True, content="记忆片段")

    specs = [
        _action_spec("tool_search", "搜索工具"),
        _action_spec("reply", "回复"),
        _action_spec("wait", "等待"),
        _action_spec("query_memory", "按时间查询记忆"),
    ]
    chat._tool_registry = cast(
        ToolRegistry, SimpleNamespace(list_tools=AsyncMock(return_value=specs), invoke=AsyncMock(side_effect=invoke)),
    )
    chat._chat_loop_service = cast(
        MaisakaChatLoopService, SimpleNamespace(select_llm_context_messages=lambda history, **kwargs: (history, "test")),
    )

    def finish_planner_turn() -> None:
        chat._running = False

    chat._message_turn_scheduler = cast(MessageTurnScheduler, SimpleNamespace(
        start_planner_turn=lambda logical_turn_id: 0,
        finish_planner_turn=finish_planner_turn,
        end_logical_turn=lambda: None,
        record_cycle_result=lambda reason: None,
    ))
    def enter_stop_state(*, reset_wait_count: bool = True) -> None:
        del reset_wait_count
        chat._agent_state = chat._STATE_STOP

    chat._enter_stop_state = enter_stop_state

    engine = MaisakaReasoningEngine(chat)
    trigger_message = cast(SessionMessage, SimpleNamespace(message_id="m1"))
    engine._prepare_turn_start_context = AsyncMock(return_value=TurnStartContext(
        cached_messages=[trigger_message],
        trigger_message=trigger_message,
        timeout_triggered=False,
        proactive_triggered=False,
        silent_reply_frequency=False,
        logical_turn_id="turn-1",
    ))
    engine._start_cycle_round = AsyncMock(side_effect=lambda round_index: (CycleDetail(cycle_id=round_index + 1), f"第 {round_index + 1}/16 轮"))
    engine._refresh_visual_placeholders_for_cycle = AsyncMock()
    engine._post_process_chat_history_after_cycle = AsyncMock()
    engine._finalize_cycle = AsyncMock(side_effect=lambda **kwargs: kwargs["state"].cycle_end)
    engine._emit_flow_step = AsyncMock()
    engine._emit_planner_progress = AsyncMock()
    engine._record_tool_execution_effects = AsyncMock()
    engine._refresh_jargon_reference_message = AsyncMock(return_value=None)
    engine._build_planner_injected_user_messages = AsyncMock(return_value=[])

    async def wrapped_planner(**kwargs):
        names = [tool["name"] for tool in kwargs.get("tool_definitions") or []]
        seen_tools.append(names)
        return await planner(executed, names)

    engine._run_interruptible_planner = wrapped_planner
    await chat._internal_turn_queue.put("message")
    await engine.run_loop()
    return chat, engine, executed, seen_tools


@pytest.mark.asyncio
async def test_repeated_identical_tool_call_triggers_guard_and_stops_loop(monkeypatch):
    call_index = 0

    async def planner(executed, names):
        del executed
        nonlocal call_index
        call_index += 1
        if "query_memory" not in names:
            return _chat_response(content="根据现有信息回复。")
        return _chat_response(tool_name="query_memory", arguments=dict(MEMORY_ARGS), call_id=f"mem-{call_index}")

    chat, engine, executed, seen_tools = await _run_turn(monkeypatch, planner)
    assert len(executed) == 2
    assert all(item["arguments"] == MEMORY_ARGS for item in executed)
    guard_messages = [
        message.content
        for message in chat._chat_history
        if isinstance(message, ToolResultMessage) and message.tool_name == "query_memory" and not message.success
    ]
    assert guard_messages == [REPEAT_GUARD_TEXT]
    assert len(seen_tools) < 16
    assert "query_memory" not in seen_tools[-1]
    assert set(seen_tools[-1]) <= {"reply", "wait"}
    assert engine._force_reply_without_tools is True


@pytest.mark.asyncio
async def test_distinct_tool_arguments_are_not_blocked_by_repeat_guard(monkeypatch):
    async def planner(executed, names):
        del names
        if len(executed) >= 3:
            return _chat_response(content="三次不同查询都已完成。")
        arguments = dict(MEMORY_ARGS)
        arguments["time_end"] = f"2026-12-0{len(executed) + 2}T00:00:00"
        return _chat_response(tool_name="query_memory", arguments=arguments, call_id=f"mem-{len(executed) + 1}")

    chat, engine, executed, seen_tools = await _run_turn(monkeypatch, planner)
    assert len(executed) == 3
    assert len({item["arguments"]["time_end"] for item in executed}) == 3
    assert all("请勿重复查询" not in message.content for message in chat._chat_history if isinstance(message, ToolResultMessage))
    assert engine._force_reply_without_tools is False
    assert len(engine._turn_tool_call_counts) == 3
    assert len(seen_tools) < 16
