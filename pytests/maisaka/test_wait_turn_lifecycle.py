from datetime import datetime
from typing import Callable, Protocol, cast
from unittest.mock import AsyncMock

import asyncio
import time

import pytest

from src.chat.message_receive.message import SessionMessage
from src.maisaka.context.messages import ToolResultMessage
from src.maisaka.reasoning_engine import MaisakaReasoningEngine
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.maisaka.scenes.private.scheduling import PrivateTurnScheduler


class _CooldownStub(Protocol):
    _clear_focus_cooldown_wakeup_scheduled: Callable[[], None]


def _build_runtime_stub() -> MaisakaHeartFlowChatting:
    runtime = object.__new__(MaisakaHeartFlowChatting)
    runtime._message_turn_scheduler = PrivateTurnScheduler(runtime)
    runtime.message_cache = []
    runtime._last_processed_index = 0
    runtime._agent_state = runtime._STATE_RUNNING
    runtime._forced_turn_enabled = False
    runtime._pending_wait_tool_call_id = None
    runtime._pending_wait_logical_turn_id = None
    runtime._pending_wait_started_at = None
    runtime._pending_wait_seconds = None
    runtime._wait_timeout_task = None
    runtime._proactive_trigger_message = None
    runtime._proactive_logical_turn_id = None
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


def test_proactive_switch_trigger_carries_source_logical_turn() -> None:
    runtime = _build_runtime_stub()
    runtime._agent_state = runtime._STATE_WAIT
    trigger = object()

    runtime._queue_proactive_turn(trigger, logical_turn_id="turn-switch-1")  # type: ignore[arg-type]

    assert runtime._agent_state == runtime._STATE_RUNNING
    assert runtime._consume_proactive_trigger_message() is trigger
    assert runtime._consume_proactive_logical_turn_id() == "turn-switch-1"
    assert runtime._internal_turn_queue.get_nowait() == "proactive"


@pytest.mark.asyncio
async def test_queued_proactive_turn_resumes_wait_entered_after_enqueue() -> None:
    runtime = _build_runtime_stub()
    trigger = object()
    # 主动任务先排队，当前 Planner 随后调用 wait，再消费已排队的主动任务。
    runtime._queue_proactive_turn(trigger, logical_turn_id="turn-proactive")  # type: ignore[arg-type]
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
