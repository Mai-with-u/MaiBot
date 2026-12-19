from datetime import datetime
from types import SimpleNamespace
from typing import Any, Callable, Protocol, cast
from unittest.mock import AsyncMock, Mock

import asyncio
import time

import pytest

from src.chat.heart_flow.heartFC_utils import CycleDetail
from src.chat.message_receive.message import SessionMessage
from src.maisaka.context.messages import ToolResultMessage
from src.maisaka.reasoning_engine import CycleEnd, CycleRuntimeState, MaisakaReasoningEngine
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.maisaka.scenes.group_scheduling import GroupTurnScheduler
from src.maisaka.scenes.private_scene import PrivateTurnScheduler


class _CooldownStub(Protocol):
    _clear_focus_cooldown_wakeup_scheduled: Callable[[], None]


def _build_runtime_stub() -> MaisakaHeartFlowChatting:
    runtime = object.__new__(MaisakaHeartFlowChatting)
    runtime._message_turn_scheduler = PrivateTurnScheduler(runtime)
    runtime.message_cache = []
    runtime._last_processed_index = 0
    runtime._agent_state = runtime._STATE_RUNNING
    runtime._pending_wait_tool_call_id = None
    runtime._pending_wait_logical_turn_id = None
    runtime._pending_wait_started_at = None
    runtime._pending_wait_seconds = None
    runtime._wait_timeout_task = None
    runtime._proactive_trigger_message = None
    runtime._internal_turn_queue = asyncio.Queue()
    runtime._mark_message_turn_unscheduled = lambda: None
    runtime._cancel_deferred_message_turn_task = lambda: None
    return runtime


def test_wait_pause_resume_completes_original_logical_turn() -> None:
    runtime = _build_runtime_stub()
    runtime._enter_wait_state(
        seconds=None,
        tool_call_id="wait-call-1",
        logical_turn_id="turn-wait-1",
    )
    runtime._pending_wait_started_at = time.time() - 1

    assert runtime._get_pending_wait_tool_call_ids() == {"wait-call-1"}
    runtime._enter_running_state()
    engine = object.__new__(MaisakaReasoningEngine)
    engine._runtime = runtime
    completed = engine._build_wait_completed_message(has_new_messages=True)

    assert isinstance(completed, ToolResultMessage)
    assert completed.tool_call_id == "wait-call-1"
    assert completed.logical_turn_id == "turn-wait-1"
    assert completed.timestamp <= datetime.now()
    assert runtime._get_pending_wait_tool_call_ids() == set()


def test_wait_requires_registered_call_and_turn() -> None:
    runtime = _build_runtime_stub()
    with pytest.raises(ValueError, match="tool_call_id 和 logical_turn_id"):
        runtime._enter_wait_state(tool_call_id="wait-call-1", logical_turn_id=None)
    with pytest.raises(RuntimeError, match="不存在可补齐"):
        runtime._consume_pending_wait_state()


@pytest.mark.asyncio
async def test_timed_wait_wakes_thinking_without_new_messages() -> None:
    runtime = _build_runtime_stub()
    runtime._running = True
    runtime.log_prefix = "test"
    runtime._enter_wait_state(tool_call_id="wait-call", logical_turn_id="turn-wait")

    await runtime._schedule_wait_timeout(seconds=0, tool_call_id="wait-call")

    runtime._is_reply_frequency_silent = lambda: False
    runtime._chat_history = []
    runtime.message_cache = [cast(SessionMessage, object())]
    runtime._last_processed_index = 1
    engine = object.__new__(MaisakaReasoningEngine)
    engine._runtime = runtime
    context = await engine._prepare_turn_start_context(runtime._internal_turn_queue.get_nowait())
    assert context.timeout_triggered
    assert runtime._agent_state == runtime._STATE_RUNNING
    completed = runtime._chat_history[-1]
    assert isinstance(completed, ToolResultMessage)
    assert completed.tool_call_id == "wait-call"
    assert completed.logical_turn_id == "turn-wait"


def test_proactive_switch_trigger_wakes_waiting_runtime() -> None:
    runtime = _build_runtime_stub()
    runtime._agent_state = runtime._STATE_WAIT
    trigger = object()

    runtime._queue_proactive_turn(trigger)  # type: ignore[arg-type]

    assert runtime._agent_state == runtime._STATE_RUNNING
    assert runtime._consume_proactive_trigger_message() is trigger
    assert runtime._internal_turn_queue.get_nowait() == "proactive"


@pytest.mark.asyncio
async def test_queued_proactive_turn_resumes_wait_entered_after_enqueue() -> None:
    runtime = _build_runtime_stub()
    trigger = object()
    # 主动任务先排队，当前 Planner 随后调用 wait，再消费已排队的主动任务。
    runtime._queue_proactive_turn(trigger)  # type: ignore[arg-type]
    runtime._enter_wait_state(tool_call_id="wait-call", logical_turn_id="turn-wait")
    runtime._is_reply_frequency_silent = lambda: False
    runtime._has_pending_messages = lambda: False
    cast(_CooldownStub, runtime)._clear_focus_cooldown_wakeup_scheduled = lambda: None
    runtime.restore_proactive_user_context = AsyncMock()
    runtime._chat_history = []
    engine = object.__new__(MaisakaReasoningEngine)
    engine._runtime = runtime
    engine._emit_flow_step = AsyncMock()

    context = await engine._prepare_turn_start_context(runtime._internal_turn_queue.get_nowait())

    assert context.trigger_message is trigger
    assert context.logical_turn_id == "turn-wait"
    resumed = runtime._chat_history[0]
    assert isinstance(resumed, ToolResultMessage)
    assert resumed.tool_call_id == "wait-call"
    assert runtime._get_pending_wait_tool_call_ids() == set()
    assert runtime._agent_state == runtime._STATE_RUNNING


@pytest.mark.asyncio
async def test_stop_runtime_awaits_loop_before_cancelling_learning_and_subagents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    runtime = object.__new__(MaisakaHeartFlowChatting)
    runtime.session_id = "stop-order"
    runtime._running = True
    runtime.stop_pending = False
    runtime._message_turn_scheduler = SimpleNamespace(close=Mock())  # type: ignore[assignment]
    runtime._fixed_message_debouncer = SimpleNamespace(consume=Mock())  # type: ignore[assignment]
    runtime._mark_message_turn_unscheduled = lambda: None  # type: ignore[method-assign]
    runtime._cancel_deferred_message_turn_task = lambda: None  # type: ignore[method-assign]
    runtime._cancel_wait_timeout_task = lambda: None  # type: ignore[method-assign]
    runtime._internal_turn_queue = asyncio.Queue()
    runtime._tool_registry = SimpleNamespace(close=AsyncMock())  # type: ignore[assignment]

    async def fake_loop() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            events.append("loop_cancelled_cleanup")
            raise

    runtime._internal_loop_task = asyncio.create_task(fake_loop())
    await asyncio.sleep(0)

    async def fake_cancel_learning() -> None:
        events.append("cancel_learning")

    async def fake_stop_subagents() -> None:
        events.append("stop_subagents")

    runtime._cancel_trimmed_history_learning_task = fake_cancel_learning  # type: ignore[method-assign]
    runtime._stop_background_subagents = fake_stop_subagents  # type: ignore[method-assign]
    runtime.log_prefix = "[stop-order]"
    monkeypatch.setattr("src.maisaka.runtime.focus_mode_manager.detach", AsyncMock())
    monkeypatch.setattr("src.maisaka.runtime.remove_stage_status", Mock())

    await runtime._stop_runtime()

    assert events == ["loop_cancelled_cleanup", "cancel_learning", "stop_subagents"]
    assert runtime._internal_loop_task is None
    assert not runtime.stop_pending


@pytest.mark.asyncio
async def test_finalize_cycle_and_learning_skip_when_cancelled_or_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _build_runtime_stub()
    runtime._running = False
    runtime.session_id = "stopped-session"
    runtime.log_prefix = "[stopped]"
    runtime._monitor_run_id = "run-stopped"
    runtime._max_internal_rounds = 5
    runtime._chat_history = []
    monkeypatch.setattr(MaisakaHeartFlowChatting, "_max_context_size", property(lambda _self: 10))
    monkeypatch.setattr(MaisakaHeartFlowChatting, "_max_context_tokens", property(lambda _self: None))
    runtime._chat_loop_service = SimpleNamespace(planner_request_snapshot=None, last_planner_prompt_tokens=0)  # type: ignore[assignment]
    runtime._get_pending_wait_tool_call_ids = set  # type: ignore[method-assign]
    runtime._trigger_trimmed_history_learning = AsyncMock()  # type: ignore[method-assign]
    runtime._schedule_message_turn = lambda: pytest.fail("stopped runtime must not schedule turns")  # type: ignore[method-assign]
    runtime._log_cycle_completed = Mock()  # type: ignore[method-assign]

    progress_events: list[str] = []

    async def collect_progress(payload: dict[str, Any]) -> None:
        progress_events.append(payload["status"])

    await MaisakaHeartFlowChatting._trigger_trimmed_history_learning(
        runtime,
        [cast(Any, object())],
        on_progress=collect_progress,
    )
    assert progress_events == ["skipped"]

    engine = object.__new__(MaisakaReasoningEngine)
    engine._runtime = runtime
    end_cycle_mock = AsyncMock(return_value=CycleDetail(cycle_id=1))
    engine._end_cycle = end_cycle_mock  # type: ignore[method-assign]
    runtime._prepare_tool_prompt_records = Mock(return_value=[])  # type: ignore[method-assign]
    runtime._render_context_usage_panel = Mock()  # type: ignore[method-assign]
    runtime._message_turn_scheduler = SimpleNamespace(record_planner_run=Mock())  # type: ignore[assignment]

    state = CycleRuntimeState(cycle_end=CycleEnd("cancelled", "cancelled"))
    await engine._finalize_cycle(cycle_detail=CycleDetail(cycle_id=1), round_index=0, state=state)
    end_cycle_mock.assert_awaited_once()
    assert end_cycle_mock.await_args is not None
    assert end_cycle_mock.await_args.kwargs["enable_compaction"] is False
    assert end_cycle_mock.await_args.kwargs["enable_learning"] is False


@pytest.mark.asyncio
async def test_deferred_message_turn_finally_does_not_clear_newer_task() -> None:
    runtime = _build_runtime_stub()
    runtime._running = True
    runtime._schedule_message_turn = Mock()  # type: ignore[method-assign]
    newer_task = asyncio.create_task(asyncio.sleep(10))
    old_task = asyncio.create_task(runtime._schedule_deferred_message_turn(10))
    await asyncio.sleep(0)
    runtime._deferred_message_turn_task = newer_task
    old_task.cancel()
    await old_task
    assert runtime._deferred_message_turn_task is newer_task
    newer_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await newer_task


@pytest.mark.asyncio
async def test_trimmed_history_learning_cancellation_does_not_overwrite_with_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _build_runtime_stub()
    runtime.session_id = "learn-cancel"
    runtime.log_prefix = "[learn]"
    runtime._queued_trimmed_learning_progress = None
    monkeypatch.setattr(MaisakaHeartFlowChatting, "_enable_expression_learning", property(lambda _self: True))
    monkeypatch.setattr(MaisakaHeartFlowChatting, "_enable_jargon_learning", property(lambda _self: False))

    async def blocking_learn(*_args: Any, **_kwargs: Any) -> bool:
        await asyncio.sleep(10)
        return False

    runtime._expression_learner = cast(
        Any,
        SimpleNamespace(
            pending_messages=SimpleNamespace(__len__=lambda _self: 1, dropped_count=0, clear=Mock()),
            min_messages_for_extraction=1,
            learning_status="completed",
            learning_detail="ok",
            learn_from_context_messages=blocking_learn,
        ),
    )
    runtime._jargon_learner = cast(
        Any,
        SimpleNamespace(
            pending_messages=SimpleNamespace(__len__=lambda _self: 0, clear=Mock()),
        ),
    )
    runtime._min_extraction_interval = 0
    runtime._last_expression_extraction_time = 0.0
    statuses: list[str] = []

    async def on_progress(payload: dict[str, Any]) -> None:
        statuses.append(payload["status"])

    task = asyncio.create_task(
        runtime._run_trimmed_history_learning(
            [cast(Any, object())],
            enable_expression_learning=True,
            enable_jargon_learning=False,
            enable_high_frequency_learning=False,
            on_progress=on_progress,
        )
    )
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert statuses[-1] == "cancelled"
    assert statuses.count("running") == 1


def test_group_scheduler_trigger_skips_arming_silence_timer(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = SimpleNamespace(
        _has_forced_turn_trigger=lambda: False,
        _fixed_message_debouncer=SimpleNamespace(consume=Mock()),
    )
    scheduler = GroupTurnScheduler(cast(MaisakaHeartFlowChatting, runtime))
    scheduler._round_debt = 0
    scheduler._take_new_batch = lambda: True  # type: ignore[method-assign]
    arm_mock = Mock()
    scheduler._arm_silence_check = arm_mock  # type: ignore[method-assign]
    monkeypatch.setattr(scheduler, "_sample_view", lambda _freq: (0.5, True))

    result = scheduler._evaluate_scene(1, 0.5)
    assert result.decision == "trigger"
    arm_mock.assert_not_called()

    monkeypatch.setattr(scheduler, "_sample_view", lambda _freq: (0.5, False))
    wait_result = scheduler._evaluate_scene(1, 0.5)
    assert wait_result.decision == "wait"
    arm_mock.assert_called_once()
