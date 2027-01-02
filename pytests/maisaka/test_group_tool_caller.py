"""验证 Maisaka 群聊工具调用者锚点传递与隔离边界。"""

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple, cast
from unittest.mock import AsyncMock, Mock
import asyncio
import json

import pytest

from src.chat.message_receive.message import SessionMessage
from src.common.data_models.mai_message_data_model import GroupInfo, MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import MessageSequence, TextComponent
from src.core.tooling import ToolExecutionContext, ToolExecutionResult, ToolInvocation, ToolSpec
from src.llm_models.exceptions import ReqAbortException
from src.llm_models.payload_content.context_item import (
    ContextItem,
    ContextItemBuilder,
    ContextItemMeta,
    ContextToolCall,
    FunctionCallItem,
    RoleType,
)
from src.llm_models.payload_content.tool_option import ToolCall
from src.maisaka import reasoning_engine
from src.maisaka.builtin_tool import BuiltinToolRuntimeContext, subagent as subagent_tool
from src.maisaka.chat_loop_service import ChatResponse
from src.maisaka.reasoning_engine import CycleRuntimeState, MaisakaReasoningEngine
from src.maisaka.turn_trigger.gates import WaitTimeoutTrigger
from src.plugin_runtime.component_query import ComponentQueryService

SESSION_ID = "group-caller-session"


def _make_message(
    message_id: str,
    user_id: str,
    *,
    session_id: str = SESSION_ID,
    group_id: Optional[str] = "test-group",
    platform: str = "qq",
    is_at: bool = False,
    is_mentioned: bool = False,
    is_notify: bool = False,
    timestamp: Optional[datetime] = None,
) -> SessionMessage:
    now = timestamp or datetime(2026, 12, 1, 12, 0, 0)
    message = SessionMessage(message_id=message_id, timestamp=now, platform=platform, received_at=now)
    message.session_id = session_id
    message.is_at = is_at
    message.is_mentioned = is_mentioned
    message.is_notify = is_notify
    message.message_info = MessageInfo(
        user_info=UserInfo(user_id=user_id, user_nickname=f"用户{user_id}"),
        group_info=GroupInfo(group_id=group_id, group_name="测试群") if group_id else None,
    )
    message.processed_plain_text = f"{user_id}: 测试消息"
    message.raw_message = MessageSequence([TextComponent(message.processed_plain_text)])
    return message


def _make_response(*, tool_calls: Optional[List[ToolCall]] = None, content: str = "") -> ChatResponse:
    meta = ContextItemMeta.create(logical_turn_id="turn-1")
    output_items: List[ContextItem] = []
    if content:
        output_items.append(
            ContextItemBuilder().set_role(RoleType.Assistant).set_meta(meta).add_text_content(content).build()
        )
    for tc in tool_calls or []:
        output_items.append(
            FunctionCallItem(
                meta=meta,
                tool_call=ContextToolCall(
                    call_id=tc.call_id,
                    func_name=tc.func_name,
                    args_json=json.dumps(tc.args or {}, ensure_ascii=False).encode("utf-8"),
                ),
            )
        )
    return ChatResponse(
        output_items=tuple(output_items),
        request_messages=[],
        selected_history_count=0,
        tool_count=len(tool_calls or []),
        prompt_tokens=0,
        built_message_count=0,
        completion_tokens=0,
        total_tokens=0,
    )


def _make_runtime_stub(
    *,
    is_group: bool = True,
    group_id: Optional[str] = "test-group",
    user_id: Optional[str] = None,
) -> Any:
    queue: asyncio.Queue[Any] = asyncio.Queue()
    runtime = SimpleNamespace(
        session_id=SESSION_ID,
        log_prefix="[test]",
        _running=True,
        _STATE_RUNNING="running",
        _STATE_WAIT="wait",
        _STATE_STOP="stop",
        _agent_state="stop",
        _max_internal_rounds=10,
        _max_context_size=100,
        _cycle_counter=0,
        _consecutive_wait_count=0,
        _chat_history=[],
        _monitor_run_id="run-1",
        _internal_turn_queue=queue,
        _pending_wait_started_at=None,
        _pending_wait_tool_call_id="",
        _forced_turn_enabled=False,
        _forced_turn_message_id="",
        _forced_turn_reason="",
        message_cache=[],
        _last_processed_index=0,
        chat_stream=SimpleNamespace(
            is_group_session=is_group,
            group_id=group_id,
            user_id=user_id,
            platform="qq",
        ),
        _chat_loop_service=SimpleNamespace(
            passive_replyer_override=None,
            select_llm_context_messages=lambda history, **_kw: (list(history), "test"),
        ),
        _planner_interrupt=SimpleNamespace(start_turn=Mock()),
        _message_turn_scheduler=SimpleNamespace(
            allows_timed_wakeup=True,
            consume_silence_trigger=lambda: False,
            start_planner_turn=lambda _turn_id: 0,
            record_planner_run=Mock(),
            finish_planner_turn=Mock(),
        ),
        _is_reply_frequency_silent=lambda: False,
        _has_pending_messages=lambda: bool(runtime.message_cache[runtime._last_processed_index :]),
        _wait_for_message_quiet_period=AsyncMock(),
        _mark_message_turn_unscheduled=Mock(),
        _enter_running_state=lambda: setattr(runtime, "_agent_state", "running"),
        _enter_stop_state=lambda: setattr(runtime, "_agent_state", "stop"),
        _update_stage_status=Mock(),
        _has_pending_wait_tool_call=lambda: False,
        _has_forced_turn_trigger=lambda: runtime._forced_turn_enabled,
        _consume_forced_turn_reason=lambda: (
            setattr(runtime, "_forced_turn_enabled", False)
            or setattr(runtime, "_forced_turn_message_id", "")
            or None
        ),
        _consume_proactive_trigger_message=lambda: None,
        restore_proactive_user_context=AsyncMock(),
        _start_planner_continuation=Mock(),
        _prepare_tool_prompt_records=Mock(return_value={}),
        _render_context_usage_panel=Mock(),
        is_action_tool_currently_available=lambda _name: True,
        _reset_consecutive_wait_count=Mock(),
        expand_message_id_aliases=lambda arguments: dict(arguments),
        _subagent_tasks=SimpleNamespace(running_count=0, allocate_task_id=lambda: "subagent-1"),
        _tool_registry=None,
    )

    def collect_pending() -> List[SessionMessage]:
        batch = list(runtime.message_cache[runtime._last_processed_index :])
        runtime._last_processed_index = len(runtime.message_cache)
        return batch

    runtime._collect_pending_messages = collect_pending
    return runtime


@pytest.fixture(autouse=True)
def _stub_bot_self(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reasoning_engine, "is_bot_self", lambda _platform, uid: uid == "bot-self")


def test_build_tool_context_payload_fills_group_caller_and_filters_invalid_anchors() -> None:
    runtime = _make_runtime_stub()
    engine = MaisakaReasoningEngine(cast(Any, runtime))
    invocation = ToolInvocation(tool_name="read_feed", arguments={"enable_comment": True}, stream_id=SESSION_ID)

    caller_a = _make_message("m1", "user-A")
    context = engine._build_tool_execution_context("思考", caller_message=caller_a)
    assert context.metadata.get("anchor_message") is caller_a

    payload = ComponentQueryService._build_tool_invocation_payload(invocation, context)
    assert payload["user_id"] == "user-A"
    assert payload["group_id"] == "test-group"
    assert payload["stream_id"] == SESSION_ID

    explicit_payload = ComponentQueryService._build_tool_invocation_payload(
        ToolInvocation(tool_name="read_feed", arguments={"user_id": "explicit-user"}, stream_id=SESSION_ID),
        context,
    )
    assert explicit_payload["user_id"] == "explicit-user"

    empty_arg_payload = ComponentQueryService._build_tool_invocation_payload(
        ToolInvocation(tool_name="read_feed", arguments={"user_id": ""}, stream_id=SESSION_ID),
        context,
    )
    assert empty_arg_payload["user_id"] == "user-A"

    invalid_anchors = [
        _make_message("m2", "user-B", session_id="other-session"),
        _make_message("m3", "user-B", is_notify=True),
        _make_message("m4", "   "),
        _make_message("m5", "bot-self"),
    ]
    for bad_message in invalid_anchors:
        bad_context = engine._build_tool_execution_context("思考", caller_message=bad_message)
        assert bad_context.metadata == {}
        bad_payload = ComponentQueryService._build_tool_invocation_payload(invocation, bad_context)
        assert "user_id" not in bad_payload

    private_runtime = _make_runtime_stub(is_group=False, group_id=None, user_id="private-user")
    private_engine = MaisakaReasoningEngine(cast(Any, private_runtime))
    private_context = private_engine._build_tool_execution_context("私聊", caller_message=None)
    assert ComponentQueryService._build_tool_invocation_payload(invocation, private_context)["user_id"] == "private-user"


@pytest.mark.asyncio
async def test_prepare_turn_start_context_selects_batch_caller_and_keeps_proactive_or_wait_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = _make_runtime_stub()
    engine = MaisakaReasoningEngine(cast(Any, runtime))
    engine._ingest_messages = AsyncMock()
    engine._emit_flow_step = AsyncMock()
    monkeypatch.setattr(engine, "_build_wait_completed_message", lambda **_: Mock(logical_turn_id="turn-wait"))

    msg_a = _make_message("m-at", "user-A", is_at=True)
    msg_b = _make_message("m-normal", "user-B", is_at=False)
    runtime.message_cache.extend([msg_a, msg_b])
    runtime._forced_turn_enabled = True
    runtime._forced_turn_message_id = "m-at"

    ctx_forced = await engine._prepare_turn_start_context("message")
    assert ctx_forced.caller_message is msg_a
    assert ctx_forced.trigger_message is msg_b

    msg_c = _make_message("m-c", "user-C")
    msg_notify = _make_message("m-notify", "system", is_notify=True)
    runtime.message_cache.extend([msg_c, msg_notify])
    runtime._forced_turn_enabled = False
    runtime._forced_turn_message_id = ""
    ctx_normal = await engine._prepare_turn_start_context("message")
    assert ctx_normal.caller_message is msg_c

    proactive_msg = _make_message("m-proactive", "bot-self", is_notify=True)
    runtime._consume_proactive_trigger_message = lambda: proactive_msg
    ctx_proactive = await engine._prepare_turn_start_context("proactive")
    assert ctx_proactive.trigger_message is proactive_msg
    assert ctx_proactive.caller_message is None

    runtime._message_turn_scheduler.consume_silence_trigger = lambda: True
    ctx_silence = await engine._prepare_turn_start_context("message")
    assert ctx_silence.caller_message is None

    runtime._message_turn_scheduler.consume_silence_trigger = lambda: False
    runtime._pending_wait_tool_call_id = "wait-1"
    runtime._has_pending_wait_tool_call = lambda: True
    ctx_timeout = await engine._prepare_turn_start_context(WaitTimeoutTrigger("wait-1"))
    assert ctx_timeout.caller_message is None


@pytest.mark.asyncio
async def test_run_loop_pins_caller_during_round_handles_round0_topup_and_interrupt_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 1, 12, 0, 0)
    msg_a = _make_message("m-a", "user-A", timestamp=now)
    msg_b = _make_message("m-b", "user-B", timestamp=now + timedelta(seconds=1))
    msg_c_at = _make_message("m-c", "user-C", is_at=True, timestamp=now + timedelta(seconds=2))

    recorded_payloads: List[Tuple[str, Dict[str, Any]]] = []
    runtime = _make_runtime_stub()

    async def fake_invoke(invocation: ToolInvocation, context: Optional[ToolExecutionContext] = None) -> ToolExecutionResult:
        payload = ComponentQueryService._build_tool_invocation_payload(invocation, context)
        recorded_payloads.append((str(invocation.arguments.get("step") or ""), payload))
        return ToolExecutionResult(tool_name=invocation.tool_name, success=True, content="ok")

    tool_spec = ToolSpec(
        name="read_feed",
        description="测试插件工具",
        provider_name="plugin_runtime",
        provider_type="plugin",
    )
    runtime._tool_registry = SimpleNamespace(invoke=fake_invoke)
    engine = MaisakaReasoningEngine(cast(Any, runtime))
    monkeypatch.setattr(engine, "_build_history_message", lambda msg: None)
    monkeypatch.setattr(reasoning_engine, "resolve_enable_visual_planner", lambda: False)
    monkeypatch.setattr(reasoning_engine, "emit_planner_snapshot", AsyncMock())
    engine._build_action_tool_definitions = AsyncMock(return_value=([], ""))
    engine._refresh_visual_placeholders_for_cycle = AsyncMock()
    engine._post_process_chat_history_after_cycle = AsyncMock()
    engine._refresh_jargon_reference_message = AsyncMock(return_value=None)
    engine._build_planner_injected_user_messages = AsyncMock(return_value=[])
    engine._emit_flow_step = AsyncMock()
    engine._emit_planner_progress = AsyncMock()
    engine._record_tool_execution_effects = AsyncMock()
    engine._append_tool_execution_result = Mock()
    engine._start_cycle_round = AsyncMock(side_effect=lambda idx: (SimpleNamespace(cycle_id=idx + 1, time_records={}), f"第 {idx + 1} 轮"))
    engine._finalize_cycle = AsyncMock(side_effect=lambda **kwargs: kwargs["state"].cycle_end)
    runtime._message_turn_scheduler.finish_planner_turn = lambda: (
        None if len(runtime.message_cache) > runtime._last_processed_index else setattr(runtime, "_running", False)
    )

    planner_calls = 0

    async def fake_planner(**kwargs: Any) -> ChatResponse:
        nonlocal planner_calls
        planner_calls += 1
        if planner_calls == 1:
            # 场景1：A 首轮思考期间 B 到达（模拟非打断模式延迟到下一轮接入）。
            runtime.message_cache.append(msg_b)
            return _make_response(tool_calls=[ToolCall(call_id="c1", func_name="read_feed", args={"step": "r0"})])
        if planner_calls == 2:
            # 场景2：第 2 轮接入 B 之后，由 B 发起的调用应收到 user-B，随后抛出被打断异常转给 C(@bot)。
            return _make_response(tool_calls=[ToolCall(call_id="c2", func_name="read_feed", args={"step": "r1"})])
        if planner_calls == 3:
            runtime.message_cache.append(msg_c_at)
            raise ReqAbortException("被打断")
        return _make_response(tool_calls=[ToolCall(call_id="c3", func_name="read_feed", args={"step": "retry"})])

    engine._run_interruptible_planner = AsyncMock(side_effect=fake_planner)

    async def fake_handle_actions(**kwargs: Any) -> bool:
        response: ChatResponse = kwargs["response"]
        state: CycleRuntimeState = kwargs["state"]
        state.planned_tools = {"read_feed": tool_spec}
        await engine._handle_tool_calls(response.tool_calls, "", Mock(), state)
        args = response.tool_calls[0].args
        return args is not None and args.get("step") == "retry"

    engine._handle_planner_response_actions = AsyncMock(side_effect=fake_handle_actions)

    runtime.message_cache.append(msg_a)
    runtime._internal_turn_queue.put_nowait("message")
    await asyncio.wait_for(engine.run_loop(), timeout=2)

    assert [step for step, _ in recorded_payloads] == ["r0", "r1", "retry"]
    assert recorded_payloads[0][1]["user_id"] == "user-A"
    assert recorded_payloads[1][1]["user_id"] == "user-B"
    assert recorded_payloads[2][1]["user_id"] == "user-C"


@pytest.mark.asyncio
async def test_round0_late_message_topup_preserves_caller_unless_new_forced_mention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 1, 12, 0, 0)
    msg_a = _make_message("m-a", "user-A", timestamp=now)
    msg_b = _make_message("m-b", "user-B", timestamp=now + timedelta(seconds=1))
    msg_c_at = _make_message("m-c", "user-C", is_at=True, timestamp=now + timedelta(seconds=2))

    seen_contexts: List[Tuple[List[SessionMessage], Optional[SessionMessage]]] = []

    async def run_round0(initial: List[SessionMessage], pending: List[SessionMessage]) -> Tuple[List[SessionMessage], Optional[SessionMessage]]:
        seen_contexts.clear()
        runtime = _make_runtime_stub()
        engine = MaisakaReasoningEngine(cast(Any, runtime))
        monkeypatch.setattr(engine, "_build_history_message", lambda msg: None)
        engine._start_cycle_round = AsyncMock(return_value=(SimpleNamespace(cycle_id=1, time_records={}), "第 1 轮"))
        engine._refresh_visual_placeholders_for_cycle = AsyncMock()
        engine._post_process_chat_history_after_cycle = AsyncMock()
        engine._finalize_cycle = AsyncMock(side_effect=lambda **kwargs: kwargs["state"].cycle_end)
        runtime._message_turn_scheduler.finish_planner_turn = lambda: setattr(runtime, "_running", False)

        async def fake_request(**kwargs: Any) -> None:
            state: CycleRuntimeState = kwargs["state"]
            state.response = _make_response(content="done")
            seen_contexts.append((list(kwargs["source_messages"]), state.caller_message))

        engine._run_planner_request = AsyncMock(side_effect=fake_request)
        engine._handle_planner_response_actions = AsyncMock(return_value=True)

        runtime.message_cache.extend(initial)
        original_prepare = engine._prepare_turn_start_context

        async def prepare_then_topup(trigger: Any) -> Any:
            ctx = await original_prepare(trigger)
            runtime.message_cache.extend(pending)
            return ctx

        engine._prepare_turn_start_context = prepare_then_topup  # type: ignore[method-assign]
        runtime._internal_turn_queue.put_nowait("message")
        await asyncio.wait_for(engine.run_loop(), timeout=2)
        return seen_contexts[0]

    sources_normal, caller_normal = await run_round0([msg_a], [msg_b])
    assert sources_normal == [msg_a, msg_b]
    assert caller_normal is msg_a

    sources_forced, caller_forced = await run_round0([msg_a], [msg_c_at])
    assert sources_forced == [msg_a, msg_c_at]
    assert caller_forced is msg_c_at


@pytest.mark.asyncio
async def test_subagent_inherits_dispatching_turn_caller_for_plugin_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = _make_runtime_stub()
    captured_payloads: List[Dict[str, Any]] = []

    async def fake_invoke(invocation: ToolInvocation, context: Optional[ToolExecutionContext] = None) -> ToolExecutionResult:
        captured_payloads.append(ComponentQueryService._build_tool_invocation_payload(invocation, context))
        return ToolExecutionResult(tool_name=invocation.tool_name, success=True, content="feed ok")

    plugin_spec = ToolSpec(
        name="read_feed",
        description="读取动态",
        provider_name="plugin_runtime",
        provider_type="plugin",
    )
    runtime._tool_registry = SimpleNamespace(
        list_tools=AsyncMock(return_value=[plugin_spec]),
        invoke=fake_invoke,
    )
    runtime.deliver_subagent_result = Mock()

    subagent_calls = 0

    async def fake_run_sub_agent(**_kwargs: Any) -> ChatResponse:
        nonlocal subagent_calls
        subagent_calls += 1
        if subagent_calls == 1:
            return _make_response(tool_calls=[ToolCall(call_id="sc1", func_name="read_feed", args={})])
        return _make_response(content="已完成查询")

    runtime.run_sub_agent = AsyncMock(side_effect=fake_run_sub_agent)
    created_coros: List[Any] = []

    def fake_start(**kwargs: Any) -> SimpleNamespace:
        task_obj = SimpleNamespace(task_id=kwargs["task_id"], tool_usage={})
        created_coros.append(kwargs["runner"](task_obj))
        return task_obj

    runtime._subagent_tasks = SimpleNamespace(
        running_count=0,
        allocate_task_id=lambda: "sub-1",
        start=fake_start,
    )
    for event_fn in (
        "emit_subagent_started",
        "emit_subagent_round",
        "emit_subagent_tool_result",
        "emit_subagent_finished",
    ):
        monkeypatch.setattr(subagent_tool, event_fn, AsyncMock())

    engine = MaisakaReasoningEngine(cast(Any, runtime))
    caller_a = _make_message("m-dispatch", "user-A")
    dispatch_context = engine._build_tool_execution_context("派发子代理", caller_message=caller_a)
    dispatch_context.planned_tools = {"read_feed": plugin_spec}

    result = await subagent_tool.handle_tool(
        BuiltinToolRuntimeContext(engine, cast(Any, runtime)),
        ToolInvocation(
            tool_name="subagent",
            arguments={"task": "帮我看看动态", "tools": ["read_feed"]},
            stream_id=SESSION_ID,
        ),
        dispatch_context,
    )
    assert result.success is True
    assert len(created_coros) == 1
    await asyncio.wait_for(created_coros[0], timeout=2)

    assert len(captured_payloads) == 1
    assert captured_payloads[0]["user_id"] == "user-A"
    assert captured_payloads[0]["group_id"] == "test-group"
