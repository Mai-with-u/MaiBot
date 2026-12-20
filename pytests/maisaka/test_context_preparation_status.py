from datetime import datetime
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import asyncio

import pytest

from src.chat.message_receive.message import SessionMessage
from src.common.data_models.message_component_data_model import MessageSequence
from src.maisaka import reasoning_engine
from src.maisaka.chat_loop_service import MaisakaChatLoopService
from src.maisaka.context.messages import ReferenceMessage, SessionBackedMessage
from src.maisaka.runtime import MaisakaHeartFlowChatting


@pytest.mark.parametrize("receive_late,recall", [(False, "记忆"), (True, "记忆"), (True, ""), (True, RuntimeError())])
@pytest.mark.asyncio
async def test_context_status_tracks_parallel_injections(
    monkeypatch: pytest.MonkeyPatch, receive_late: bool, recall: str | RuntimeError,
) -> None:
    statuses = []
    logs = []
    started = asyncio.Event()
    release_profile = asyncio.Event()
    profile_inputs = []
    image_inputs = []

    memory = AsyncMock(side_effect=[recall, ""])

    async def profile(**kwargs):
        profile_inputs.append(kwargs["pending_messages"])
        started.set()
        await release_profile.wait()
        return ["画像"]

    async def image(**kwargs):
        image_inputs.append(kwargs["source_messages"])
        return "图片"

    monkeypatch.setattr(reasoning_engine.heuristic_memory_injector, "build_injection_message", memory)
    monkeypatch.setattr(reasoning_engine.image_memory_injector, "build_injection_message", image)
    monkeypatch.setattr(reasoning_engine, "build_person_profile_injection_messages", profile)
    monkeypatch.setattr(reasoning_engine.global_config.debug, "save_maisaka_reasoning", False)
    monkeypatch.setattr(reasoning_engine, "resolve_enable_visual_planner", lambda: True)
    monkeypatch.setattr(reasoning_engine.logger, "info", logs.append)
    engine = object.__new__(reasoning_engine.MaisakaReasoningEngine)
    engine._force_reply_without_tools = False
    history = []
    select_history = Mock(side_effect=lambda messages, **kwargs: (list(messages) if messages else history, "test"))
    engine._runtime = cast(MaisakaHeartFlowChatting, SimpleNamespace(
        session_id="session",
        log_prefix="[测试]",
        _chat_history=[],
        _max_context_size=100,
        chat_stream=SimpleNamespace(is_group_session=False),
        _chat_loop_service=SimpleNamespace(select_llm_context_messages=select_history),
        _cycle_counter=1,
        _consecutive_wait_count=0,
        _update_stage_status=lambda *args, **kwargs: statuses.append(args),
    ))
    engine._build_action_tool_definitions = AsyncMock(return_value=([], "工具目录"))
    reference = ReferenceMessage("final", datetime(2026, 1, 3))
    engine._refresh_jargon_reference_message = AsyncMock(
        side_effect=[ReferenceMessage("stale", datetime(2026, 1, 2)), reference] if receive_late else [None]
    )
    engine._emit_flow_step = AsyncMock()
    engine._run_interruptible_planner = AsyncMock()
    late = SessionMessage("late", datetime(2026, 1, 1), "test")
    late.session_id = "session"
    sent = SessionMessage("sent", datetime(2026, 1, 2), "test")
    sent.session_id = "session"
    if receive_late:
        engine._runtime._chat_history.append(
            SessionBackedMessage.from_session_message(
                sent, raw_message=MessageSequence(components=[]), visible_text="sent", source_kind="guided_reply"
            )
        )
    pending: list[SessionMessage] = []
    engine._runtime._has_pending_messages = lambda: bool(pending)
    engine._runtime._wait_for_message_quiet_period = AsyncMock()
    engine._runtime._mark_message_turn_unscheduled = lambda: None
    engine._runtime._collect_pending_messages = lambda: [pending.pop()]
    engine._build_history_message = Mock(
        return_value=SessionBackedMessage.from_session_message(
            late, raw_message=MessageSequence(components=[]), visible_text="late"
        )
    )
    state = reasoning_engine.CycleRuntimeState()

    task = asyncio.create_task(
        engine._run_planner_request(
            trigger_message=SessionMessage("first", datetime(2025, 12, 31), "test"),
            source_messages=[],
            round_index=0,
            round_text="第 1 轮",
            state=state,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    await asyncio.sleep(0)
    assert statuses[-1] == ("组织上下文", "正在等待：人物画像")
    assert not any("上下文准备" in entry for entry in logs)
    if receive_late:
        pending.append(late)
    release_profile.set()
    await task
    assert not pending
    planner_history, reason = engine._run_interruptible_planner.call_args.kwargs["preselected_history"]
    if receive_late:
        assert state.reply_target_message is late
        assert state.preparation_messages == [late]
        assert [message.message_id for message in planner_history[:-1]] == ["late", "sent"]
        assert planner_history[-1] is reference
        assert engine._runtime._chat_history == planner_history
        assert select_history.call_count == 2
        assert profile_inputs == image_inputs == [[], [late]]
    else:
        select_history.assert_called_once_with(
            [], request_kind="planner", max_context_size=100, is_group_chat=False, priority_messages=(),
        )
        assert planner_history is history
    shared_history = engine._build_action_tool_definitions.call_args.kwargs["selected_history"]
    assert engine._refresh_jargon_reference_message.call_args.kwargs["selected_history"] is shared_history
    assert all(not call.kwargs["persist"] for call in engine._refresh_jargon_reference_message.await_args_list)
    assert shared_history == (planner_history[:-1] if receive_late else planner_history)
    assert reason == "test"
    expected = ["记忆", "画像", "图片"] if recall == "记忆" else ["画像", "图片"]
    assert engine._run_interruptible_planner.call_args.kwargs["injected_user_messages"] == expected
    memory.assert_awaited_once_with(session_id="session")
    assert engine._run_interruptible_planner.call_args.kwargs["deferred_tools_reminder"] == "工具目录"
    (summary,) = [entry for entry in logs if "上下文准备" in entry]
    assert all(
        f"{name}=" in summary for name in ("总耗时", "可用工具", "黑话参考", "启发式记忆", "人物画像", "图片记忆")
    )
    engine._refresh_jargon_reference_message = AsyncMock(return_value=None)
    await engine._run_planner_request(
        trigger_message=late, source_messages=[late], round_index=1, round_text="第 2 轮",
        state=reasoning_engine.CycleRuntimeState(),
    )
    assert memory.await_count == 2
    assert engine._run_interruptible_planner.call_args.kwargs["injected_user_messages"] == ["画像", "图片"]


@pytest.mark.asyncio
async def test_late_arrival_reaches_bounded_planner_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reasoning_engine.global_config.chat, "private_use_token_limit", False)
    monkeypatch.setattr(reasoning_engine, "resolve_enable_visual_planner", lambda: True)
    history = [
        SessionBackedMessage.from_session_message(
            SessionMessage(str(day), datetime(2026, 1, day), "test"),
            raw_message=MessageSequence(components=[]), visible_text=str(day), source_kind="guided_reply",
        ) for day in range(2, 8)
    ]
    late = SessionMessage("late", datetime(2026, 1, 1), "test")
    late.session_id = "session"
    service = SimpleNamespace(
        select_llm_context_messages=MaisakaChatLoopService.select_llm_context_messages,
        last_planner_prompt_tokens=0, planner_request_snapshot=None,
    )
    engine = reasoning_engine.MaisakaReasoningEngine(cast(MaisakaHeartFlowChatting, SimpleNamespace(
        session_id="session", log_prefix="[测试]", _chat_history=history, _max_context_size=2,
        chat_stream=SimpleNamespace(is_group_session=False), _cycle_counter=1, _consecutive_wait_count=0,
        _chat_loop_service=service, _update_stage_status=Mock(), _has_pending_messages=lambda: False,
        _max_context_tokens=None, _get_pending_wait_tool_call_ids=set,
    )))
    engine._build_history_message = Mock(return_value=SessionBackedMessage.from_session_message(
        late, raw_message=MessageSequence(components=[]), visible_text="late",
    ))
    await engine._ingest_messages([late])
    cycle = reasoning_engine.CycleDetail(cycle_id=1)
    await engine._post_process_chat_history_after_cycle(cycle, enable_compaction=False, enable_learning=False)
    engine._build_action_tool_definitions = AsyncMock(return_value=([], ""))
    engine._refresh_jargon_reference_message = AsyncMock(return_value=None)
    engine._build_planner_injected_user_messages = AsyncMock(return_value=[])
    engine._emit_flow_step = AsyncMock()
    engine._run_interruptible_planner = AsyncMock()
    await engine._run_planner_request(
        trigger_message=late, source_messages=[late], round_index=1, round_text="第 2 轮",
        state=reasoning_engine.CycleRuntimeState(),
    )
    selected, _ = engine._run_interruptible_planner.call_args.kwargs["preselected_history"]
    assert [message.message_id for message in selected] == ["late", "4", "5", "6", "7"]
    assert engine._build_action_tool_definitions.call_args.kwargs["selected_history"] is selected
    assert engine._refresh_jargon_reference_message.call_args.kwargs["selected_history"] is selected
    assert [message.message_id for message in history] == ["late", "2", "3", "4", "5", "6", "7"]
    await engine._post_process_chat_history_after_cycle(cycle, enable_compaction=False, enable_learning=False)
    assert engine._runtime._chat_history == history[-5:]
