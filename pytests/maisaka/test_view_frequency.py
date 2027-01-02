"""群聊连续思考、批次去重、定时与静默唤醒。"""

from datetime import datetime, timezone
from functools import partial
from types import SimpleNamespace
from typing import Any, Literal, Optional, Protocol, cast
from unittest.mock import AsyncMock, Mock
import asyncio
import gc
import weakref

import pytest

from src.chat.heart_flow.heartFC_utils import CycleDetail
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
from src.core.tooling import ToolExecutionResult
from src.llm_models.payload_content.context_item import build_portable_output_items
from src.maisaka.chat_loop_service import ChatResponse, MaisakaChatLoopService
from src.maisaka.context.messages import ToolResultMessage
from src.maisaka.reasoning_engine import CycleEnd, CycleRuntimeState, MaisakaReasoningEngine, TurnStartContext
from src.maisaka.runtime import MAX_RETAINED_MESSAGE_CACHE_SIZE, MaisakaHeartFlowChatting, PlannerInterruptController
from src.maisaka.scenes import group_scheduling as scheduling
from src.maisaka.scenes.group_scheduling import GroupTurnScheduler
from src.maisaka.turn_trigger.gates import WaitTimeoutTrigger
from src.maisaka.turn_trigger.view_frequency import mean_message_interval, predict_message_interval


class _RuntimeOverrides(Protocol):
    _max_context_size: int
    scene: object


def _group_scheduler(runtime: MaisakaHeartFlowChatting) -> GroupTurnScheduler:
    scheduler = runtime._message_turn_scheduler
    if not isinstance(scheduler, GroupTurnScheduler):
        raise AssertionError(f"期望群聊调度器，实际是 {type(scheduler).__name__}")
    return scheduler


def _session_message(message_id: str, timestamp: Optional[float] = None, user_id: str = "user") -> SessionMessage:
    return cast(SessionMessage, SimpleNamespace(
        message_id=message_id, platform="qq",
        received_at=datetime.fromtimestamp(timestamp, timezone.utc) if timestamp is not None else None,
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id=user_id)),
    ))


def test_interval_uses_receive_order_and_two_context_means() -> None:
    assert mean_message_interval([20, 0, 10, 10]) == 10
    assert mean_message_interval([10, 10]) is None
    assert predict_message_interval(10, 30) == 20
    assert predict_message_interval(10, None) == 10
    assert predict_message_interval(None, None) is None


def make_scheduler() -> GroupTurnScheduler:
    runtime = SimpleNamespace(
        message_cache=[_session_message("one")],
        _max_context_size=50,
        _chat_history=[],
        _last_processed_index=0,
        log_prefix="test",
        chat_stream=SimpleNamespace(is_group_session=True),
        _has_forced_turn_trigger=lambda: False,
        _fixed_message_debouncer=SimpleNamespace(consume=Mock()),
    )
    return GroupTurnScheduler(cast(MaisakaHeartFlowChatting, runtime))


def test_each_batch_is_sampled_once_and_new_batch_keeps_context(monkeypatch: pytest.MonkeyPatch) -> None:
    scheduler = make_scheduler()
    runtime = scheduler._runtime
    monkeypatch.setattr(scheduler, "_arm_silence_check", Mock())
    monkeypatch.setattr("src.maisaka.scenes.group_scheduling.filter_external_messages", lambda messages, **kw: messages)
    draw = Mock(side_effect=[0.9, 0.1])
    monkeypatch.setattr("src.maisaka.scenes.group_scheduling.random.random", draw)
    assert scheduler._evaluate_scene(1, 0.5).decision == "wait"
    assert scheduler._evaluate_scene(1, 0.5).decision == "wait"
    draw.assert_called_once()
    runtime.message_cache.append(_session_message("two"))
    assert scheduler._evaluate_scene(2, 0.5).decision == "trigger"
    assert len(runtime.message_cache) == 2
    assert cast(Mock, runtime._fixed_message_debouncer.consume).call_count == 2


def test_pending_window_reads_each_message_once(monkeypatch: pytest.MonkeyPatch) -> None:
    scheduler = make_scheduler()
    runtime = scheduler._runtime
    runtime.message_cache.clear()
    monkeypatch.setattr(scheduler, "_arm_silence_check", lambda: None)
    monkeypatch.setattr("src.maisaka.turn_trigger.messages.get_online_bot_accounts", lambda platform: set())
    monkeypatch.setattr(scheduling.random, "random", lambda: 0.9)
    filtered = Mock(wraps=scheduling.filter_external_messages)
    monkeypatch.setattr(scheduling, "filter_external_messages", filtered)

    for i in range(1000):
        runtime.message_cache.append(_session_message(str(i), 1000 + i))
        assert scheduler._context_interval() == (1 if i else None)
        assert not scheduler._evaluate_scene(i + 1, 0.01).should_trigger

    assert sum(len(call.args[0]) for call in filtered.call_args_list) == 1000
    assert cast(Mock, runtime._fixed_message_debouncer.consume).call_count == 1000


def test_pending_times_follow_window_and_consumption(monkeypatch: pytest.MonkeyPatch) -> None:
    scheduler = make_scheduler()
    runtime = scheduler._runtime
    monkeypatch.setattr("src.maisaka.turn_trigger.messages.get_online_bot_accounts", lambda platform: {"self"})
    cast(_RuntimeOverrides, runtime)._max_context_size = 3
    runtime._chat_history = [
        Mock(source="user", count_in_context=True, received_at=datetime.fromtimestamp(1040, timezone.utc)),
        Mock(source="user", count_in_context=False, received_at=datetime.fromtimestamp(1100, timezone.utc)),
    ]
    runtime.message_cache = [_session_message("done", 1500), _session_message("a", 1010)]
    runtime._last_processed_index = 1
    assert scheduler._context_interval() == 30

    # 同时刻的两条消息都占用上下文窗口，截取后再对时间去重。
    for i, ts in enumerate((1020, 1000, 1020)):
        runtime.message_cache.append(_session_message(str(i), ts))
    runtime.message_cache.append(_session_message("bot", 1600, "self"))
    assert scheduler._context_interval() == 20
    cast(_RuntimeOverrides, runtime)._max_context_size = 5
    assert scheduler._context_interval() == pytest.approx(40 / 3)

    del runtime.message_cache[:1]
    runtime._last_processed_index = 0
    assert scheduler._context_interval() == pytest.approx(40 / 3)
    runtime._last_processed_index = len(runtime.message_cache)
    assert scheduler._context_interval() is None
    runtime.message_cache.append(_session_message("new", 1050))
    assert scheduler._context_interval() == 10
    runtime.message_cache = [_session_message("reset", 1060)]
    runtime._last_processed_index = 0
    assert scheduler._context_interval() == 20


def test_pending_accounts_change_and_batch_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    scheduler = make_scheduler()
    runtime = scheduler._runtime
    runtime.message_cache = [_session_message("user", 1000)]
    online = {"bot"}
    monkeypatch.setattr("src.maisaka.turn_trigger.messages.get_online_bot_accounts", lambda platform: set(online))
    monkeypatch.setattr(scheduler, "_arm_silence_check", lambda: None)
    draw = Mock(return_value=0.9)
    monkeypatch.setattr(scheduling.random, "random", draw)

    def evaluate() -> None:
        scheduler._evaluate_scene(len(runtime.message_cache) - runtime._last_processed_index, 0.1)

    evaluate()
    runtime.message_cache.append(_session_message("bot", 1100, "bot"))
    evaluate()
    assert scheduler._context_interval() is None
    draw.assert_called_once()
    online.clear()
    assert scheduler._context_interval() == 100
    evaluate()
    assert draw.call_count == 2
    online.add("bot")
    evaluate()
    assert draw.call_count == 3
    runtime.message_cache = [_session_message("user", 1200)]
    evaluate()
    assert draw.call_count == 3
    runtime.message_cache = [_session_message("other", 1200)]
    evaluate()
    assert draw.call_count == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_state", ["stop", "wait"])
async def test_silence_samples_once_until_next_message(
    monkeypatch: pytest.MonkeyPatch, agent_state: Literal["stop", "wait"],
) -> None:
    scheduler = make_scheduler()
    runtime = scheduler._runtime
    runtime._running = True
    runtime._last_message_received_at = 100.0
    runtime._focus_group = None
    runtime._agent_state = agent_state
    runtime._STATE_RUNNING = "running"
    runtime._STATE_WAIT = "wait"
    runtime._message_turn_scheduled = False
    runtime._is_reply_frequency_silent = lambda: False
    runtime._get_message_quiet_period_remaining_seconds = lambda: 0
    runtime._get_effective_reply_frequency = Mock(side_effect=[0.32, 0.6])
    runtime._enqueue_message_turn = Mock()
    runtime._pending_wait_started_at = 100.0
    runtime._cancel_wait_timeout_task = Mock()
    runtime._schedule_message_turn = Mock()
    monkeypatch.setattr(scheduler, "_context_interval", lambda: 10.0)
    monkeypatch.setattr("src.maisaka.scenes.group_scheduling.time.time", lambda: 120.0)
    draw = Mock(return_value=0.3)
    monkeypatch.setattr("src.maisaka.scenes.group_scheduling.random.random", draw)

    scheduler.observe_message()
    silence_task = scheduler._silence_task
    assert silence_task is not None
    await silence_task
    draw.assert_called_once()
    runtime._enqueue_message_turn.assert_not_called()
    runtime._cancel_wait_timeout_task.assert_not_called()
    assert not scheduler.consume_silence_trigger()
    scheduler.finish_planner_turn()
    assert scheduler._silence_task is None

    runtime._last_message_received_at = 110.0
    scheduler.observe_message()
    silence_task = cast(Optional[asyncio.Task[None]], scheduler._silence_task)
    assert silence_task is not None
    await silence_task
    assert draw.call_count == 2
    runtime._enqueue_message_turn.assert_called_once()
    assert scheduler.consume_silence_trigger()
    assert not scheduler.consume_silence_trigger()
    scheduler.finish_planner_turn()
    assert scheduler._silence_task is None
    assert runtime._cancel_wait_timeout_task.call_count == int(agent_state == "wait")


def _silence_scheduler(monkeypatch: pytest.MonkeyPatch) -> GroupTurnScheduler:
    scheduler = make_scheduler()
    runtime = scheduler._runtime
    runtime._running = True
    runtime._last_message_received_at = 100.0
    runtime._focus_group = None
    runtime._agent_state = "stop"
    runtime._STATE_RUNNING = "running"
    runtime._message_turn_scheduled = False
    runtime._is_reply_frequency_silent = lambda: False
    runtime._schedule_message_turn = Mock()
    runtime._has_pending_messages = Mock(return_value=False)
    monkeypatch.setattr(scheduler, "_context_interval", lambda: 10.0)
    return scheduler


@pytest.mark.asyncio
async def test_blocked_reply_skips_silence_only_for_consumed_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    scheduler = _silence_scheduler(monkeypatch)
    runtime = scheduler._runtime

    scheduler.suppress_current_silence_check()
    scheduler.finish_planner_turn()
    assert scheduler._silence_task is None

    runtime._schedule_message_turn = Mock()
    runtime._last_message_received_at = 110.0
    runtime._has_pending_messages = Mock(return_value=True)
    scheduler.suppress_current_silence_check()
    scheduler.finish_planner_turn()
    runtime._schedule_message_turn.assert_called_once_with()
    assert scheduler._silence_task is not None
    scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("blocked", "pending"), [(True, False), (True, True), (False, False)])
async def test_passive_reply_failure_only_suppresses_silence_for_handled_rejection(
    monkeypatch: pytest.MonkeyPatch, blocked: bool, pending: bool
) -> None:
    scheduler = _silence_scheduler(monkeypatch)
    runtime = scheduler._runtime
    runtime._has_pending_messages = Mock(return_value=pending)
    runtime._schedule_message_turn = Mock()
    runtime._message_turn_scheduler = scheduler
    runtime.session_id = "session"
    runtime._chat_loop_service = Mock(planner_request_snapshot=None)
    runtime._update_stage_status = Mock()
    runtime._STATE_STOP = "stop"
    runtime._consecutive_wait_count = 3
    runtime._end_planner_continuation = Mock()
    runtime._reset_consecutive_wait_count = partial(MaisakaHeartFlowChatting._reset_consecutive_wait_count, runtime)
    runtime._enter_stop_state = partial(MaisakaHeartFlowChatting._enter_stop_state, runtime)
    runtime._end_logical_turn = Mock()
    engine = MaisakaReasoningEngine(runtime)
    engine._turn_passive_replyer = True
    engine._record_tool_execution_effects = AsyncMock()
    engine._emit_planner_progress = AsyncMock()
    failure = ToolExecutionResult(
        tool_name="reply", success=False, error_message="发送失败", metadata={"pause_execution": blocked}
    )
    monkeypatch.setattr("src.maisaka.reasoning_engine.execute_reply", AsyncMock(return_value=failure))
    state = CycleRuntimeState(reply_target_message=_session_message("original"))
    response = planner_response()
    response.output_items = build_portable_output_items(content="发言指导", logical_turn_id="turn")
    ended = await engine._handle_planner_response_actions(
        response=response, cycle_detail=CycleDetail(cycle_id=1), state=state, planner_extra_lines=[]
    )
    try:
        assert ended and runtime._consecutive_wait_count == 3
        assert state.reply_delivery_notice == (failure.error_message if blocked else "")
        assert not any(isinstance(message, ToolResultMessage) for message in runtime._chat_history)
        scheduler.finish_planner_turn()
        runtime._schedule_message_turn.assert_called_once_with()
        assert (scheduler._silence_task is None) == (blocked and not pending)
        assert state.cycle_end.reason == ("reply_delivery_blocked" if blocked else "planner_reply_failed")
    finally:
        scheduler.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("interval", "armed"),
    [(scheduling.SILENCE_CHECK_MAX_AGE_SECONDS, True), (8 * 3600.0, False)],
)
async def test_silence_check_skips_when_predicted_interval_exceeds_max_age(
    monkeypatch: pytest.MonkeyPatch, interval: float, armed: bool,
) -> None:
    scheduler = _silence_scheduler(monkeypatch)
    monkeypatch.setattr(scheduler, "_context_interval", lambda: interval)

    scheduler._arm_silence_check()

    assert (scheduler._silence_task is not None) == armed
    scheduler.close()


@pytest.mark.parametrize(
    ("elapsed", "expired"),
    [(scheduling.SILENCE_CHECK_MAX_AGE_SECONDS, False), (scheduling.SILENCE_CHECK_MAX_AGE_SECONDS + 1, True)],
)
def test_silence_check_expires_after_max_age(
    monkeypatch: pytest.MonkeyPatch, elapsed: float, expired: bool,
) -> None:
    monkeypatch.setattr("src.maisaka.scenes.group_scheduling.time.time", lambda: 100.0 + elapsed)

    assert scheduling.GroupTurnScheduler._silence_expired(100.0) == expired


@pytest.mark.asyncio
async def test_check_silence_drops_expired_wakeup_and_keeps_next_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler = _silence_scheduler(monkeypatch)
    runtime = scheduler._runtime
    runtime._STATE_WAIT = "wait"
    runtime._get_message_quiet_period_remaining_seconds = lambda: 0
    runtime._get_effective_reply_frequency = Mock(return_value=1.0)
    runtime._enqueue_message_turn = Mock()
    now = [100.0 + scheduling.SILENCE_CHECK_MAX_AGE_SECONDS + 1.0]
    monkeypatch.setattr("src.maisaka.scenes.group_scheduling.time.time", lambda: now[0])

    expired_task = asyncio.create_task(scheduler._check_silence(10.0))
    scheduler._silence_task = expired_task
    await expired_task

    runtime._enqueue_message_turn.assert_not_called()
    assert not scheduler.consume_silence_trigger()
    assert scheduler._silence_task is None

    runtime._last_message_received_at = now[0] - 1.0
    now[0] += 10.0
    scheduler.observe_message()
    next_task = cast(Optional[asyncio.Task[None]], scheduler._silence_task)
    assert next_task is not None
    await next_task
    runtime._enqueue_message_turn.assert_called_once()
    assert scheduler.consume_silence_trigger()
    assert scheduler._silence_task is None


@pytest.mark.asyncio
async def test_silence_task_is_cancelled_on_close() -> None:
    scheduler = make_scheduler()
    task = asyncio.create_task(asyncio.sleep(3600))
    scheduler._silence_task = task
    scheduler.close()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert scheduler._silence_task is None


def make_engine(monkeypatch: pytest.MonkeyPatch) -> MaisakaReasoningEngine:
    scheduler = make_scheduler()
    runtime = scheduler._runtime
    runtime._message_turn_scheduler = scheduler
    runtime._planner_interrupt = PlannerInterruptController()
    runtime._max_internal_rounds = 100
    cast(_RuntimeOverrides, runtime)._max_context_size = 100
    runtime._chat_history = []
    runtime._last_processed_index = len(runtime.message_cache)
    runtime._get_effective_reply_frequency = lambda: 0.5
    runtime._is_focus_mode_active_for_current_chat = lambda: False
    runtime._chat_loop_service = cast(MaisakaChatLoopService, SimpleNamespace(passive_replyer_override=None))
    runtime._running = True
    runtime._agent_state = "running"
    runtime._STATE_RUNNING = "running"
    runtime._STATE_WAIT = "wait"
    runtime.session_id = "test"
    runtime._monitor_run_id = "run"
    runtime._STATE_STOP = "stop"
    runtime._cancel_wait_timeout_task = Mock()
    runtime._reset_consecutive_wait_count = Mock()
    runtime._end_logical_turn = lambda: MaisakaHeartFlowChatting._end_logical_turn(runtime)
    runtime._enter_stop_state = Mock(side_effect=lambda: MaisakaHeartFlowChatting._enter_stop_state(runtime))
    runtime._prepare_tool_prompt_records = Mock(return_value={})
    runtime._render_context_usage_panel = Mock()
    engine = MaisakaReasoningEngine(runtime)
    engine._end_cycle = AsyncMock(return_value=SimpleNamespace(time_records={}))
    monkeypatch.setattr("src.maisaka.reasoning_engine.emit_planner_snapshot", AsyncMock())
    return engine


def planner_response() -> ChatResponse:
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


@pytest.mark.parametrize("waiting", [False, True])
def test_message_after_thinking_uses_current_frequency(monkeypatch: pytest.MonkeyPatch, waiting: bool) -> None:
    runtime = make_engine(monkeypatch)._runtime
    scheduler = _group_scheduler(runtime)
    runtime._get_effective_reply_frequency = lambda: 0.32
    runtime._get_pending_message_count = lambda: 1
    runtime._schedule_message_turn = scheduler.schedule_message_turn
    runtime._get_message_quiet_period_remaining_seconds = lambda: 0
    runtime._is_reply_frequency_silent = lambda: False
    runtime._message_turn_scheduled = False
    runtime._enqueue_message_turn = Mock()
    runtime._pending_wait_started_at = 10.0
    runtime._update_stage_status = Mock()
    runtime._last_processed_index = 0
    monkeypatch.setattr(scheduler, "_arm_silence_check", Mock())
    monkeypatch.setattr("src.maisaka.scenes.group_scheduling.filter_external_messages", lambda messages, **kw: messages)
    draw = Mock(side_effect=[0.2, 0.1])
    monkeypatch.setattr("src.maisaka.scenes.group_scheduling.random.random", draw)

    scheduler.start_planner_turn("first")
    scheduler.record_planner_run()
    scheduler.schedule_message_turn()
    draw.assert_not_called()

    if waiting:
        runtime._agent_state = runtime._STATE_WAIT
    else:
        runtime._enter_stop_state()
    scheduler.finish_planner_turn()
    draw.assert_called_once()
    runtime._enqueue_message_turn.assert_not_called()
    if waiting:
        cast(Mock, runtime._cancel_wait_timeout_task).assert_not_called()

    runtime.message_cache.append(_session_message("two"))
    scheduler.schedule_message_turn()
    runtime._enqueue_message_turn.assert_called_once()
    if waiting:
        cast(Mock, runtime._cancel_wait_timeout_task).assert_called_once()


@pytest.mark.parametrize("frequency,limit,debt", [(0.07, 8, 6), (0.499, 8, 0), (0.5, 16, 8), (1, 16, 0)])
@pytest.mark.asyncio
async def test_internal_loop_runs_to_frequency_limit(
    monkeypatch: pytest.MonkeyPatch, frequency: float, limit: int, debt: int,
) -> None:
    engine = make_engine(monkeypatch)
    runtime = engine._runtime
    scheduler = _group_scheduler(runtime)
    runtime._get_effective_reply_frequency = lambda: frequency
    runtime._internal_turn_queue = asyncio.Queue()
    runtime._internal_turn_queue.put_nowait("message")
    runtime._consume_forced_turn_reason = lambda: None
    runtime._has_pending_messages = lambda: False
    runtime._start_planner_continuation = Mock()
    runtime._update_stage_status = Mock()
    engine._prepare_turn_start_context = AsyncMock(return_value=TurnStartContext(
        [], cast(SessionMessage, object()), False, False, False,
    ))
    engine._start_cycle_round = AsyncMock(return_value=(SimpleNamespace(cycle_id=1, time_records={}), "round"))
    engine._refresh_visual_placeholders_for_cycle = AsyncMock()
    engine._post_process_chat_history_after_cycle = AsyncMock()
    engine._handle_planner_response_actions = AsyncMock(return_value=False)

    async def request(**kwargs) -> None:
        kwargs["state"].response = planner_response()

    engine._run_planner_request = AsyncMock(side_effect=request)
    monkeypatch.setattr(scheduler, "finish_planner_turn", lambda: setattr(runtime, "_running", False))
    await asyncio.wait_for(engine.run_loop(), timeout=2)
    assert engine._run_planner_request.await_count == limit
    assert scheduler._round_debt == debt
    cast(Mock, runtime._enter_stop_state).assert_called_once()


def test_debt_carries_across_wait_and_frequency_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = make_engine(monkeypatch)
    runtime = engine._runtime
    scheduler = _group_scheduler(runtime)
    runtime._get_effective_reply_frequency = lambda: 0.07
    assert scheduler.start_planner_turn("first") == 0
    for _ in range(4):
        scheduler.record_planner_run()
    runtime._get_effective_reply_frequency = lambda: 1.0
    assert scheduler.start_planner_turn("first") == 4
    assert runtime._max_internal_rounds == 8
    scheduler.record_planner_run()
    assert scheduler._round_debt == 3
    assert scheduler.start_planner_turn("next") == 0
    assert runtime._max_internal_rounds == 16
    runtime._last_processed_index = 0
    monkeypatch.setattr("src.maisaka.scenes.group_scheduling.filter_external_messages", lambda messages, **kw: messages)
    monkeypatch.setattr(scheduler, "_arm_silence_check", Mock())
    runtime._has_forced_turn_trigger = lambda: True
    assert scheduler._evaluate_scene(1, 1).should_trigger
    assert scheduler._round_debt == 3
    runtime._has_forced_turn_trigger = lambda: False
    for remaining in (2, 1, 0):
        runtime.message_cache.append(_session_message(str(remaining)))
        assert not scheduler._evaluate_scene(1, 1).should_trigger
        assert not scheduler._evaluate_scene(1, 1).should_trigger
        assert scheduler._round_debt == remaining
    assert scheduler.allows_timed_wakeup


@pytest.mark.parametrize(
    "frequency, draw, accepted", [(0.18, 0.0323, True), (0.18, 0.0324, False), (0, 0, False), (1, 0.99, True)]
)
@pytest.mark.asyncio
async def test_wait_timeout_samples_current_frequency_once(
    monkeypatch: pytest.MonkeyPatch, frequency: float, draw: float, accepted: bool,
) -> None:
    engine = make_engine(monkeypatch)
    runtime = engine._runtime
    runtime._internal_turn_queue = asyncio.Queue()
    runtime._has_pending_messages = lambda: False
    runtime._has_pending_wait_tool_call = lambda: runtime._pending_wait_tool_call_id is not None
    runtime._is_reply_frequency_silent = lambda: runtime._get_effective_reply_frequency() == 0
    runtime._enter_running_state = lambda: MaisakaHeartFlowChatting._enter_running_state(runtime)
    runtime._consume_pending_wait_state = lambda: MaisakaHeartFlowChatting._consume_pending_wait_state(runtime)
    runtime._mark_message_turn_unscheduled = Mock()
    runtime._cancel_deferred_message_turn_task = Mock()
    def schedule_wait_timeout(seconds: float, tool_call_id: str):
        return MaisakaHeartFlowChatting._schedule_wait_timeout(runtime, seconds=seconds, tool_call_id=tool_call_id)

    runtime._schedule_wait_timeout = schedule_wait_timeout
    runtime._end_planner_continuation = Mock()
    runtime._update_stage_status = Mock()
    sample = Mock(return_value=draw)
    monkeypatch.setattr("src.maisaka.scenes.group_scheduling.random.random", sample)

    MaisakaHeartFlowChatting._enter_wait_state(runtime, seconds=0, tool_call_id="timer", logical_turn_id="first")
    wait_task = runtime._wait_timeout_task
    assert wait_task is not None
    await wait_task
    timeout = runtime._internal_turn_queue.get_nowait()
    runtime._get_effective_reply_frequency = lambda: frequency
    assert (await engine._prepare_turn_start_context(WaitTimeoutTrigger("older"))).trigger_message is None
    sample.assert_not_called()
    context = await engine._prepare_turn_start_context(timeout)
    assert context.timeout_triggered is accepted
    assert context.trigger_message is (runtime.message_cache[-1] if accepted else None)
    assert runtime._agent_state == (runtime._STATE_RUNNING if accepted else runtime._STATE_STOP)
    assert runtime._internal_turn_queue.empty()
    assert not runtime._has_pending_wait_tool_call()
    completed = runtime._chat_history[-1]
    assert isinstance(completed, ToolResultMessage)
    assert completed.tool_call_id == "timer"
    assert (await engine._prepare_turn_start_context(timeout)).trigger_message is None
    sample.assert_called_once()


@pytest.mark.asyncio
async def test_accepted_message_and_wait_timeout_share_wakeup(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = make_engine(monkeypatch)
    runtime = engine._runtime
    runtime._agent_state = runtime._STATE_WAIT
    runtime._pending_wait_started_at = 10.0
    runtime._message_turn_scheduler.accepted_wait_started_at = runtime._pending_wait_started_at
    runtime._pending_wait_tool_call_id = "timer"
    runtime._internal_turn_queue = asyncio.Queue()
    runtime._internal_turn_queue.put_nowait("message")
    runtime._is_reply_frequency_silent = lambda: False
    runtime._has_pending_messages = lambda: True
    runtime._has_pending_wait_tool_call = lambda: True
    runtime._wait_for_message_quiet_period = AsyncMock()
    runtime._mark_message_turn_unscheduled = Mock()
    runtime._collect_pending_messages = lambda: runtime.message_cache
    runtime._enter_running_state = Mock()
    runtime._update_stage_status = Mock()
    engine._build_wait_completed_message = Mock(return_value=SimpleNamespace(logical_turn_id="first"))
    engine._ingest_messages = AsyncMock()
    draw = Mock()
    monkeypatch.setattr("src.maisaka.scenes.group_scheduling.random.random", draw)

    context = await engine._prepare_turn_start_context(WaitTimeoutTrigger("timer"))
    assert context.trigger_message is runtime.message_cache[-1]
    engine._build_wait_completed_message.assert_called_once_with(has_new_messages=True)
    draw.assert_not_called()


@pytest.mark.asyncio
async def test_round_debt_blocks_silence_and_queued_wait_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = make_engine(monkeypatch)
    runtime = engine._runtime
    scheduler = _group_scheduler(runtime)
    runtime._get_effective_reply_frequency = lambda: 0.0625
    runtime._has_pending_wait_tool_call = lambda: True
    runtime._pending_wait_tool_call_id = "waiting"
    runtime._schedule_message_turn = Mock()
    runtime._internal_turn_queue = asyncio.Queue()
    runtime._is_reply_frequency_silent = lambda: False
    runtime._agent_state = runtime._STATE_WAIT
    scheduler.start_planner_turn("waiting")
    scheduler.record_planner_run()
    scheduler.record_planner_run()
    scheduler.finish_planner_turn()
    assert scheduler._silence_task is None
    runtime._last_message_received_at = 1.0
    runtime._enqueue_message_turn = Mock()
    await scheduler._check_silence(0.01)
    runtime._enqueue_message_turn.assert_not_called()
    context = await engine._prepare_turn_start_context(WaitTimeoutTrigger("waiting"))
    assert context.trigger_message is None
    assert runtime._agent_state == runtime._STATE_WAIT
    assert scheduler._round_debt == 1
    monkeypatch.setattr("src.maisaka.scenes.group_scheduling.filter_external_messages", lambda messages, **kw: messages)
    monkeypatch.setattr("src.maisaka.scenes.group_scheduling.random.random", lambda: 0.99)
    runtime._last_processed_index = 0
    assert not scheduler._evaluate_scene(1, 0.0625).should_trigger
    assert scheduler._round_debt == 1


@pytest.mark.asyncio
async def test_wait_on_final_group_round_closes_tool_call(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = make_engine(monkeypatch)
    runtime = engine._runtime
    cast(_RuntimeOverrides, runtime).scene = SimpleNamespace(is_group=True)
    runtime._get_effective_reply_frequency = lambda: 0.07
    scheduler = _group_scheduler(runtime)
    scheduler.start_planner_turn("waiting")
    for _ in range(7):
        scheduler.record_planner_run()
    runtime._has_pending_wait_tool_call = lambda: True
    runtime._has_pending_messages = lambda: False
    runtime._end_planner_continuation = Mock()
    engine._build_wait_completed_message = Mock()
    state = CycleRuntimeState(response=planner_response(), cycle_end=CycleEnd("tool_pause:wait", "wait"))
    result = await engine._finalize_cycle(
        cycle_detail=cast(CycleDetail, SimpleNamespace(cycle_id=1)), round_index=7, state=state,
    )
    assert result.reason == "max_rounds"
    assert scheduler._round_debt == 6
    assert runtime._chat_history == [engine._build_wait_completed_message.return_value]
    cast(Mock, runtime._enter_stop_state).assert_called_once()




@pytest.mark.asyncio
async def test_interrupted_planner_does_not_consume_round(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = make_engine(monkeypatch)
    scheduler = _group_scheduler(engine._runtime)
    scheduler.start_planner_turn("first")
    state = CycleRuntimeState(response=planner_response(), planner_interrupted=True)
    await engine._finalize_cycle(
        cycle_detail=cast(CycleDetail, SimpleNamespace(cycle_id=1)), round_index=0, state=state,
    )
    assert scheduler.start_planner_turn("first") == 0


@pytest.mark.asyncio
async def test_silence_reuses_context_without_pending_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = make_engine(monkeypatch)
    runtime = engine._runtime
    scheduler = _group_scheduler(runtime)
    scheduler._silence_triggered = True
    runtime._agent_state = "stop"
    runtime._internal_turn_queue = asyncio.Queue()
    runtime._is_reply_frequency_silent = lambda: False
    runtime._has_pending_messages = lambda: False
    runtime._has_pending_wait_tool_call = lambda: False
    runtime._mark_message_turn_unscheduled = Mock()
    runtime._enter_running_state = Mock()
    engine._emit_flow_step = AsyncMock()
    original_cache = list(runtime.message_cache)
    context = await engine._prepare_turn_start_context("message")
    assert context.trigger_message is original_cache[-1]
    assert context.cached_messages == []
    assert runtime.message_cache == original_cache
    assert not scheduler._silence_triggered
    runtime._enter_running_state.assert_called_once()


def test_collect_pending_messages_prunes_consumed_cache_and_window() -> None:
    runtime = MaisakaHeartFlowChatting.__new__(MaisakaHeartFlowChatting)
    total = MAX_RETAINED_MESSAGE_CACHE_SIZE * 15 + 1
    runtime.message_cache = [_session_message(str(i)) for i in range(total)]
    runtime._last_processed_index = 0
    runtime._fixed_message_debouncer = cast(Any, SimpleNamespace(consume=Mock()))
    scheduler = SimpleNamespace(discard_pending_window=Mock())
    runtime._message_turn_scheduler = cast(Any, scheduler)
    runtime.log_prefix = "test"

    batch = runtime._collect_pending_messages()

    assert len(batch) == total
    assert len(runtime.message_cache) == MAX_RETAINED_MESSAGE_CACHE_SIZE
    assert runtime._last_processed_index == MAX_RETAINED_MESSAGE_CACHE_SIZE
    assert runtime.message_cache == batch[-MAX_RETAINED_MESSAGE_CACHE_SIZE:]
    scheduler.discard_pending_window.assert_called_once()


def test_group_scheduler_discards_consumed_pending_window() -> None:
    scheduler = make_scheduler()
    scheduler._pending = cast(Any, SimpleNamespace(message_ids=["stale"]))
    scheduler._last_batch = (["stale"], 1)

    scheduler.discard_pending_window()

    assert scheduler._pending is None
    assert scheduler._last_batch == ([], 0)


def test_collect_pending_messages_releases_old_messages_and_resets_group_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.maisaka.turn_trigger.messages.get_online_bot_accounts", lambda _platform: set())
    runtime = MaisakaHeartFlowChatting.__new__(MaisakaHeartFlowChatting)
    monkeypatch.setattr(MaisakaHeartFlowChatting, "_max_context_size", property(lambda _self: 120))
    runtime._chat_history = []
    runtime.log_prefix = "test"
    runtime._last_processed_index = 0
    runtime._fixed_message_debouncer = cast(Any, SimpleNamespace(consume=Mock()))
    scheduler = GroupTurnScheduler(runtime)
    runtime._message_turn_scheduler = scheduler

    total = MAX_RETAINED_MESSAGE_CACHE_SIZE * 15 + 1
    first_ts = datetime.fromtimestamp(1000.0, timezone.utc)
    first_message = SessionMessage(message_id="0", platform="qq", timestamp=first_ts)
    first_message.received_at = first_ts
    first_message.message_info = MessageInfo(user_info=UserInfo(user_id="user", user_nickname="user"))
    runtime.message_cache = [first_message, *(_session_message(str(i), 1000.0 + i) for i in range(1, total))]
    first_ref = weakref.ref(first_message)
    del first_message

    assert scheduler._take_new_batch() is True
    assert scheduler._pending is not None
    assert len(scheduler._pending.message_ids) == total

    batch = runtime._collect_pending_messages()
    assert len(batch) == total
    assert len(runtime.message_cache) == MAX_RETAINED_MESSAGE_CACHE_SIZE
    assert runtime._last_processed_index == MAX_RETAINED_MESSAGE_CACHE_SIZE
    assert scheduler._pending is None
    assert scheduler._last_batch == ([], 0)

    del batch
    gc.collect()
    assert first_ref() is None

    runtime.message_cache.append(_session_message("after-prune", 5000.0))
    assert scheduler._take_new_batch() is True
