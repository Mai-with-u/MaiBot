"""迟到消息按时间顺序插入、首轮补收合并及回复目标过滤。"""

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Dict, List, cast
from unittest.mock import AsyncMock, Mock
import asyncio

import pytest

from src.chat.heart_flow.heartFC_utils import CycleDetail
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import MessageSequence
from src.common.prompt_i18n import load_prompt
from src.core.tooling import ToolExecutionResult
from src.maisaka import reasoning_engine
from src.maisaka.chat_loop_service import ChatResponse, MaisakaChatLoopService
from src.maisaka.context.message_id_alias import to_display_message_id
from src.maisaka.context.messages import (
    ContentContextMessage,
    LLMContextMessage,
    ReferenceMessage,
    SessionBackedMessage,
    ToolResultMessage,
)
from src.maisaka.context.post_processor import process_chat_history_after_cycle
from src.maisaka.reasoning_engine import CycleRuntimeState, MaisakaReasoningEngine, TurnStartContext
from src.maisaka.runtime import MaisakaHeartFlowChatting, PlannerInterruptController


def _make_session_message(message_id: str, timestamp: datetime, *, is_notify: bool = False) -> SessionMessage:
    message = SessionMessage(message_id, timestamp, "test")
    message.session_id = "session"
    message.is_notify = is_notify
    return message


def _make_backed_message(
    message_id: str,
    timestamp: datetime,
    *,
    source_kind: str = "user",
    is_notify: bool = False,
) -> SessionBackedMessage:
    session_message = _make_session_message(message_id, timestamp, is_notify=is_notify)
    return SessionBackedMessage.from_session_message(
        session_message,
        raw_message=MessageSequence(components=[]),
        visible_text=message_id,
        source_kind=source_kind,
    )


def _make_empty_chat_response() -> ChatResponse:
    return ChatResponse(
        output_items=(),
        request_messages=[],
        selected_history_count=0,
        tool_count=0,
        prompt_tokens=0,
        built_message_count=0,
        completion_tokens=0,
        total_tokens=0,
    )


def test_insert_chat_history_message_orders_late_session_messages_within_boundary() -> None:
    now = datetime(2026, 1, 1)
    engine = object.__new__(MaisakaReasoningEngine)
    runtime = object.__new__(MaisakaHeartFlowChatting)
    runtime._chat_history = []
    engine._runtime = runtime

    first = _make_backed_message("first", now + timedelta(seconds=1))
    boundary = ContentContextMessage(
        raw_message=MessageSequence(components=[]),
        visible_text="boundary",
        timestamp=now,
    )
    newest = _make_backed_message("newest", now + timedelta(seconds=3))
    late = _make_backed_message("late", now + timedelta(seconds=2))
    equal = _make_backed_message("equal", now + timedelta(seconds=2))
    trailing_internal = ContentContextMessage(
        raw_message=MessageSequence(components=[]),
        visible_text="internal",
        timestamp=now - timedelta(seconds=10),
    )

    runtime._chat_history.extend([first, boundary, newest])
    assert engine._insert_chat_history_message(late) == 2
    assert engine._insert_chat_history_message(equal) == 3
    assert engine._insert_chat_history_message(trailing_internal) == 5
    assert runtime._chat_history == [first, boundary, late, equal, newest, trailing_internal]


@pytest.mark.asyncio
async def test_first_round_merges_pending_messages_into_cached_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 1, 1)
    first = _make_session_message("first", now)
    late = _make_session_message("late", now + timedelta(seconds=1))

    internal_turn_queue: asyncio.Queue[str] = asyncio.Queue()
    internal_turn_queue.put_nowait("message")
    runtime_ns = SimpleNamespace(
        session_id="session",
        log_prefix="[测试]",
        _running=True,
        _STATE_RUNNING="running",
        _STATE_WAIT="wait",
        _STATE_STOP="stop",
        _agent_state="running",
        _max_internal_rounds=10,
        _max_context_size=100,
        _chat_history=[],
        _monitor_run_id="run",
        _internal_turn_queue=internal_turn_queue,
        _planner_interrupt=PlannerInterruptController(),
        chat_stream=SimpleNamespace(is_group_session=False),
        _chat_loop_service=SimpleNamespace(passive_replyer_override=None),
        _consume_forced_turn_reason=lambda: None,
        _start_planner_continuation=Mock(),
        _update_stage_status=Mock(),
        _enter_stop_state=Mock(),
        _prepare_tool_prompt_records=Mock(return_value={}),
        _render_context_usage_panel=Mock(),
    )
    runtime_ns._message_turn_scheduler = SimpleNamespace(
        start_planner_turn=lambda logical_turn_id: 0,
        record_planner_run=Mock(),
        finish_planner_turn=lambda: setattr(runtime_ns, "_running", False),
    )
    runtime = cast(MaisakaHeartFlowChatting, runtime_ns)

    engine = MaisakaReasoningEngine(runtime)
    engine._prepare_turn_start_context = AsyncMock(return_value=TurnStartContext([first], first, False, False, False))
    engine._ingest_pending_messages = AsyncMock(return_value=[late])
    engine._start_cycle_round = AsyncMock(return_value=(SimpleNamespace(cycle_id=1, time_records={}), "第 1 轮"))
    engine._refresh_visual_placeholders_for_cycle = AsyncMock()
    engine._post_process_chat_history_after_cycle = AsyncMock()
    engine._end_cycle = AsyncMock(return_value=SimpleNamespace(time_records={}))

    async def fake_request(**kwargs: object) -> None:
        state = cast(CycleRuntimeState, kwargs["state"])
        state.response = _make_empty_chat_response()

    engine._run_planner_request = AsyncMock(side_effect=fake_request)
    engine._handle_planner_response_actions = AsyncMock(return_value=True)
    monkeypatch.setattr("src.maisaka.reasoning_engine.emit_planner_snapshot", AsyncMock())

    await asyncio.wait_for(engine.run_loop(), timeout=2)

    (call,) = engine._run_planner_request.await_args_list
    assert call.kwargs["source_messages"] == [first, late]
    assert call.kwargs["trigger_message"] is late


def _planner_with_history(
    monkeypatch: pytest.MonkeyPatch,
    history: List[LLMContextMessage],
    *,
    group: bool,
) -> MaisakaReasoningEngine:
    engine = object.__new__(MaisakaReasoningEngine)
    engine._force_reply_without_tools = False
    engine._runtime = cast(
        MaisakaHeartFlowChatting,
        SimpleNamespace(
            session_id="session",
            log_prefix="[测试]",
            _chat_history=history,
            _max_context_size=100,
            chat_stream=SimpleNamespace(is_group_session=group),
            _chat_loop_service=SimpleNamespace(select_llm_context_messages=lambda h, **kw: (list(h), "test")),
            _cycle_counter=1,
            _consecutive_wait_count=0,
            _update_stage_status=Mock(),
        ),
    )
    engine._build_action_tool_definitions = AsyncMock(return_value=([], ""))
    engine._refresh_jargon_reference_message = AsyncMock(return_value=None)
    engine._build_planner_injected_user_messages = AsyncMock(return_value=[])
    engine._emit_flow_step = AsyncMock()
    engine._run_interruptible_planner = AsyncMock(return_value=_make_empty_chat_response())
    monkeypatch.setattr(reasoning_engine, "resolve_enable_visual_planner", lambda: True)
    return engine


@pytest.mark.asyncio
async def test_reply_target_skips_guided_reply_after_late_user_message_insertion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 1, 1)
    late = _make_backed_message("late", now + timedelta(seconds=1), source_kind="user")
    sent = _make_backed_message("sent", now + timedelta(seconds=2), source_kind="guided_reply")
    history: List[LLMContextMessage] = []
    engine = _planner_with_history(monkeypatch, history, group=False)

    engine._insert_chat_history_message(sent)
    assert engine._insert_chat_history_message(late) == 0
    assert history == [late, sent]

    state = CycleRuntimeState()
    await engine._run_planner_request(
        trigger_message=late.original_message,
        source_messages=[late.original_message],
        round_index=0,
        round_text="第 1 轮",
        state=state,
    )

    assert state.reply_target_message is late.original_message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "repeat",
        "skipped_after_blocked",
        "partial_after_blocked",
        "redelivery",
        "other_user",
        "other_text",
        "no_at",
        "timer",
        "next_round",
        "sent",
        "other_target",
        "notify",
        "other_chat",
        "private",
        "empty",
    ],
)
async def test_repeated_at_after_rejection_only_hints_the_new_request(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    now = datetime(2026, 1, 1)
    old = _make_backed_message("original", now)
    current = _make_backed_message(
        "original" if case == "redelivery" else "new-platform-message-id", now + timedelta(seconds=20)
    )
    for entry in (old, current):
        user = "other" if entry is current and case == "other_user" else "sender"
        entry.original_message.message_info = MessageInfo(user_info=UserInfo(user_id=user, user_nickname="群友"))
        entry.original_message.processed_plain_text = (
            "新话题" if entry is current and case == "other_text" else "收到请回复"
        )
        entry.original_message.is_at = entry is old or case != "no_at"
    current.original_message.is_notify = case == "notify"
    if case == "other_chat":
        current.original_message.session_id = "other"
    if case == "empty":
        old.original_message.processed_plain_text = current.original_message.processed_plain_text = " "
    result = ToolResultMessage(
        content="{}",
        timestamp=now + timedelta(seconds=2),
        tool_call_id="call",
        logical_turn_id="previous",
        tool_name="reply",
        success=case == "sent",
        metadata={"blocked_reply_target_id": "unrelated" if case == "other_target" else old.message_id},
    )
    history: List[LLMContextMessage] = [old, result]
    if case in {"skipped_after_blocked", "partial_after_blocked"}:
        skipped = case == "skipped_after_blocked"
        history.append(
            ToolResultMessage(
                content="未执行" if skipped else "部分送达",
                timestamp=now + timedelta(seconds=3),
                tool_call_id="later",
                logical_turn_id="previous" if skipped else "background",
                tool_name="reply",
                success=False,
                metadata={} if skipped else {"pause_execution": True, "partial_delivery": True},
            )
        )
    history.append(current)
    original_history = list(history)
    engine = _planner_with_history(monkeypatch, history, group=case != "private")
    await engine._run_planner_request(
        trigger_message=current.original_message,
        source_messages=[] if case == "timer" else [current.original_message],
        round_index=1 if case == "next_round" else 0,
        round_text="测试",
        state=CycleRuntimeState(),
    )
    call = cast(AsyncMock, engine._run_interruptible_planner).await_args
    assert call is not None
    reminders = call.kwargs["tail_user_messages"]
    if case in {"repeat", "skipped_after_blocked"}:
        assert len(reminders) == 1
        alias = to_display_message_id(current.message_id)
        assert reminders == [load_prompt("planner_repeated_request", msg_id=alias).strip()]
        assert alias in reminders[0] and current.original_message.message_id not in reminders[0]
    else:
        assert reminders == []
    assert history == original_history


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcomes", "expect_hint", "expected_suppressions"),
    [(["blocked"], True, 1), (["blocked", "partial"], False, 2), (["blocked", "mixed_partial"], False, 1)],
)
async def test_passive_reply_keeps_delivery_outcome_until_new_mention(
    monkeypatch: pytest.MonkeyPatch, outcomes: List[str], expect_hint: bool, expected_suppressions: int
) -> None:
    now = datetime(2026, 1, 1)
    old = _make_backed_message("original", now)
    current = _make_backed_message("new-message", now + timedelta(seconds=20))
    for entry in (old, current):
        entry.original_message.message_info = MessageInfo(user_info=UserInfo(user_id="sender", user_nickname="群友"))
        entry.original_message.processed_plain_text = "收到请回复"
        entry.original_message.is_at = True

    history: List[LLMContextMessage] = [old]
    engine = _planner_with_history(monkeypatch, history, group=True)
    engine._turn_passive_replyer = True
    engine._runtime._chat_loop_service = Mock(
        planner_request_snapshot=None, select_llm_context_messages=MaisakaChatLoopService.select_llm_context_messages
    )
    engine._runtime._message_turn_scheduler = Mock()
    engine._record_tool_execution_effects = AsyncMock()
    execute = AsyncMock()
    monkeypatch.setattr(reasoning_engine, "execute_reply", execute)
    # 同一条用户消息可以在后台任务唤醒时再次成为回复目标。
    for cycle_id, outcome in enumerate(outcomes, start=1):
        guidance = "本轮不再重试。" if outcome == "blocked" else "部分内容已送达。"
        delivery: Dict[str, object] = {}
        if outcome == "blocked":
            delivery["blocked_reply_target_id"] = old.message_id
        else:
            delivery["partial_delivery"] = True
        error = "可见回复生成成功，但发送失败。"
        if outcome != "mixed_partial":
            delivery["pause_execution"] = True
            error = "本次发送时机器人被禁言。"
        execute.return_value = ToolExecutionResult(
            tool_name="reply",
            success=False,
            error_message=error,
            structured_content={"guidance": guidance},
            metadata=delivery,
        )
        await engine._reply_from_planner_content(
            "发言指导", CycleDetail(cycle_id=cycle_id), CycleRuntimeState(reply_target_message=old.original_message)
        )
        assert isinstance(history[-1], ReferenceMessage)
        assert history[-1].content == f"{error}{guidance}"
        history[:] = process_chat_history_after_cycle(history, max_context_size=100).history

    suppress = cast(Mock, engine._runtime._message_turn_scheduler.suppress_current_silence_check)
    assert suppress.call_count == expected_suppressions
    assert not any(isinstance(message, ToolResultMessage) for message in history)
    history.append(current)
    await engine._run_planner_request(
        trigger_message=current.original_message,
        source_messages=[current.original_message],
        round_index=0,
        round_text="测试",
        state=CycleRuntimeState(),
    )
    call = cast(AsyncMock, engine._run_interruptible_planner).await_args
    assert call is not None
    hint = load_prompt("planner_repeated_request", msg_id=to_display_message_id(current.message_id)).strip()
    assert call.kwargs["tail_user_messages"] == ([hint] if expect_hint else [])
