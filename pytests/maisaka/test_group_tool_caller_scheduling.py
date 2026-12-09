"""离线验证 Maisaka 群聊调度选中谁、插件实际收到谁。"""

from datetime import datetime
from functools import partial
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, cast
from unittest.mock import AsyncMock, Mock
import asyncio
import json

import pytest

from src.chat.message_receive.chat_manager import BotChatSession
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.mai_message_data_model import GroupInfo, MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import MessageSequence, TextComponent
from src.config.config import global_config
from src.core.tooling import ToolExecutionContext, ToolExecutionResult, ToolInvocation
from src.llm_models.exceptions import InterruptedStreamOutput, ReqAbortException
from src.llm_models.payload_content.context_item import ContextItemMeta, ContextToolCall, FunctionCallItem
from src.maisaka import reasoning_engine, runtime as runtime_module
from src.maisaka.chat_loop_service import ChatResponse
from src.maisaka.context.messages import LLMContextMessage, ModelOutputContextMessage, SessionBackedMessage
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.maisaka.scenes.group.scheduling import GroupTurnScheduler
from src.maisaka.turn_trigger.gates import WaitTimeoutTrigger
from src.plugin_runtime.component_query import ComponentQueryService

SESSION = "caller-scheduling-test"
PARTIAL_TEXT = "被打断前收到的合成输出"
ToolProbe = Tuple[List[List[str]], List[Dict[str, Any]]]


def group_message(author: str, *, at_bot: bool = False) -> SessionMessage:
    now = datetime.now()
    message = SessionMessage(message_id=f"msg-{author}", timestamp=now, platform="qq", received_at=now)
    message.session_id = SESSION
    message.message_info = MessageInfo(
        user_info=UserInfo(user_id=author, user_nickname=author),
        group_info=GroupInfo(group_id="test-group", group_name="测试群"),
        additional_config={"at_bot": at_bot},
    )
    message.processed_plain_text = f"{author} 的测试消息"
    message.raw_message = MessageSequence([TextComponent(message.processed_plain_text)])
    return message


@pytest.fixture
def group_runtime(monkeypatch: pytest.MonkeyPatch) -> MaisakaHeartFlowChatting:
    session = BotChatSession(
        session_id=SESSION,
        platform="qq",
        account_id="test-bot",
        group_id="test-group",
        group_name="测试群",
    )
    monkeypatch.setattr(runtime_module.chat_manager, "get_session_by_session_id", lambda _: session)
    monkeypatch.setattr(runtime_module.chat_manager, "get_session_name", lambda _: "测试群")
    monkeypatch.setattr(runtime_module.focus_mode_manager, "_reconcile_member", AsyncMock())
    for name in ("ExpressionLearner", "JargonLearner", "JargonMiner"):
        monkeypatch.setattr(runtime_module, name, Mock())
    for name in (
        "_register_tool_providers",
        "_emit_monitor_session_start",
        "_emit_monitor_message_ingested",
        "_ensure_background_tasks_running",
        "_update_stage_status",
    ):
        monkeypatch.setattr(MaisakaHeartFlowChatting, name, Mock())
    monkeypatch.setattr(MaisakaHeartFlowChatting, "_is_focus_mode_active_for_current_chat", lambda self: False)
    monkeypatch.setattr(MaisakaHeartFlowChatting, "_get_effective_reply_frequency", lambda self: 0.5)
    monkeypatch.setattr(global_config.chat.reply_timing, "inevitable_at_reply", True)
    monkeypatch.setattr(global_config.chat.reply_timing, "planner_message_steering", True)
    monkeypatch.setattr(global_config.chat.reply_timing, "message_debounce_mode", "off")
    monkeypatch.setattr(reasoning_engine, "resolve_enable_visual_planner", lambda: True)
    monkeypatch.setattr(reasoning_engine, "emit_planner_snapshot", AsyncMock())

    runtime = MaisakaHeartFlowChatting(SESSION)
    runtime._running = True
    engine = runtime._reasoning_engine
    for name in (
        "_build_planner_injected_user_messages",
        "_refresh_jargon_reference_message",
        "_emit_flow_step",
        "_emit_planner_progress",
        "_record_tool_execution_effects",
        "_post_process_chat_history_after_cycle",
        "_refresh_visual_placeholders_for_cycle",
    ):
        monkeypatch.setattr(engine, name, AsyncMock(return_value=None))
    return runtime


@pytest.fixture
def tool_probe(group_runtime: MaisakaHeartFlowChatting, monkeypatch: pytest.MonkeyPatch) -> ToolProbe:
    """替换模型请求和插件进程，记录请求看到的原始消息和插件参数。"""
    request_messages: List[List[str]] = []
    payloads: List[Dict[str, Any]] = []
    runtime = group_runtime

    async def chat_loop_step(
        history: List[LLMContextMessage],
        *,
        logical_turn_id: str,
        preselected_history: Optional[Tuple[List[LLMContextMessage], str]] = None,
        tool_arguments: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> ChatResponse:
        selected = history if preselected_history is None else preselected_history[0]
        messages: List[str] = []
        for item in selected:
            if isinstance(item, SessionBackedMessage):
                assert item.message_id is not None
                messages.append(item.message_id)
            elif isinstance(item, ModelOutputContextMessage) and PARTIAL_TEXT in item.content:
                messages.append(PARTIAL_TEXT)
        request_messages.append(messages)
        tool_call = FunctionCallItem(
            meta=ContextItemMeta.create(logical_turn_id=logical_turn_id),
            tool_call=ContextToolCall(
                call_id=f"call-probe-{len(request_messages)}",
                func_name="caller_probe",
                args_json=json.dumps(tool_arguments or {}).encode(),
            ),
        )
        return ChatResponse((tool_call,), [], len(selected), 1, 0, 0, 0, 0)

    async def invoke(invocation: ToolInvocation, context: ToolExecutionContext) -> ToolExecutionResult:
        payloads.append(ComponentQueryService._build_tool_invocation_payload(invocation, context))
        stop = not invocation.arguments.get("continue_test")
        if stop:
            runtime._running = False
        return ToolExecutionResult(invocation.tool_name, success=True, content="OK", stop_after_execution=stop)

    monkeypatch.setattr(runtime._chat_loop_service, "chat_loop_step", chat_loop_step)
    monkeypatch.setattr(runtime._tool_registry, "invoke", invoke)
    return request_messages, payloads


@pytest.mark.asyncio
@pytest.mark.parametrize("extra_mention", [False, True], ids=["one-mention", "mention-after-queue"])
async def test_forced_group_turn_keeps_mention_author(
    group_runtime: MaisakaHeartFlowChatting, tool_probe: ToolProbe, monkeypatch: pytest.MonkeyPatch, extra_mention: bool
) -> None:
    runtime = group_runtime
    scheduler = runtime._message_turn_scheduler
    quiet = asyncio.Event()
    monkeypatch.setattr(runtime, "_get_message_quiet_period_remaining_seconds", lambda: 0.0 if quiet.is_set() else 1.0)
    # 普通发言的概率门控不放行，证明本轮由 A 的 @ 放行。
    monkeypatch.setattr(scheduler, "_sample_view", Mock(return_value=(0.25, False)))
    await runtime.register_message(group_message("A", at_bot=True))
    await runtime.register_message(group_message("B"))
    assert runtime._internal_turn_queue.empty()
    quiet.set()
    runtime._schedule_message_turn()
    assert runtime._internal_turn_queue.qsize() == 1
    expected_messages = ["msg-A", "msg-B"]
    if extra_mention:
        await runtime.register_message(group_message("C", at_bot=True))
        expected_messages.append("msg-C")

    await asyncio.wait_for(runtime._reasoning_engine.run_loop(), timeout=5)
    request_messages, payloads = tool_probe
    assert request_messages == [expected_messages]
    assert [payload.get("user_id") for payload in payloads] == ["A"]


@pytest.mark.asyncio
@pytest.mark.parametrize("later_round", [False, True], ids=["first-round", "second-round-with-late-message"])
async def test_group_retry_keeps_first_interrupt_author(
    group_runtime: MaisakaHeartFlowChatting, tool_probe: ToolProbe, monkeypatch: pytest.MonkeyPatch, later_round: bool
) -> None:
    runtime = group_runtime
    service = runtime._chat_loop_service
    reply_to_tool = cast(Callable[..., Awaitable[ChatResponse]], service.chat_loop_step)
    engine = runtime._reasoning_engine
    finalize_cycle = engine._finalize_cycle
    request_messages, payloads = tool_probe
    waiting_for_model = asyncio.Event()
    retry_waiting_for_quiet = asyncio.Event()
    quiet = asyncio.Event()

    async def interruptible_model(*args: Any, **kwargs: Any) -> ChatResponse:
        if later_round and not request_messages:
            return await reply_to_tool(*args, tool_arguments={"continue_test": True}, **kwargs)
        if not waiting_for_model.is_set():
            waiting_for_model.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError as exc:
                partial = InterruptedStreamOutput(reasoning="", content=PARTIAL_TEXT, tool_calls=[])
                raise ReqAbortException("合成请求被打断", partial_output=partial) from exc
        return await reply_to_tool(*args, **kwargs)

    async def finalize_with_new_message(**kwargs: Any) -> reasoning_engine.CycleEnd:
        if later_round and kwargs["state"].planner_interrupted:
            await runtime.register_message(group_message("D"))
        return await finalize_cycle(**kwargs)

    def remaining_quiet_time() -> float:
        if waiting_for_model.is_set() and not quiet.is_set():
            retry_waiting_for_quiet.set()
            return 1.0
        return 0.0

    monkeypatch.setattr(service, "chat_loop_step", interruptible_model)
    monkeypatch.setattr(engine, "_finalize_cycle", finalize_with_new_message)
    monkeypatch.setattr(runtime, "_get_message_quiet_period_remaining_seconds", remaining_quiet_time)
    await runtime.register_message(group_message("A", at_bot=True))

    async def send_messages_during_request() -> None:
        await waiting_for_model.wait()
        await runtime.register_message(group_message("B"))
        await retry_waiting_for_quiet.wait()
        await runtime.register_message(group_message("C"))
        quiet.set()
        runtime._fixed_message_debouncer.changed.set()

    async with asyncio.timeout(5):
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(runtime._reasoning_engine.run_loop())
            tasks.create_task(send_messages_during_request())

    retry_context = ["msg-A", PARTIAL_TEXT, "msg-B", "msg-C"]
    if later_round:
        assert request_messages == [["msg-A"], [*retry_context, "msg-D"]]
        assert [payload.get("user_id") for payload in payloads] == ["A", "B"]
    else:
        assert request_messages == [retry_context]
        assert [payload.get("user_id") for payload in payloads] == ["B"]


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_user_id", [None, "explicit-target"])
async def test_plain_group_message_keeps_tool_argument_priority(
    group_runtime: MaisakaHeartFlowChatting,
    tool_probe: ToolProbe,
    monkeypatch: pytest.MonkeyPatch,
    explicit_user_id: str | None,
) -> None:
    runtime = group_runtime
    monkeypatch.setattr(runtime._message_turn_scheduler, "_sample_view", Mock(return_value=(0.25, True)))
    if explicit_user_id is not None:
        model = cast(Callable[..., Awaitable[ChatResponse]], runtime._chat_loop_service.chat_loop_step)
        monkeypatch.setattr(
            runtime._chat_loop_service,
            "chat_loop_step",
            partial(model, tool_arguments={"user_id": explicit_user_id}),
        )

    await runtime.register_message(group_message("A"))
    await asyncio.wait_for(runtime._reasoning_engine.run_loop(), timeout=5)
    request_messages, payloads = tool_probe
    assert request_messages == [["msg-A"]]
    assert [payload.get("user_id") for payload in payloads] == [explicit_user_id or "A"]


@pytest.mark.asyncio
async def test_proactive_group_turn_does_not_use_historical_author(
    group_runtime: MaisakaHeartFlowChatting, tool_probe: ToolProbe
) -> None:
    runtime = group_runtime
    old_message = group_message("A")
    runtime.message_cache.append(old_message)
    runtime._last_processed_index = 1
    await runtime._reasoning_engine._ingest_messages([old_message])
    runtime._arm_forced_turn_state(message_id="scheduled-task", reason="主动任务")
    runtime._queue_proactive_turn(runtime._build_proactive_trigger_message("scheduled-task"))

    await asyncio.wait_for(runtime._reasoning_engine.run_loop(), timeout=5)
    request_messages, payloads = tool_probe
    assert request_messages == [["msg-A"]]
    assert len(payloads) == 1
    assert "user_id" not in payloads[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("wakeup", ["silence", "proactive"])
async def test_non_message_wakeup_can_ingest_messages_without_attributing_them(
    group_runtime: MaisakaHeartFlowChatting, tool_probe: ToolProbe, monkeypatch: pytest.MonkeyPatch, wakeup: str
) -> None:
    runtime = group_runtime
    scheduler = runtime._message_turn_scheduler
    assert isinstance(scheduler, GroupTurnScheduler)
    monkeypatch.setattr(scheduler, "_sample_view", Mock(side_effect=[(0.25, False), (0.25, True)]))
    await runtime.register_message(group_message("B"))
    assert runtime._internal_turn_queue.empty()
    if wakeup == "silence":
        await scheduler._check_silence(0)
    else:
        runtime._arm_forced_turn_state(message_id="task-id", reason="主动任务")
        runtime._queue_proactive_turn(runtime._build_proactive_trigger_message("task-id"))

    await asyncio.wait_for(runtime._reasoning_engine.run_loop(), timeout=5)
    request_messages, payloads = tool_probe
    assert request_messages == [["msg-B"]]
    assert len(payloads) == 1
    assert "user_id" not in payloads[0]


@pytest.mark.asyncio
async def test_group_message_and_wait_timeout_keep_message_author(
    group_runtime: MaisakaHeartFlowChatting, tool_probe: ToolProbe
) -> None:
    runtime = group_runtime
    runtime._enter_wait_state(tool_call_id="wait-call", logical_turn_id="prior-turn")
    runtime._internal_turn_queue.put_nowait(WaitTimeoutTrigger("wait-call"))
    await runtime.register_message(group_message("A", at_bot=True))

    await asyncio.wait_for(runtime._reasoning_engine.run_loop(), timeout=5)
    request_messages, payloads = tool_probe
    assert request_messages == [["msg-A"]]
    assert [payload.get("user_id") for payload in payloads] == ["A"]


@pytest.mark.asyncio
async def test_pending_messages_before_request_keep_first_arrival(
    group_runtime: MaisakaHeartFlowChatting, tool_probe: ToolProbe, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = group_runtime
    engine = runtime._reasoning_engine

    async def prepare_once(**kwargs: Any) -> None:
        if len(runtime.message_cache) == 1:
            await runtime.register_message(group_message("B"))
            await runtime.register_message(group_message("C"))

    monkeypatch.setattr(engine, "_build_planner_injected_user_messages", prepare_once)
    await runtime.register_message(group_message("A", at_bot=True))

    await asyncio.wait_for(engine.run_loop(), timeout=5)
    request_messages, payloads = tool_probe
    assert request_messages == [["msg-A", "msg-B", "msg-C"]]
    assert [payload.get("user_id") for payload in payloads] == ["B"]


@pytest.mark.asyncio
@pytest.mark.parametrize("arrival", ["mention-during-tool", "ordinary-after-mention-turn", "proactive-during-tool"])
async def test_group_turn_consumes_mentions_received_during_tools(
    group_runtime: MaisakaHeartFlowChatting, tool_probe: ToolProbe, monkeypatch: pytest.MonkeyPatch, arrival: str
) -> None:
    runtime = group_runtime
    after_turn = arrival == "ordinary-after-mention-turn"
    request_messages, payloads = tool_probe
    tool = cast(Callable[..., Awaitable[ToolExecutionResult]], runtime._tool_registry.invoke)
    model = cast(Callable[..., Awaitable[ChatResponse]], runtime._chat_loop_service.chat_loop_step)
    scheduler = runtime._message_turn_scheduler
    finish_turn = scheduler.finish_planner_turn
    first_turn_finished = asyncio.Event()

    async def model_with_continuation(*args: Any, **kwargs: Any) -> ChatResponse:
        if not payloads:
            return await model(*args, tool_arguments={"continue_test": True}, **kwargs)
        return await model(*args, **kwargs)

    async def tool_with_new_messages(invocation: ToolInvocation, context: ToolExecutionContext) -> ToolExecutionResult:
        result = await tool(invocation, context)
        if len(payloads) == 1:
            await runtime.register_message(group_message("A", at_bot=True))
            if arrival == "proactive-during-tool":
                runtime.enqueue_internal_task(source_kind="test_task", text="合成后台任务", reason="测试主动触发")
            await runtime.register_message(group_message("B"))
        elif len(payloads) == 2 and after_turn:
            runtime._running = True
        return result

    def notify_turn_finished() -> None:
        finish_turn()
        first_turn_finished.set()

    async def send_ordinary_message() -> None:
        await first_turn_finished.wait()
        await runtime.register_message(group_message("E"))

    sample_view = Mock(return_value=(0.25, True))
    monkeypatch.setattr(global_config.chat.reply_timing, "planner_message_steering", False)
    monkeypatch.setattr(scheduler, "_sample_view", sample_view)
    monkeypatch.setattr(scheduler, "finish_planner_turn", notify_turn_finished)
    monkeypatch.setattr(runtime._chat_loop_service, "chat_loop_step", model_with_continuation)
    monkeypatch.setattr(runtime._tool_registry, "invoke", tool_with_new_messages)
    await runtime.register_message(group_message("seed", at_bot=True))

    async with asyncio.timeout(5):
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(runtime._reasoning_engine.run_loop())
            if after_turn:
                tasks.create_task(send_ordinary_message())

    first_turn_context = [["msg-seed"], ["msg-seed", "msg-A", "msg-B"]]
    if after_turn:
        assert request_messages == [*first_turn_context, ["msg-seed", "msg-A", "msg-B", "msg-E"]]
        assert payloads[-1].get("user_id") == "E"
        sample_view.assert_called_once_with(0.5)
    else:
        assert request_messages == first_turn_context
        assert [payload.get("user_id") for payload in payloads] == ["seed", "A"]
