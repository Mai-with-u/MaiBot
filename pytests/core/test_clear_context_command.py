"""`/clear` 上下文清理命令在异常退出后的端到端回归测试。"""

from datetime import datetime
from types import SimpleNamespace
from typing import Any, List, cast
from unittest.mock import AsyncMock, Mock

import asyncio

import pytest

from src.chat.heart_flow.heartflow_manager import HeartflowManager
from src.chat.message_receive import bot as bot_module
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
from src.maisaka.context.clear_context import CLEAR_CONTEXT_MARKER_KEY
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.services import send_service


def _build_clear_message(*, session_id: str = "qq-group-1", command_text: str = "/clear") -> SessionMessage:
    message = SessionMessage(message_id="msg-clear-1", timestamp=datetime.now(), platform="qq")
    message.session_id = session_id
    message.processed_plain_text = command_text
    message.message_info = MessageInfo(user_info=UserInfo("user-1", "测试用户"))
    return message


def _build_crashed_runtime(
    monkeypatch: pytest.MonkeyPatch,
    *,
    session_id: str,
    loop_task: asyncio.Task[None],
) -> MaisakaHeartFlowChatting:
    runtime = object.__new__(MaisakaHeartFlowChatting)
    runtime.session_id = session_id
    runtime.log_prefix = "[test-clear]"
    runtime._running = True
    runtime.stop_pending = False
    runtime._message_ingest_lock = asyncio.Lock()
    runtime._message_turn_scheduler = cast(Any, SimpleNamespace(close=Mock()))
    runtime._internal_loop_task = loop_task
    runtime._fixed_message_debouncer = cast(Any, SimpleNamespace(consume=Mock()))
    runtime._mark_message_turn_unscheduled = Mock()  # type: ignore[method-assign]
    runtime._cancel_deferred_message_turn_task = Mock()  # type: ignore[method-assign]
    runtime._cancel_wait_timeout_task = Mock()  # type: ignore[method-assign]
    runtime._cancel_trimmed_history_learning_task = AsyncMock()  # type: ignore[method-assign]
    runtime._stop_background_subagents = AsyncMock()  # type: ignore[method-assign]
    runtime._internal_turn_queue = asyncio.Queue()
    runtime._tool_registry = cast(Any, SimpleNamespace(close=AsyncMock()))

    monkeypatch.setattr("src.maisaka.runtime.focus_mode_manager.detach", AsyncMock())
    monkeypatch.setattr("src.maisaka.runtime.remove_stage_status", Mock())
    return runtime


@pytest.mark.asyncio
async def test_clear_context_after_crashed_planner_loop_evicts_runtime_resets_planner_and_replies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = "qq-group-crash-2686"

    async def crashed_loop() -> None:
        raise RuntimeError("HTTP 400")

    failed_task = asyncio.create_task(crashed_loop())
    await asyncio.sleep(0)

    manager = HeartflowManager(idle_sweep_interval_seconds=3600)
    runtime = _build_crashed_runtime(monkeypatch, session_id=session_id, loop_task=failed_task)
    manager.heartflow_chat_list[session_id] = runtime
    manager._chat_last_active_at[session_id] = 100.0

    monkeypatch.setattr("src.chat.heart_flow.heartflow_manager.focus_mode_manager.clear_context", AsyncMock())
    monkeypatch.setattr("src.chat.heart_flow.heartflow_manager.tool_result_store.clear_session", Mock())
    monkeypatch.setattr("src.chat.heart_flow.heartflow_manager.replyer_manager.evict", Mock())
    monkeypatch.setattr("src.chat.heart_flow.heartflow_manager.chat_manager.evict_last_message", Mock())

    reset_planner_mock = AsyncMock()
    monkeypatch.setattr("src.agent.planner_state.reset_planner_session", reset_planner_mock)

    stored_messages: List[SessionMessage] = []

    async def fake_store_inbound(msg: SessionMessage) -> None:
        stored_messages.append(msg)

    send_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(bot_module, "heartflow_manager", manager)
    monkeypatch.setattr(bot_module, "has_command_permission", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(bot_module, "store_inbound_message", fake_store_inbound)
    monkeypatch.setattr(send_service, "text_to_stream", send_mock)

    handler = object.__new__(bot_module.ChatBot)
    message = _build_clear_message(session_id=session_id, command_text="/clear")

    handled = await handler._execute_clear_context_command(
        message,
        command_text="/clear",
        message_is_local_operator=False,
    )

    assert handled is True
    assert len(stored_messages) == 1
    assert stored_messages[0].is_command is True
    assert stored_messages[0].message_info.additional_config.get(CLEAR_CONTEXT_MARKER_KEY) is True
    assert session_id not in manager.heartflow_chat_list
    assert runtime.stop_pending is False
    assert runtime._internal_loop_task is None
    reset_planner_mock.assert_awaited_once_with(session_id)
    send_mock.assert_awaited_once_with("我暂时失忆了", session_id, storage_message=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_local_operator", "command_text", "expected_target_session_id", "expected_notice"),
    [
        (False, "/clear", "qq-group-1", "清空上下文失败，请查看日志。"),
        (True, "/clear 测试群", "target-session-1", "清空“测试群”的 Maisaka 历史上下文失败，请查看日志。"),
    ],
)
async def test_clear_context_notifies_and_reraises_on_cleanup_failure(
    monkeypatch: pytest.MonkeyPatch,
    is_local_operator: bool,
    command_text: str,
    expected_target_session_id: str,
    expected_notice: str,
) -> None:
    clear_mock = AsyncMock(side_effect=RuntimeError("cleanup boom"))
    send_mock = AsyncMock(return_value=True)
    store_mock = AsyncMock()

    monkeypatch.setattr(bot_module.heartflow_manager, "clear_chat_history_context", clear_mock)
    monkeypatch.setattr(
        bot_module.chat_manager,
        "get_named_session_options",
        lambda **_kwargs: {"测试群": "target-session-1"},
    )
    monkeypatch.setattr(bot_module, "has_command_permission", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(bot_module, "store_inbound_message", store_mock)
    monkeypatch.setattr(send_service, "text_to_stream", send_mock)

    handler = object.__new__(bot_module.ChatBot)
    caller_session_id = "console-session" if is_local_operator else "qq-group-1"
    message = _build_clear_message(session_id=caller_session_id, command_text=command_text)

    with pytest.raises(RuntimeError, match="cleanup boom"):
        await handler._execute_clear_context_command(
            message,
            command_text=command_text,
            message_is_local_operator=is_local_operator,
        )

    store_mock.assert_awaited_once()
    clear_mock.assert_awaited_once_with(expected_target_session_id)
    send_mock.assert_awaited_once_with(expected_notice, caller_session_id, storage_message=False)
