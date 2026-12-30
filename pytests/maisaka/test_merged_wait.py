"""统一等待工具的终止、定时续接和回复后控制。"""

from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple, cast
from unittest.mock import AsyncMock, Mock

from jsonschema import ValidationError, validate

import pytest

from src.chat.heart_flow.heartFC_utils import CycleDetail
from src.core.tooling import ToolExecutionContext, ToolExecutionResult, ToolInvocation
from src.llm_models.payload_content.context_item import ContextItemMeta, ContextToolCall, FunctionCallItem
from src.llm_models.payload_content.tool_option import ToolCall
from src.maisaka.builtin_tool.context import BuiltinToolRuntimeContext
from src.maisaka.builtin_tool.reply import get_tool_spec as reply_spec
from src.maisaka.builtin_tool.reply import handle_tool as handle_reply
from src.maisaka.builtin_tool.wait import get_tool_spec as wait_spec
from src.maisaka.builtin_tool.wait import handle_tool as handle_wait
from src.maisaka.builtin_tool.wait import resolve_wait_seconds
from src.maisaka.chat_loop_service import ChatResponse
from src.maisaka.context.messages import ToolResultMessage
from src.maisaka.focus.context import FocusContextEntry
from src.maisaka.focus.group_runtime import FocusGroupRuntime
from src.maisaka.reasoning_engine import CycleRuntimeState, MaisakaReasoningEngine
from src.maisaka.runtime import MaisakaHeartFlowChatting


def _tool_context(runtime: object) -> BuiltinToolRuntimeContext:
    return cast(BuiltinToolRuntimeContext, runtime)


def _invocation(**kwargs: Any) -> ToolInvocation:
    return cast(ToolInvocation, SimpleNamespace(**kwargs))


def _schema(spec_schema: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if spec_schema is None:
        raise AssertionError("工具声明缺少参数 schema")
    return spec_schema


def make_context() -> SimpleNamespace:
    return SimpleNamespace(
        runtime=SimpleNamespace(_enter_counted_wait_state=Mock(return_value=1)),
        engine=SimpleNamespace(active_logical_turn_id="turn", _end_planner_no_tool_cycle=Mock()),
        build_success_result=lambda name, content, metadata: ToolExecutionResult(
            tool_name=name, success=True, content=content, metadata=metadata,
        ),
        build_failure_result=lambda name, error: ToolExecutionResult(
            tool_name=name, success=False, error_message=error,
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [None, 0, 60])
async def test_wait_without_time_ends_but_zero_schedules(seconds: Optional[int]) -> None:
    ctx = make_context()
    arguments = {} if seconds is None else {"seconds": seconds}
    result = await handle_wait(_tool_context(ctx), _invocation(arguments=arguments, tool_name="wait", call_id="call"))
    assert result.success and result.metadata["pause_execution"]
    if seconds is None:
        ctx.engine._end_planner_no_tool_cycle.assert_called_once()
        ctx.runtime._enter_counted_wait_state.assert_not_called()
    else:
        ctx.engine._end_planner_no_tool_cycle.assert_not_called()
        assert ctx.runtime._enter_counted_wait_state.call_args.kwargs["seconds"] == seconds


@pytest.mark.parametrize("arguments", [{"seconds": -1}, {"seconds": True}, {"seconds": None}])
def test_invalid_wait_time_is_rejected(arguments: Dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        resolve_wait_seconds(arguments)


def test_wait_schema_only_allows_optional_seconds() -> None:
    wait_schema = _schema(wait_spec().parameters_schema)
    reply_schema = _schema(reply_spec().parameters_schema)
    validate({}, wait_schema)
    validate({"seconds": 0}, wait_schema)
    with pytest.raises(ValidationError):
        validate({"seconds": 1, "until": "2026-11-13T20:00:00+08:00"}, wait_schema)
    assert set(wait_schema["properties"]) == {"seconds"}
    assert "wait_until" not in reply_schema["properties"]
    with pytest.raises(ValidationError):
        validate({"until": "2026-11-13T20:00:00+08:00"}, wait_schema)


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments,expected_action,expected_seconds", [
    ({}, "wait", None),
    ({"after_reply": "wait"}, "wait", None),
    ({"after_reply": "wait", "wait_seconds": 0}, "wait", 0),
    ({"wait_seconds": 60}, "wait", 60),
    ({"after_reply": "continue"}, "continue", None),
])
async def test_reply_pause_defaults_and_time(
    monkeypatch: pytest.MonkeyPatch, arguments: Dict[str, Any], expected_action: str, expected_seconds: Optional[int],
) -> None:
    execute = AsyncMock(return_value=ToolExecutionResult(tool_name="reply", success=True))
    monkeypatch.setattr("src.maisaka.builtin_tool.reply.execute_reply", execute)
    result = await handle_reply(
        _tool_context(make_context()), _invocation(arguments=arguments, call_id="reply", tool_name="reply"),
    )
    execute.assert_awaited_once()
    assert result.metadata["after_reply"] == expected_action
    assert result.metadata.get("wait_seconds") == expected_seconds


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {"after_reply": "stop"},
    {"after_reply": "continue", "wait_seconds": 0},
    {"wait_seconds": -1},
])
async def test_invalid_reply_control_does_not_send(monkeypatch: pytest.MonkeyPatch, arguments: Dict[str, Any]) -> None:
    execute = AsyncMock()
    monkeypatch.setattr("src.maisaka.builtin_tool.reply.execute_reply", execute)
    result = await handle_reply(
        _tool_context(make_context()), _invocation(arguments=arguments, call_id="reply", tool_name="reply"),
    )
    assert not result.success
    execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [None, 0, 60])
async def test_focus_wait_controls_group_without_pausing_member(seconds: Optional[int]) -> None:
    ctx = make_context()
    result = await handle_wait(_tool_context(ctx), _invocation(
        arguments={} if seconds is None else {"seconds": seconds}, call_id="call", tool_name="wait",
    ), cast(ToolExecutionContext, SimpleNamespace(is_focus=True)))
    ctx.runtime._enter_counted_wait_state.assert_not_called()
    ctx.engine._end_planner_no_tool_cycle.assert_not_called()
    group = object.__new__(FocusGroupRuntime)
    group._consecutive_waits = 0
    group._wait_until = None
    group._wait_session_id = None
    group._pending = []
    group._apply_wait_control(result, "session")
    assert result.metadata["pause_execution"]
    assert (group._wait_until is None) == (seconds is None)
    assert group._wait_session_id == (None if seconds is None else "session")


@pytest.mark.parametrize("seconds", [None, 0, 60])
def test_focus_reply_uses_same_pause_policy(seconds: Optional[int]) -> None:
    group = object.__new__(FocusGroupRuntime)
    group._consecutive_waits = 0
    group._wait_until = None
    group._wait_session_id = None
    group._pending = []
    result = ToolExecutionResult(
        tool_name="reply", success=True, metadata={"after_reply": "wait", "wait_seconds": seconds},
    )
    group._apply_reply_control(result, "session")
    assert result.metadata["pause_execution"]
    assert (group._wait_until is None) == (seconds is None)


def _focus_group(monkeypatch: pytest.MonkeyPatch) -> FocusGroupRuntime:
    group = FocusGroupRuntime("test")
    monkeypatch.setattr(group, "_set_stage", Mock())
    monkeypatch.setattr(group, "_schedule_checkpoint", Mock())
    monkeypatch.setattr(group, "_emit_response", AsyncMock())
    return group


def _focus_response(*calls: ContextToolCall) -> ChatResponse:
    return ChatResponse(
        output_items=tuple(
            FunctionCallItem(meta=ContextItemMeta.create(logical_turn_id="turn"), tool_call=call) for call in calls
        ),
        request_messages=[],
        selected_history_count=0,
        tool_count=len(calls),
        prompt_tokens=0,
        built_message_count=0,
        completion_tokens=0,
        total_tokens=0,
    )


def _focus_member(sid: str) -> SimpleNamespace:
    member = SimpleNamespace(session_id=sid, session_name=sid, _chat_history=[])
    engine = MaisakaReasoningEngine(cast(MaisakaHeartFlowChatting, member))
    engine._record_tool_execution_effects = AsyncMock()
    engine._build_tool_monitor_result = Mock(side_effect=lambda *_: {})
    member._reasoning_engine = engine
    return member


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [True, False])
async def test_focus_failed_reply_only_pauses_on_explicit_signal(
    monkeypatch: pytest.MonkeyPatch, blocked: bool
) -> None:
    group = _focus_group(monkeypatch)
    group._consecutive_waits = 3
    response = _focus_response(
        ContextToolCall.create(call_id="first", func_name="reply", args={"session_id": "session"}),
        ContextToolCall.create(call_id="second", func_name="reply", args={"session_id": "session"}),
    )
    # 失败时忽略 after_reply 和 stop_after_execution，只有明确的暂停信号阻止同会话再次回复。
    first = ToolExecutionResult(
        tool_name="reply",
        success=False,
        error_message="发送失败",
        metadata={"pause_execution": blocked, "after_reply": "wait", "wait_seconds": 60},
        stop_after_execution=not blocked,
    )
    member = _focus_member("session")
    waits_after_execution: List[int] = []
    record = AsyncMock(side_effect=lambda *_: waits_after_execution.append(group._consecutive_waits))
    monkeypatch.setattr(member._reasoning_engine, "_record_tool_execution_effects", record)
    spec = SimpleNamespace(name="reply", provider_name="maisaka_builtin")
    invoke = AsyncMock(
        side_effect=[
            (ToolInvocation("reply", call_id="first"), first, member, spec),
            (ToolInvocation("reply", call_id="second"), ToolExecutionResult("reply", True), member, spec),
        ]
    )
    monkeypatch.setattr(group.tools, "invoke", invoke)
    if blocked:
        # 拒绝暂停会退出整个 Focus 回合，收尾时也不能清空连续等待计数。
        planner = AsyncMock(return_value=response)
        monkeypatch.setattr(group._service, "chat_loop_step", planner)
        monkeypatch.setattr(group, "_compact", AsyncMock())
        monkeypatch.setattr(group, "checkpoint", AsyncMock())
        monkeypatch.setattr(group.tools, "refresh", AsyncMock())
        await group._run_turn()
        planner.assert_awaited_once()
        batch = group.entries[-1]
        assert group._consecutive_waits == 3
    else:
        batch = FocusContextEntry([], {"session"})
        _, paused = await group._execute_tools(response, response.tool_calls, batch, group._generation)
        assert not paused

    assert invoke.await_count == (1 if blocked else 2)
    assert waits_after_execution == ([3] if blocked else [3, 0])
    assert group._wait_until is None
    receipts = [entry for entry in batch.messages if isinstance(entry, ToolResultMessage)]
    assert [entry.tool_call_id for entry in receipts] == ["first", "second"]
    assert receipts[1].success is not blocked
    if blocked:
        assert "未执行" in receipts[1].content


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["continue", "wait", "after_reply"])
async def test_focus_rejection_only_blocks_replies_to_the_same_chat(
    monkeypatch: pytest.MonkeyPatch, control: str
) -> None:
    group = _focus_group(monkeypatch)
    members = {sid: _focus_member(sid) for sid in ("A", "B", "C")}

    def call(cid: str, sid: str, name: str = "reply") -> ContextToolCall:
        return ContextToolCall.create(call_id=cid, func_name=name, args={"session_id": sid})

    def invoke(
        name: str, args: Dict[str, Any], cid: str, _reasoning: str
    ) -> Tuple[ToolInvocation, ToolExecutionResult, SimpleNamespace, SimpleNamespace]:
        sid = args["session_id"]
        result = ToolExecutionResult(name, success=cid != "blocked", metadata={"session_id": sid})
        if cid == "blocked":
            result.metadata["pause_execution"] = True
        elif name == "wait":
            result.metadata.update(pause_execution=True, wait_seconds=60)
        elif cid == "other" and control == "after_reply":
            result.metadata.update(after_reply="wait", wait_seconds=60)
        else:
            result.metadata["after_reply"] = "continue"
        spec = SimpleNamespace(name=name, provider_name="maisaka_builtin")
        return ToolInvocation(name, call_id=cid, session_id=sid), result, members[sid], spec

    dispatch = AsyncMock(side_effect=invoke)
    monkeypatch.setattr(group.tools, "invoke", dispatch)
    response = _focus_response(
        call("blocked", "A"),
        call("other", "A", "wait") if control == "wait" else call("other", "B"),
        call("retry", "A"),
        call("private", "C"),
    )
    batch = FocusContextEntry([], set(members))
    monitor, paused = await group._execute_tools(response, response.tool_calls, batch, group._generation)
    # 本批结束后不再请求 Planner。显式 wait 与成功后的 after_reply=wait 仍会暂停整组。
    assert paused
    assert (group._wait_until is not None) == (control != "continue")
    expected = ["blocked", "other", "private"] if control == "continue" else ["blocked", "other"]
    assert [item.args[2] for item in dispatch.await_args_list] == expected
    receipts = [entry for entry in batch.messages if isinstance(entry, ToolResultMessage)]
    assert [entry.tool_call_id for entry in receipts] == ["blocked", "other", "retry", "private"]
    assert [entry.success for entry in receipts] == [False, True, False, control == "continue"]
    assert "未执行" in receipts[2].content
    if control == "continue":
        assert receipts[2].metadata["session_id"] == "A"
        assert [item["session_id"] for item in monitor] == ["A", "B", "A", "C"]
        # 新一批允许再次向 A 发起回复。
        following = _focus_response(call("new", "A"))
        _, paused = await group._execute_tools(
            following, following.tool_calls, FocusContextEntry([], {"A"}), group._generation
        )
        assert not paused
        assert dispatch.await_args_list[-1].args[2] == "new"


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds,success", [(None, True), (0, True), (60, True), (None, False)])
async def test_ordinary_reply_pause_cancels_later_tools_and_keeps_failures_running(
    monkeypatch: pytest.MonkeyPatch, seconds: Optional[int], success: bool,
) -> None:
    monkeypatch.setattr("src.maisaka.reasoning_engine.global_config.capabilities.tool_result_condense", False)
    reply_result = ToolExecutionResult(
        tool_name="reply", success=success,
        metadata={"after_reply": "wait", "wait_seconds": seconds} if success else {},
    )
    invoke = AsyncMock(side_effect=[reply_result, ToolExecutionResult(tool_name="query_memory", success=True)])
    runtime = SimpleNamespace(
        _tool_registry=SimpleNamespace(list_tools=AsyncMock(return_value=[]), invoke=invoke),
        _update_stage_status=Mock(), _reset_consecutive_wait_count=Mock(),
        _enter_counted_wait_state=Mock(), _enter_stop_state=Mock(), _end_planner_continuation=Mock(),
        is_action_tool_currently_available=lambda _: True, log_prefix="test",
    )
    engine = MaisakaReasoningEngine(cast(MaisakaHeartFlowChatting, runtime))
    engine._turn_passive_replyer = False
    engine._active_logical_turn_id = "turn"
    engine._build_tool_execution_context = Mock()
    engine._build_tool_availability_context = Mock()
    engine._log_tool_call_source = Mock()
    def build_tool_invocation(tool_call: ToolCall, latest_thought: str) -> ToolInvocation:
        del latest_thought
        return ToolInvocation(tool_name=tool_call.func_name, arguments={})

    engine._build_tool_invocation = build_tool_invocation
    engine._record_tool_execution_effects = AsyncMock()
    engine._append_tool_execution_result = Mock()
    engine._append_tool_post_history_messages = Mock()
    engine._emit_planner_progress = AsyncMock()

    async def display(**kwargs: Any) -> None:
        kwargs["tool_monitor_results"].append({})

    engine._append_tool_display_results = display
    calls = [cast(ToolCall, SimpleNamespace(func_name=name, call_id=name)) for name in ("reply", "query_memory")]
    paused, reason, _, _ = await engine._handle_tool_calls(
        calls, "test", cast(CycleDetail, SimpleNamespace()), CycleRuntimeState(),
    )
    assert paused is success
    assert invoke.await_count == (1 if success else 2)
    if success and seconds is None:
        assert reason == "reply:wait:end"
        runtime._enter_stop_state.assert_called_once()
        runtime._enter_counted_wait_state.assert_not_called()
    elif success:
        assert reason == "reply:wait"
        runtime._enter_stop_state.assert_not_called()
        assert runtime._enter_counted_wait_state.call_args.kwargs["seconds"] == seconds
    else:
        runtime._enter_stop_state.assert_not_called()
        runtime._enter_counted_wait_state.assert_not_called()


@pytest.mark.parametrize(
    ("seconds", "success", "expected_resets"),
    [
        (60, True, []),
        (0, True, []),
        (None, True, ["tool:reply"]),
        (None, False, ["tool:ping"]),
    ],
)
@pytest.mark.asyncio
async def test_reply_pause_preserves_consecutive_wait_count_when_timed(
    seconds: int | None,
    success: bool,
    expected_resets: list[str],
) -> None:
    from types import SimpleNamespace
    from typing import Any, cast
    from unittest.mock import AsyncMock, Mock

    from src.chat.heart_flow.heartFC_utils import CycleDetail
    from src.core.tooling import ToolExecutionResult
    from src.llm_models.payload_content.tool_option import ToolCall
    from src.maisaka.reasoning_engine import CycleRuntimeState, MaisakaReasoningEngine

    async def fake_invoke(invocation: Any, _context: Any) -> ToolExecutionResult:
        if invocation.tool_name == "reply":
            return ToolExecutionResult(
                tool_name="reply",
                success=success,
                content="ok" if success else "",
                error_message="" if success else "reply failed",
                metadata={"after_reply": "wait", "wait_seconds": seconds} if success else {},
            )
        return ToolExecutionResult(tool_name=invocation.tool_name, success=True, content="pong")

    reset_mock = Mock()
    runtime = SimpleNamespace(
        _tool_registry=SimpleNamespace(
            list_tools=AsyncMock(return_value=[]),
            invoke=AsyncMock(side_effect=fake_invoke),
            get_tool=Mock(return_value=None),
        ),
        _reset_consecutive_wait_count=reset_mock,
        _enter_counted_wait_state=Mock(),
        _enter_stop_state=Mock(),
        _end_planner_continuation=Mock(),
        _update_stage_status=Mock(),
        is_action_tool_currently_available=Mock(return_value=True),
        _get_deferred_tool_spec=Mock(return_value=None),
        chat_history=[],
        _chat_history=[],
        session_id="session-1",
        _session_id="session-1",
        chat_stream=SimpleNamespace(is_group_session=False, group_id="", user_id="user-1", platform="qq"),
        log_prefix="[test]",
        _turn_scheduler=SimpleNamespace(allows_timed_wakeup=True),
        _state_lock=None,
    )
    engine = MaisakaReasoningEngine(cast(Any, runtime))
    engine._turn_passive_replyer = False
    engine._log_tool_call_source = Mock()
    engine._build_tool_invocation = Mock(
        side_effect=lambda call, _thought="": SimpleNamespace(
            tool_name=call.func_name,
            arguments=call.args,
            call_id=call.call_id,
        )
    )
    engine._block_repeated_tool_call = Mock(return_value=None)
    engine._record_tool_execution_effects = AsyncMock()
    engine._append_tool_execution_result = Mock()

    async def fake_append_display(*, tool_monitor_results: list[dict[str, Any]], **_kwargs: Any) -> None:
        tool_monitor_results.append({})

    engine._append_tool_display_results = AsyncMock(side_effect=fake_append_display)
    engine._emit_planner_progress = AsyncMock()

    tool_calls = [
        ToolCall(call_id="call-1", func_name="reply", args={"after_reply": "wait", "wait_seconds": seconds}),
        ToolCall(call_id="call-2", func_name="ping", args={}),
    ]
    cycle_detail = cast(CycleDetail, SimpleNamespace(time_records={}))
    state = CycleRuntimeState()

    await engine._handle_tool_calls(tool_calls, "", cycle_detail, state)
    assert [call.args[0] for call in reset_mock.call_args_list] == expected_resets
