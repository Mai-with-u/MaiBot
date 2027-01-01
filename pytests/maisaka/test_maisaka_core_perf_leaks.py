"""Maisaka 主循环上下文、视觉水合、工具表与监控落盘的性能回归。"""

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, List, Optional, cast
from unittest.mock import AsyncMock, Mock, patch

import asyncio
import gc
import json
import weakref

import pytest
from jsonschema import ValidationError as JsonSchemaValidationError
from sqlalchemy import Table, create_engine, event
from sqlalchemy.orm import class_mapper
from sqlmodel import Session, SQLModel

from src.chat.heart_flow.heartFC_utils import CycleDetail
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.llm_service_data_models import LLMResponseResult
from src.common.data_models.message_component_data_model import (
    EmojiComponent,
    ForwardComponent,
    ForwardNodeComponent,
    ImageComponent,
    MessageSequence,
    TextComponent,
)
from src.common.data_models.reply_generation_data_models import LLMCompletionResult, ReplyGenerationResult
from src.common.database.database_model import Images, MaisakaMonitorEventRecord
from src.config.config import global_config
from src.core.tooling import (
    ToolAvailabilityContext,
    ToolExecutionContext,
    ToolExecutionResult,
    ToolInvocation,
    ToolRegistry,
    ToolSpec,
)
from src.llm_models.exceptions import LLMTaskTimeoutError
from src.llm_models.model_client.base_client import ResponseRequest
from src.llm_models.payload_content.context_item import (
    AssistantMessageItem,
    ContextItem,
    ContextItemBuilder,
    ContextItemMeta,
    ContextTextPart,
    ContextToolCall,
    FunctionCallItem,
    FunctionCallOutputItem,
    RoleType,
    SystemMessageItem,
    UserMessageItem,
)
from src.llm_models.payload_content.tool_option import ToolCall
from src.llm_models.request_privacy import request_snapshots_suppressed, suppress_request_snapshots
from src.maisaka import chat_loop_service as chat_loop_module
from src.maisaka import reply_supplement
from src.maisaka.builtin_tool import (
    _get_query_memory_tool_spec,
    _get_query_person_profile_tool_spec,
    memory_result_preview,
    query_memory,
    reply,
    subagent,
)
from src.maisaka.builtin_tool.context import BuiltinToolRuntimeContext, PostProcessedReplyMessage
from src.maisaka.context import compaction, messages as context_messages
from src.maisaka.context.compaction import (
    ContextSummaryMessage,
    PlannerRequestSnapshot,
    build_context_summary,
    save_compaction_prompt_preview,
)
from src.maisaka.context.history import normalize_tool_result_order
from src.maisaka.context.messages import (
    ComplexSessionMessage,
    ContentContextMessage,
    InternalContextMessage,
    ModelOutputContextMessage,
    ReferenceMessage,
    SessionBackedMessage,
    ToolResultMediaMessage,
    ToolResultMessage,
    has_llm_context_content,
)
from src.maisaka.context.post_processor import _trim_history_to_context_target
from src.maisaka.focus.context import FocusCheckpointStore, FocusContextEntry
from src.maisaka.focus.group_runtime import FocusGroupRuntime
from src.maisaka.focus.manager import FocusModeManager
from src.maisaka.focus.tools import FocusToolRouter
from src.maisaka.memory.heuristic_injector import HeuristicMemoryRecallState, heuristic_memory_injector
from src.maisaka.monitor.event_store import record_monitor_event
from src.maisaka.monitor.message_payload import build_monitor_message_media
from src.maisaka.reasoning_engine import CycleRuntimeState, MaisakaReasoningEngine
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.maisaka.visual.chat_history_refresher import (
    _MONITOR_PENDING_IMAGE_REFRESHERS,
    register_monitor_image_placeholder_refresh,
)
from src.maisaka.visual.deferred_images import VisualByteCache, defer_context_image_encoding
from src.services.memory_service import MemoryHit, MemorySearchResult


class _StableToolProvider:
    provider_name = "perf_demo"
    provider_type = "plugin"

    def __init__(self) -> None:
        self.spec = ToolSpec(
            name="echo",
            description="回显",
            parameters_schema={"type": "object", "properties": {"text": {"type": "string"}}},
            provider_name=self.provider_name,
            provider_type=self.provider_type,
        )

    async def list_tools(self, context: Any = None) -> list[ToolSpec]:
        del context
        return [self.spec]

    async def invoke(self, invocation: Any, context: Any = None) -> Any:
        del invocation, context
        raise AssertionError("性能测试不执行工具")

    async def close(self) -> None:
        return None


def _image_message(*, text: str, binary_data: bytes) -> ContentContextMessage:
    return ContentContextMessage(
        raw_message=MessageSequence(
            [
                TextComponent(text),
                ImageComponent(binary_hash="perf-image", content="", binary_data=binary_data),
            ]
        ),
        visible_text=text,
        timestamp=datetime(2026, 12, 6, 12, 0, 0),
    )


def test_has_llm_context_content_skips_image_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_open(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise AssertionError("含图判空不应打开 PIL")

    monkeypatch.setattr(context_messages.PILImage, "open", fail_open)
    monkeypatch.setattr(context_messages.base64, "b64encode", fail_open)
    image_bytes = b"\x89PNG\r\n\x1a\n" + b"x" * 64
    message = _image_message(text="", binary_data=image_bytes)
    image_only = ContentContextMessage(
        raw_message=MessageSequence([ImageComponent(binary_hash="only", content="", binary_data=image_bytes)]),
        visible_text="",
        timestamp=datetime(2026, 12, 6, 12, 0, 1),
    )
    blank = ContentContextMessage(
        raw_message=MessageSequence([TextComponent("   ")]),
        visible_text="",
        timestamp=datetime(2026, 12, 6, 12, 0, 2),
    )

    assert has_llm_context_content(message) is True
    assert has_llm_context_content([image_only, blank]) is True
    assert has_llm_context_content(blank) is False
    selected, _reason = chat_loop_module.MaisakaChatLoopService.select_llm_context_messages([message, blank])
    assert selected == [message]


def test_monitor_refresher_is_weak_and_stop_evicts_heuristic_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.config.config.config_manager.is_vlm_task_configured",
        lambda: True,
    )
    session_id = "perf-w2-weakref-session"
    heuristic_memory_injector._states.pop(session_id, None)
    _MONITOR_PENDING_IMAGE_REFRESHERS.clear()

    class _Runtime:
        def __init__(self) -> None:
            self.session_id = session_id
            self.refreshed: list[str] = []

        def refresh_monitor_image_placeholder(self, message: Any, image_hash: str) -> None:
            self.refreshed.append(image_hash)

    runtime = _Runtime()
    message = SimpleNamespace(message_id="m-1")
    register_monitor_image_placeholder_refresh(
        "hash-1",
        runtime,
        message.message_id,
        session_id=session_id,
        message=message,
    )
    heuristic_memory_injector._states[session_id] = HeuristicMemoryRecallState(cached_reference="keep")
    runtime_ref = weakref.ref(runtime)
    del runtime
    del message
    gc.collect()
    assert runtime_ref() is None

    stopped = object.__new__(MaisakaHeartFlowChatting)
    stopped.session_id = session_id
    stopped._running = False
    asyncio.run(stopped._stop_runtime())
    assert session_id not in heuristic_memory_injector._states
    assert not _MONITOR_PENDING_IMAGE_REFRESHERS


def test_visual_byte_cache_evicts_oldest_past_budget() -> None:
    cache = VisualByteCache(max_bytes=1024)
    loads = {"a": 0, "b": 0}

    def load_a() -> bytes:
        loads["a"] += 1
        return b"a" * 600

    def load_b() -> bytes:
        loads["b"] += 1
        return b"b" * 600

    assert cache.get_or_load("a", load_a) == b"a" * 600
    assert cache.get_or_load("b", load_b) == b"b" * 600
    assert cache.get_or_load("b", load_b) == b"b" * 600
    assert loads == {"a": 1, "b": 1}
    assert cache.get_or_load("a", load_a) == b"a" * 600
    assert loads["a"] == 2
    assert cache.total_bytes <= 1024


@pytest.mark.asyncio
async def test_tool_registry_reuses_immutable_specs_without_deepcopy() -> None:
    provider = _StableToolProvider()
    registry = ToolRegistry()
    registry.register_provider(provider)
    with patch("src.core.tooling.deepcopy") as deepcopy_mock:
        first = await registry.list_tools()
        second = await registry.list_tools()
    assert deepcopy_mock.call_count == 0
    assert first[0].parameters_schema is provider.spec.parameters_schema
    assert second[0].parameters_schema is provider.spec.parameters_schema
    assert second[0].metadata["registry_original_name"] == "echo"
    assert "registry_original_name" not in provider.spec.metadata


def _sql_table(model: type[object]) -> Table:
    table = class_mapper(model).local_table
    if not isinstance(table, Table):
        raise TypeError(f"{model.__name__} 没有映射到 SQL 表")
    return table


def test_record_monitor_event_inserts_once_and_drops_data_url() -> None:
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine, tables=[_sql_table(MaisakaMonitorEventRecord), _sql_table(Images)])
    statements: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _capture(
        _connection: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        statements.append(statement)

    @contextmanager
    def _session(*_args: Any, **_kwargs: Any) -> Iterator[Session]:
        with Session(engine) as session:
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise

    image = ImageComponent(binary_hash="abc123", content="[图片]", binary_data=b"\x89PNG\r\n\x1a\n" + b"y" * 32)
    media = build_monitor_message_media(
        cast(
            SessionMessage,
            SimpleNamespace(raw_message=SimpleNamespace(components=[image])),
        )
    )
    assert media and "data_url" not in media[0]

    with patch("src.maisaka.monitor.event_store.get_db_session", _session):
        payload = record_monitor_event(
            "message.ingested",
            {
                "session_id": "perf-monitor",
                "timestamp": 1.0,
                "content": "hi",
                "data_url": "data:image/png;base64,aaaa",
                "media": media,
            },
        )

    inserts = [statement for statement in statements if statement.lstrip().upper().startswith("INSERT")]
    assert len(inserts) == 1, statements
    assert "data_url" not in payload
    assert "data_url" not in json.dumps(payload)
    assert isinstance(payload["event_id"], int) and payload["event_id"] > 0


@pytest.mark.asyncio
async def test_private_screen_sanitizes_snapshot_and_suppresses_compaction_and_condense(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    normal_item = ContextItemBuilder().set_role(RoleType.User).add_text_content("hello").build()
    screen_item = ContextItemBuilder().set_role(RoleType.User).add_text_content("SECRET_SCREEN").build()
    obs = InternalContextMessage(
        raw_message=MessageSequence([TextComponent("SECRET_SCREEN")]),
        visible_text="SECRET_SCREEN",
        timestamp=datetime.now(),
        source_kind="desktop_screen",
    )
    obs.context_item_id = screen_item.meta.item_id

    model_info = cast(Any, SimpleNamespace(name="m"))

    async def fake_generate_with_context(context_factory: Any, options: Any) -> LLMResponseResult:
        del context_factory, options
        return LLMResponseResult(
            output_items=(AssistantMessageItem(meta=ContextItemMeta.create(), parts=(ContextTextPart("ok"),)),),
            model_name="m",
            prompt_tokens=10,
            completion_tokens=2,
            total_tokens=12,
            request_snapshot=ResponseRequest(model_info=model_info, context_items=[normal_item, screen_item]),
        )

    service = chat_loop_module.MaisakaChatLoopService("sys", "s-priv", False)
    monkeypatch.setattr(
        service,
        "_get_llm_chat_client",
        lambda _kind: SimpleNamespace(generate_response_with_context=fake_generate_with_context),
    )
    monkeypatch.setattr(global_config.debug, "save_maisaka_reasoning", True)
    preview_mock = Mock()
    monkeypatch.setattr(chat_loop_module.PromptCLIVisualizer, "build_prompt_section_result", preview_mock)

    await service.chat_loop_step(
        [],
        preselected_history=([], "test"),
        screen_observations=lambda: (obs,),
        tool_definitions=[],
    )
    assert service.planner_request_snapshot is not None
    snapshot_texts = [
        part.text
        for item in service.planner_request_snapshot.request.context_items
        if isinstance(item, (SystemMessageItem, UserMessageItem, AssistantMessageItem, FunctionCallOutputItem))
        for part in item.parts
        if isinstance(part, ContextTextPart)
    ]
    assert "hello" in snapshot_texts
    assert "SECRET_SCREEN" not in snapshot_texts
    preview_mock.assert_not_called()

    compaction_preview_mock = Mock()
    monkeypatch.setattr(compaction.PromptCLIVisualizer, "build_prompt_preview_access", compaction_preview_mock)
    with suppress_request_snapshots():
        save_compaction_prompt_preview([normal_item], result=LLMResponseResult(), session_id="s-priv")
    compaction_preview_mock.assert_not_called()

    condense_suppressed: list[bool] = []

    async def fake_condense(*_a: Any, **_kw: Any) -> str:
        condense_suppressed.append(request_snapshots_suppressed())
        return "condensed"

    monkeypatch.setattr("src.maisaka.reasoning_engine.global_config.capabilities.tool_result_condense", True)
    monkeypatch.setattr("src.maisaka.reasoning_engine.should_condense_tool_result", lambda *_a, **_kw: True)
    monkeypatch.setattr("src.maisaka.reasoning_engine.condense_tool_result", fake_condense)
    runtime = SimpleNamespace(
        _tool_registry=SimpleNamespace(
            invoke=AsyncMock(return_value=ToolExecutionResult(tool_name="lookup", success=True, content="big"))
        ),
        _update_stage_status=Mock(),
        _reset_consecutive_wait_count=Mock(),
        is_action_tool_currently_available=lambda _: True,
        log_prefix="test",
    )
    engine = MaisakaReasoningEngine(cast(MaisakaHeartFlowChatting, runtime))
    engine._turn_passive_replyer = False
    engine._active_logical_turn_id = "turn-priv"
    engine._build_tool_execution_context = Mock()
    engine._build_tool_availability_context = Mock()
    engine._log_tool_call_source = Mock()
    engine._build_tool_invocation = lambda tool_call, latest_thought: ToolInvocation(
        tool_name=tool_call.func_name, arguments={}
    )
    engine._record_tool_execution_effects = AsyncMock()
    engine._append_tool_execution_result = Mock()
    engine._append_tool_post_history_messages = Mock()
    engine._emit_planner_progress = AsyncMock()

    async def fake_display(**kwargs: Any) -> None:
        kwargs["tool_monitor_results"].append({})

    engine._append_tool_display_results = fake_display
    state = CycleRuntimeState(
        response=chat_loop_module.ChatResponse(
            output_items=(),
            request_messages=[],
            selected_history_count=0,
            tool_count=0,
            prompt_tokens=1,
            built_message_count=1,
            completion_tokens=1,
            total_tokens=2,
            private_screen=True,
        )
    )
    await engine._handle_tool_calls(
        [ToolCall(call_id="c1", func_name="lookup", args={})], "thought", cast(CycleDetail, SimpleNamespace()), state
    )
    assert condense_suppressed == [True]


@pytest.mark.asyncio
async def test_focus_compact_visual_reuse_and_readonly_jargon(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ts_old = datetime(2026, 12, 6, 10, 0, 0)
    ts_new = datetime(2026, 12, 6, 10, 5, 0)

    def make_backed(msg_id: str, ts: datetime, text: str) -> SessionBackedMessage:
        orig = SessionMessage(message_id=msg_id, timestamp=ts, platform="qq")
        orig.session_id = "s1"
        return SessionBackedMessage(
            raw_message=MessageSequence([TextComponent(text)]),
            visible_text=text,
            timestamp=ts,
            message_id=msg_id,
            original_message=orig,
            source_kind="user",
        )

    old_msg = make_backed("m-old", ts_old, "[图片，识别中.....]")
    rebuilt_old = make_backed("m-old", ts_old, "[图片：猫]")
    media_old = ToolResultMediaMessage(
        raw_message=MessageSequence([TextComponent("media")]),
        visible_text="media",
        timestamp=ts_old,
        tool_call_id="tc-1",
        session_id="s1",
    )
    kept_msg = make_backed("m-new", ts_new, "new msg")
    extra_internal = InternalContextMessage(
        raw_message=MessageSequence([TextComponent("old internal")]),
        visible_text="old internal",
        timestamp=ts_old,
        source_kind="internal",
    )

    member = object.__new__(MaisakaHeartFlowChatting)
    member.session_id = "s1"
    member.session_name = "S1"
    monkeypatch.setattr(MaisakaHeartFlowChatting, "_max_context_tokens", property(lambda _self: 1000))
    monkeypatch.setattr(MaisakaHeartFlowChatting, "_max_context_size", property(lambda _self: 20))
    member._chat_history = [rebuilt_old, media_old, extra_internal, kept_msg]
    member._trigger_trimmed_history_learning = AsyncMock()  # type: ignore[method-assign]
    engine = object.__new__(MaisakaReasoningEngine)
    engine._runtime = member
    engine._build_planner_injected_user_messages = AsyncMock(return_value=[])  # type: ignore[method-assign]
    engine._refresh_chat_history_visual_placeholders_once = AsyncMock(return_value=0)  # type: ignore[method-assign]
    member._reasoning_engine = engine

    group = object.__new__(FocusGroupRuntime)
    group.scope_id = "scope-p1-12"
    group._generation = 1
    group._closed = False
    group._cycle = 1
    group._run_id = "run-1"
    group._considered = {}
    group._pending = []
    group._sent = []
    group._store = FocusCheckpointStore(group.scope_id, tmp_path)
    group._schedule_checkpoint = Mock()  # type: ignore[method-assign]
    group._set_stage = Mock()  # type: ignore[method-assign]
    group.members = {"s1": member}
    group.entries = [
        FocusContextEntry([old_msg, media_old], {"s1"}, 1),
        FocusContextEntry([kept_msg], {"s1"}, 2),
    ]
    group._service = cast(
        Any,
        SimpleNamespace(
            planner_request_snapshot=PlannerRequestSnapshot(
                ResponseRequest(model_info=cast(Any, SimpleNamespace(name="m")), context_items=[]), ()
            ),
            last_planner_prompt_tokens=9999,
        ),
    )

    # 1) _refresh_visual_placeholders_once reuses rebuilt entry instance into member._chat_history
    refreshed_entry_msg = make_backed("m-old", ts_old, "[图片：橘猫]")

    async def fake_refresh(**kwargs: Any) -> int:
        if kwargs["chat_history"] and kwargs["chat_history"][0] is old_msg:
            kwargs["chat_history"][0] = refreshed_entry_msg
            return 1
        return 0

    monkeypatch.setattr("src.maisaka.focus.group_runtime.refresh_chat_history_visual_placeholders", fake_refresh)
    assert await group._refresh_visual_placeholders_once() == 1
    assert member._chat_history[0] is refreshed_entry_msg

    # 2) _build_references calls jargon with persist=False and leaves member._chat_history clean
    jargon_ref = ReferenceMessage(content="词条", timestamp=ts_new, display_prefix="[黑话]")
    monkeypatch.setattr(
        "src.maisaka.reasoning_engine.build_jargon_reference_message",
        lambda **_kw: jargon_ref,
    )
    engine._select_shared_planner_history = lambda: ([kept_msg], "test")  # type: ignore[method-assign]
    before_len = len(member._chat_history)
    group.entries[0].watermarks = {"s1": 1}
    refs = await group._build_references()
    assert len(member._chat_history) == before_len
    assert any("[黑话]" in r for r in refs)

    # 3) _compact sync-trims all message types <= cutoff_ts while keeping kept_msg
    group.entries[0].messages = [rebuilt_old, media_old]
    monkeypatch.setattr(
        "src.maisaka.focus.group_runtime.process_chat_history_after_cycle",
        lambda *_a, **_kw: SimpleNamespace(removed_messages=[rebuilt_old, media_old]),
    )
    monkeypatch.setattr(
        "src.maisaka.focus.group_runtime.build_context_summary",
        AsyncMock(return_value=ContextSummaryMessage(content="summary", timestamp=ts_old)),
    )
    monkeypatch.setattr("src.maisaka.focus.group_runtime.emit_flow_step", AsyncMock())
    member._chat_history = [refreshed_entry_msg, media_old, extra_internal, kept_msg]
    await group._compact()
    assert member._chat_history == [kept_msg]


@pytest.mark.asyncio
async def test_focus_subagent_resolves_renamed_display_tools() -> None:
    native_spec = ToolSpec(
        name="search",
        description="search s2",
        provider_name="mcp_b",
        provider_type="mcp",
    )
    availability_ctx = ToolAvailabilityContext(session_id="s2", stream_id="s2")
    runtime = SimpleNamespace(
        session_id="s2",
        log_prefix="test",
        _tool_registry=SimpleNamespace(list_tools=AsyncMock(return_value=[native_spec])),
        _subagent_tasks=SimpleNamespace(
            running_count=0, allocate_task_id=lambda: "sub-1", start=Mock(return_value=SimpleNamespace(task_id="sub-1"))
        ),
        deliver_subagent_result=Mock(),
    )
    engine = SimpleNamespace(_build_tool_availability_context=lambda: availability_ctx)
    tool_ctx = BuiltinToolRuntimeContext(cast(Any, engine), cast(Any, runtime))
    exec_ctx = ToolExecutionContext(
        session_id="s2",
        stream_id="s2",
        is_focus=True,
        planned_tools={"search_123456abcdef": native_spec},
    )

    monkeypatch_emit = AsyncMock()
    with patch("src.maisaka.builtin_tool.subagent.emit_subagent_started", monkeypatch_emit):
        ok_res = await subagent.handle_tool(
            tool_ctx,
            ToolInvocation(
                tool_name="subagent", arguments={"task": "查找", "tools": ["search_123456abcdef"]}, call_id="c-1"
            ),
            exec_ctx,
        )
    assert ok_res.success is True
    assert availability_ctx.is_focus is True
    assert ok_res.structured_content["granted_tools"] == ["search"]

    bad_res = await subagent.handle_tool(
        tool_ctx,
        ToolInvocation(tool_name="subagent", arguments={"task": "查找", "tools": ["search"]}, call_id="c-2"),
        exec_ctx,
    )
    assert bad_res.success is False
    assert "来源或可用范围已变化" in bad_res.error_message


@pytest.mark.asyncio
async def test_reply_supplement_and_compaction_only_retry_output_contract_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = PlannerRequestSnapshot(
        ResponseRequest(model_info=cast(Any, SimpleNamespace(name="m")), context_items=[]), ()
    )

    gen_sup = AsyncMock(side_effect=[JsonSchemaValidationError("bad"), "ok"])
    monkeypatch.setattr(reply_supplement, "_generate_reply_supplement_once", gen_sup)
    assert await reply_supplement.generate_reply_supplement(snapshot, "hi", "s1", False) == "ok"
    assert gen_sup.await_count == 2

    gen_sup_timeout = AsyncMock(side_effect=LLMTaskTimeoutError("planner", "m", 5.0))
    monkeypatch.setattr(reply_supplement, "_generate_reply_supplement_once", gen_sup_timeout)
    with pytest.raises(LLMTaskTimeoutError):
        await reply_supplement.generate_reply_supplement(snapshot, "hi", "s1", False)
    assert gen_sup_timeout.await_count == 1

    monkeypatch.setattr(
        compaction,
        "_build_compaction_request",
        lambda *_a, **_kw: ResponseRequest(model_info=cast(Any, SimpleNamespace(name="m")), context_items=[]),
    )
    gen_comp = AsyncMock(side_effect=[ValueError("tool call forbidden"), "summary ok"])
    monkeypatch.setattr(compaction, "_generate_compaction_summary", gen_comp)
    old_msg = ContentContextMessage(
        raw_message=MessageSequence([TextComponent("hi")]),
        visible_text="hi",
        timestamp=datetime.now(),
    )
    summary = await build_context_summary(
        [old_msg], planner_snapshot=snapshot, previous_summary=None, recent_messages=[], session_id="s1"
    )
    assert summary.content == "summary ok"
    assert gen_comp.await_count == 2

    gen_comp_timeout = AsyncMock(side_effect=LLMTaskTimeoutError("planner", "m", 5.0))
    monkeypatch.setattr(compaction, "_generate_compaction_summary", gen_comp_timeout)
    with pytest.raises(LLMTaskTimeoutError):
        await build_context_summary(
            [old_msg], planner_snapshot=snapshot, previous_summary=None, recent_messages=[], session_id="s1"
        )
    assert gen_comp_timeout.await_count == 1


@pytest.mark.asyncio
async def test_focus_manager_syncs_pending_on_attach_and_locks_clear_context(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    manager = FocusModeManager()
    manager.is_enabled_for_session = lambda _sid, **_kw: True  # type: ignore[method-assign]
    manager.get_focus_scope_key = lambda _sid: "scope-sync"  # type: ignore[method-assign]

    pending_msg = SessionMessage(message_id="m-pend", timestamp=datetime.now(), platform="qq")
    built_history = SessionBackedMessage(
        raw_message=MessageSequence([TextComponent("hello")]),
        visible_text="hello",
        timestamp=pending_msg.timestamp,
        message_id="m-pend",
        original_message=pending_msg,
        source_kind="user",
    )
    fake_group = SimpleNamespace(
        scope_id="scope-sync",
        register_message=AsyncMock(),
        _store=SimpleNamespace(path=tmp_path / "x.json"),
        members={},
        entries=[],
    )

    async def fake_attach(rt: Any) -> Any:
        rt._focus_group = fake_group
        return fake_group

    manager.attach = fake_attach  # type: ignore[method-assign]
    runtime = SimpleNamespace(
        session_id="s1",
        chat_stream=SimpleNamespace(is_group_session=False),
        _focus_group=None,
        _internal_loop_task=None,
        _end_logical_turn=Mock(),
        message_cache=[pending_msg],
        _last_processed_index=0,
        _chat_history=[],
        _collect_pending_messages=Mock(),
        _clear_forced_turn_state=Mock(),
        _reasoning_engine=SimpleNamespace(
            _build_history_message=lambda _m: built_history,
            _insert_chat_history_message=lambda h: runtime._chat_history.append(h),
        ),
    )
    await manager._reconcile_member(cast(Any, runtime))
    assert runtime._chat_history == [built_history]
    fake_group.register_message.assert_awaited_once_with(runtime, pending_msg, built_history)

    # clear_context holds _lock during purge_session
    lock_states: list[bool] = []
    monkeypatch.setattr(
        FocusCheckpointStore,
        "purge_session",
        lambda *_a, **_kw: lock_states.append(manager._lock is not None and manager._lock.locked()),
    )
    await manager.clear_context("s1")
    assert lock_states == [True]


def test_messages_defer_pil_decode_and_expose_zero_decode_tool_call_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    guess_calls = 0

    def fail_or_count_guess(_data: bytes) -> str:
        nonlocal guess_calls
        guess_calls += 1
        return "png"

    monkeypatch.setattr(context_messages, "_guess_image_format", fail_or_count_guess)
    monkeypatch.setattr(context_messages, "_encode_image_for_context", lambda *_a, **_kw: ("png", "AAAA"))

    raw_png = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    msg = ContentContextMessage(
        raw_message=MessageSequence([ImageComponent(binary_data=raw_png), EmojiComponent(binary_data=raw_png)]),
        visible_text="img",
        timestamp=datetime.now(),
    )
    msg.to_context_item(enable_visual_message=False)
    assert guess_calls == 0

    def _select_all(items: List[ContextItem]) -> List[ContextItem]:
        return items

    @defer_context_image_encoding(_select_all)
    def build_and_drop_first() -> List[ContextItem]:
        kept = msg.to_context_item(enable_visual_message=True)
        dropped = msg.to_context_item(enable_visual_message=True)
        assert kept is not None and dropped is not None
        assert guess_calls == 0
        return [kept]

    build_and_drop_first()
    # Only the single retained item decoded its 2 components (2 calls instead of 4)
    assert guess_calls == 2

    # tool_call_refs does not trigger materialize_args()
    call_item = FunctionCallItem(
        meta=ContextItemMeta.create(logical_turn_id="t1", timestamp=datetime.now()),
        tool_call=ContextToolCall(call_id="c1", func_name="tool_search", args_json=b"{}"),
    )
    output_msg = ModelOutputContextMessage(output_item=call_item)
    with patch.object(ContextToolCall, "materialize_args", side_effect=AssertionError("must not decode args")):
        refs = output_msg.tool_call_refs
        assert [(r.call_id, r.func_name) for r in refs] == [("c1", "tool_search")]
        res_msg = ToolResultMessage(
            content='{"matched_tools":["echo"]}',
            timestamp=datetime.now(),
            tool_call_id="c1",
            logical_turn_id="t1",
            tool_name="tool_search",
        )
        ordered, _ = normalize_tool_result_order(
            [output_msg, ContentContextMessage(MessageSequence([TextComponent("gap")]), "gap", datetime.now()), res_msg]
        )
        assert [type(m) for m in ordered] == [ModelOutputContextMessage, ToolResultMessage, ContentContextMessage]
        assert _trim_history_to_context_target([output_msg, res_msg], target_context_count=5) == []
        group = object.__new__(FocusGroupRuntime)
        group.entries = [FocusContextEntry([output_msg], {"s1"}, 1)]
        group._active_batch = None
        group._post_messages = []
        assert len(group._closed_entries()[0].messages) == 2
        rt = object.__new__(MaisakaHeartFlowChatting)
        rt._extract_tool_search_matched_names = lambda _m: {"echo"}  # type: ignore[method-assign]
        assert rt._extract_visible_tool_search_discoveries([output_msg, res_msg]) == {"echo"}


@pytest.mark.asyncio
async def test_reply_any_sent_and_query_memory_no_fallback_and_tool_flags_and_preview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) CHAT-P2-18: query_memory does not silently issue fallback second search
    search_mock = AsyncMock(return_value=MemorySearchResult(success=True, hits=[]))
    monkeypatch.setattr(query_memory.memory_service, "search", search_mock)
    monkeypatch.setattr(
        query_memory.memory_service,
        "profile_admin",
        AsyncMock(return_value={"success": True, "person_id": "p-alice"}),
    )
    tool_ctx = BuiltinToolRuntimeContext(
        cast(Any, SimpleNamespace()),
        cast(
            Any,
            SimpleNamespace(
                session_id="s-mem",
                log_prefix="test",
                chat_stream=SimpleNamespace(platform="qq", user_id="u1", group_id="g1"),
            ),
        ),
    )
    q_res = await query_memory.handle_tool(
        tool_ctx,
        ToolInvocation(tool_name="query_memory", arguments={"query": "咖啡", "person_name": "Alice"}),
    )
    assert q_res.success is True
    assert search_mock.await_count == 1
    assert q_res.structured_content["primary_hit_count"] == 0

    # 2) CHAT-P3-08: plugin.enabled gates query_memory & query_person_profile
    monkeypatch.setattr(global_config.a_memorix.plugin, "enabled", False)
    monkeypatch.setattr(global_config.a_memorix.integration, "enable_memory_query_tool", True)
    monkeypatch.setattr(global_config.a_memorix.integration, "enable_person_profile_query_tool", True)
    assert _get_query_memory_tool_spec().enabled is False
    assert _get_query_person_profile_tool_spec().enabled is False

    # 3) CHAT-P3-09: build_memory_result_preview never calls result.to_dict()
    mem_result = MemorySearchResult(
        success=True,
        hits=[MemoryHit(content="x" * 3200)],
    )
    with patch.object(MemorySearchResult, "to_dict", side_effect=AssertionError("to_dict must not be called")):
        monkeypatch.setattr(memory_result_preview.tool_result_store, "save", lambda *_a: "res-1")
        preview = memory_result_preview.build_memory_result_preview(
            mem_result,
            "x" * 3200,
            session_id="s-mem",
            limit=5,
        )
        assert "res-1" in preview

    # 4) CHAT-P2-17: attachment_only handles supplement=None safely on send failure, and partial multi-segment preserves any_sent
    send_service = SimpleNamespace(_send_to_target_with_message=AsyncMock(return_value=None))
    target = SessionMessage(message_id="in-1", timestamp=datetime.now(), platform="qq")
    target.message_info = SimpleNamespace(
        user_info=SimpleNamespace(user_id="u1", user_nickname="U", user_cardname="U"),
        group_info=None,
    )  # type: ignore[assignment]
    reply_ctx = BuiltinToolRuntimeContext(
        cast(Any, SimpleNamespace()),
        cast(
            Any,
            SimpleNamespace(
                session_id="s-rep",
                log_prefix="test",
                chat_stream=SimpleNamespace(
                    platform="qq", account_id="bot", group_id="", user_id="u1", is_group_session=False
                ),
                _chat_history=[],
                _update_stage_status=Mock(),
                build_reply_history=Mock(),
                record_planner_reply=Mock(),
                _get_reply_context_by_id=lambda _id: None,
            ),
        ),
    )
    generation = ReplyGenerationResult(success=True, completion=LLMCompletionResult(response_text="正文"))
    monkeypatch.setattr(reply, "send_service", send_service)
    monkeypatch.setattr(reply, "get_bot_account", lambda *_: "bot")
    monkeypatch.setattr(reply, "is_bot_self", lambda *_a: False)
    monkeypatch.setattr(reply, "get_reply_extensions", lambda _: {})
    monkeypatch.setattr(reply, "_resolve_reply_quote", AsyncMock(return_value=(False, None)))
    monkeypatch.setattr(
        reply.replyer_manager,
        "get_replyer",
        lambda **_: SimpleNamespace(
            generate_reply_with_context=AsyncMock(return_value=(True, generation)),
        ),
    )
    monkeypatch.setattr(
        reply,
        "_invoke_before_post_process_hook",
        AsyncMock(
            return_value=(
                "正文",
                {
                    "skip_post_process": True,
                    "enable_splitter": False,
                    "enable_chinese_typo": False,
                },
            )
        ),
    )
    reply_ctx.post_process_reply_message_items_async = AsyncMock(
        return_value=[  # type: ignore[method-assign]
            PostProcessedReplyMessage(
                sequence=MessageSequence([ImageComponent(binary_hash="img-h")]), quote_previous=False
            ),
        ]
    )
    rep_res = await reply.execute_reply(
        reply_ctx,
        {"chat_anlyze": "发图", "msg_id": "in-1"},
        call_id="call-rep",
        target_message=target,
    )
    assert rep_res.success is False
    assert send_service._send_to_target_with_message.await_args.kwargs["raise_on_hook_abort"] is True

    partial_send = SimpleNamespace(
        _send_to_target_with_message=AsyncMock(
            side_effect=[SimpleNamespace(message_id="m-1", post_delivery_errors=[]), None]
        )
    )
    monkeypatch.setattr(reply, "send_service", partial_send)
    reply_ctx.post_process_reply_message_items_async = AsyncMock(
        return_value=[  # type: ignore[method-assign]
            PostProcessedReplyMessage(sequence=MessageSequence([TextComponent("第一段")]), quote_previous=False),
            PostProcessedReplyMessage(sequence=MessageSequence([TextComponent("第二段")]), quote_previous=False),
        ]
    )
    partial_res = await reply.execute_reply(
        reply_ctx,
        {"chat_anlyze": "分段", "msg_id": "in-1"},
        call_id="call-partial",
        target_message=target,
    )
    assert partial_res.success is True
    assert partial_res.metadata["sent_message_ids"] == ["m-1"]
    assert partial_res.structured_content["reply_segments"] == ["第一段"]

    # 5) CHAT-P3-04: tool_provider_types propagates into measure_request_sections
    captured_provider_types: list[tuple[str, ...]] = []

    def fake_measure(*_a: Any, **kwargs: Any) -> list[Any]:
        captured_provider_types.append(tuple(kwargs["tool_provider_types"]))
        return []

    monkeypatch.setattr(global_config.debug, "save_maisaka_reasoning", False)
    monkeypatch.setattr(chat_loop_module, "measure_request_sections", fake_measure)
    service = chat_loop_module.MaisakaChatLoopService("sys", "s-tools", False)
    monkeypatch.setattr(
        service,
        "_get_llm_chat_client",
        lambda _kind: SimpleNamespace(
            generate_response_with_context=AsyncMock(return_value=LLMResponseResult(model_name="m"))
        ),
    )
    mcp_tool = {"type": "function", "function": {"name": "search", "parameters": {"type": "object", "properties": {}}}}
    await service.chat_loop_step(
        [],
        preselected_history=([], "test"),
        tool_definitions=[mcp_tool],
        tool_provider_types=["mcp"],
    )
    assert captured_provider_types == [("mcp",)]

    router = FocusToolRouter(cast(Any, SimpleNamespace(members={})))
    spec_mcp = ToolSpec(
        name="search", description="s", provider_name="p", provider_type="mcp", metadata={"visibility": "visible"}
    )
    router.routes = {"search": SimpleNamespace(spec=spec_mcp, variants={})}  # type: ignore[dict-item]
    assert router.provider_types() == ["mcp"]
    assert len(router.definitions()) == 1


@pytest.mark.asyncio
async def test_focus_compact_preserves_quiet_session_and_handles_mixed_timestamps(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ts_old_aware = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)
    ts_old_naive = datetime(2026, 12, 6, 9, 0, 0)
    ts_new_naive = datetime(2026, 12, 6, 20, 0, 0)

    def make_backed(sid: str, msg_id: str, ts: datetime, text: str) -> SessionBackedMessage:
        orig = SessionMessage(message_id=msg_id, timestamp=ts, platform="qq")
        orig.session_id = sid
        return SessionBackedMessage(
            raw_message=MessageSequence([TextComponent(text)]),
            visible_text=text,
            timestamp=ts,
            message_id=msg_id,
            original_message=orig,
            source_kind="user",
        )

    active_old = make_backed("s-active", "m-shared-id", ts_old_aware, "old active")
    active_pre_summary = ContextSummaryMessage(content="active pre-focus summary", timestamp=ts_old_naive)
    active_kept = make_backed("s-active", "m-active-new", ts_new_naive, "new active")

    quiet_pre_summary = ContextSummaryMessage(content="quiet pre-focus summary", timestamp=ts_old_naive)
    quiet_pre_msg = make_backed("s-quiet", "m-shared-id", ts_old_naive, "quiet pre-focus")
    quiet_pre_internal = InternalContextMessage(
        raw_message=MessageSequence([TextComponent("quiet internal")]),
        visible_text="quiet internal",
        timestamp=ts_old_naive,
        source_kind="internal",
    )

    def make_member(sid: str, history: list[Any]) -> MaisakaHeartFlowChatting:
        member = object.__new__(MaisakaHeartFlowChatting)
        member.session_id = sid
        member.session_name = sid
        member._chat_history = list(history)
        member._trigger_trimmed_history_learning = AsyncMock()  # type: ignore[method-assign]
        return member

    monkeypatch.setattr(MaisakaHeartFlowChatting, "_max_context_tokens", property(lambda _self: 1000))
    monkeypatch.setattr(MaisakaHeartFlowChatting, "_max_context_size", property(lambda _self: 20))
    active_member = make_member("s-active", [active_pre_summary, active_old, active_kept])
    quiet_member = make_member("s-quiet", [quiet_pre_summary, quiet_pre_msg, quiet_pre_internal])

    batch_output = ModelOutputContextMessage(
        output_item=AssistantMessageItem(
            meta=ContextItemMeta.create(timestamp=ts_old_aware), parts=(ContextTextPart("ok"),)
        )
    )
    group = object.__new__(FocusGroupRuntime)
    group.scope_id = "scope-quiet-isolation"
    group._generation = 1
    group._closed = False
    group._cycle = 1
    group._run_id = "run-quiet"
    group._considered = {}
    group._pending = []
    group._sent = []
    group._store = FocusCheckpointStore(group.scope_id, tmp_path)
    group._set_stage = Mock()  # type: ignore[method-assign]
    group.members = {"s-active": active_member, "s-quiet": quiet_member}
    group.entries = [
        FocusContextEntry([active_old], {"s-active"}, 1),
        FocusContextEntry([batch_output], {"s-active", "s-quiet"}, 2),
        FocusContextEntry([active_kept], {"s-active"}, 3),
    ]
    group._service = cast(
        Any,
        SimpleNamespace(
            planner_request_snapshot=PlannerRequestSnapshot(
                ResponseRequest(model_info=cast(Any, SimpleNamespace(name="m")), context_items=[]), ()
            ),
            last_planner_prompt_tokens=9999,
        ),
    )
    monkeypatch.setattr(
        "src.maisaka.focus.group_runtime.process_chat_history_after_cycle",
        lambda *_a, **_kw: SimpleNamespace(removed_messages=[active_old, batch_output]),
    )
    monkeypatch.setattr(
        "src.maisaka.focus.group_runtime.build_context_summary",
        AsyncMock(return_value=ContextSummaryMessage(content="focus summary", timestamp=ts_old_aware)),
    )
    monkeypatch.setattr("src.maisaka.focus.group_runtime.emit_flow_step", AsyncMock())

    await group._compact()

    assert active_member._chat_history == [active_pre_summary, active_kept]
    assert quiet_member._chat_history == [quiet_pre_summary, quiet_pre_msg, quiet_pre_internal]


def _build_stop_runtime_stub(
    monkeypatch: pytest.MonkeyPatch,
    *,
    session_id: str,
    internal_loop_task: Optional[asyncio.Task[None]],
) -> tuple[MaisakaHeartFlowChatting, Mock, AsyncMock, AsyncMock, Mock]:
    runtime = object.__new__(MaisakaHeartFlowChatting)
    runtime.session_id = session_id
    runtime.log_prefix = "[test]"
    runtime._running = True
    runtime.stop_pending = False
    consume_mock = Mock()
    close_mock = AsyncMock()
    detach_mock = AsyncMock()
    remove_stage_mock = Mock()

    runtime._message_turn_scheduler = cast(Any, SimpleNamespace(close=Mock()))
    runtime._internal_loop_task = internal_loop_task
    runtime._fixed_message_debouncer = cast(Any, SimpleNamespace(consume=consume_mock))
    runtime._mark_message_turn_unscheduled = Mock()  # type: ignore[method-assign]
    runtime._cancel_deferred_message_turn_task = Mock()  # type: ignore[method-assign]
    runtime._cancel_wait_timeout_task = Mock()  # type: ignore[method-assign]
    runtime._cancel_trimmed_history_learning_task = AsyncMock()  # type: ignore[method-assign]
    runtime._stop_background_subagents = AsyncMock()  # type: ignore[method-assign]
    runtime._internal_turn_queue = asyncio.Queue()
    runtime._internal_turn_queue.put_nowait("message")
    runtime._tool_registry = cast(Any, SimpleNamespace(close=close_mock))

    monkeypatch.setattr("src.maisaka.runtime.focus_mode_manager.detach", detach_mock)
    monkeypatch.setattr("src.maisaka.runtime.remove_stage_status", remove_stage_mock)
    return runtime, consume_mock, close_mock, detach_mock, remove_stage_mock


@pytest.mark.asyncio
async def test_stop_runtime_runs_all_cleanup_and_logs_historical_loop_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failing_loop() -> None:
        raise RuntimeError("planner loop exploded")

    failed_task = asyncio.create_task(failing_loop())
    await asyncio.sleep(0)

    runtime, consume_mock, close_mock, detach_mock, remove_stage_mock = _build_stop_runtime_stub(
        monkeypatch,
        session_id="s-stop-crash",
        internal_loop_task=failed_task,
    )
    error_mock = Mock()
    monkeypatch.setattr("src.maisaka.runtime.logger.error", error_mock)

    await runtime._stop_runtime()

    assert runtime._internal_loop_task is None
    assert runtime.stop_pending is False
    assert runtime._internal_turn_queue.empty()
    error_mock.assert_called_once()
    assert "planner loop exploded" in str(error_mock.call_args.args[0])
    exc_info = error_mock.call_args.kwargs.get("exc_info")
    assert isinstance(exc_info, tuple) and isinstance(exc_info[1], RuntimeError)
    detach_mock.assert_awaited_once_with(runtime)
    consume_mock.assert_called_once()
    cast(Mock, runtime._mark_message_turn_unscheduled).assert_called_once()
    cast(Mock, runtime._cancel_deferred_message_turn_task).assert_called_once()
    cast(Mock, runtime._cancel_wait_timeout_task).assert_called_once()
    cast(AsyncMock, runtime._cancel_trimmed_history_learning_task).assert_awaited_once()
    cast(AsyncMock, runtime._stop_background_subagents).assert_awaited_once()
    close_mock.assert_awaited_once()
    remove_stage_mock.assert_called_once_with("s-stop-crash")


@pytest.mark.asyncio
async def test_stop_runtime_propagates_caller_cancellation_and_preserves_stop_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered_cleanup = asyncio.Event()

    async def slow_cancel_loop() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            entered_cleanup.set()
            await asyncio.Event().wait()
            raise

    loop_task = asyncio.create_task(slow_cancel_loop())
    await asyncio.sleep(0)

    runtime, _, close_mock, detach_mock, remove_stage_mock = _build_stop_runtime_stub(
        monkeypatch,
        session_id="s-stop-caller-cancel",
        internal_loop_task=loop_task,
    )

    stop_task = asyncio.create_task(runtime._stop_runtime())
    await entered_cleanup.wait()
    stop_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await stop_task

    assert runtime.stop_pending is True
    assert runtime._internal_loop_task is None
    detach_mock.assert_awaited_once_with(runtime)
    close_mock.assert_awaited_once()

    await runtime._stop_runtime()

    assert runtime.stop_pending is False
    assert runtime._internal_loop_task is None
    assert remove_stage_mock.call_count == 2


def test_focus_checkpoint_preserves_part_order_and_skips_complex_raw_refs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        context_messages,
        "_guess_image_format",
        lambda *_a, **_kw: pytest.fail("checkpoint save must not decode image bytes"),
    )
    monkeypatch.setattr(
        context_messages,
        "_encode_image_for_context",
        lambda *_a, **_kw: pytest.fail("checkpoint save must not transcode image bytes"),
    )
    ts = datetime(2026, 12, 6, 12, 0, 0)
    mixed = ContentContextMessage(
        raw_message=MessageSequence(
            [
                TextComponent("前面文字"),
                ImageComponent(binary_hash="hash-cat", content="橘猫", binary_data=b"raw-cat"),
                TextComponent("后面文字"),
                ImageComponent(binary_hash="hash-raw", content="", binary_data=b"raw-unrecognized"),
            ]
        ),
        visible_text="前面文字 橘猫 后面文字",
        timestamp=ts,
        source_kind="user",
    )
    orig_complex = SessionMessage(message_id="m-complex", timestamp=ts, platform="qq")
    orig_complex.raw_message = MessageSequence(
        [
            ImageComponent(binary_hash="hash-should-not-leak", content="隐藏图", binary_data=b"secret-img"),
            ForwardNodeComponent([ForwardComponent("张三", "m-node", [TextComponent("转发正文")])]),
        ]
    )
    complex_msg = ComplexSessionMessage.from_complex_session_message(
        orig_complex,
        planner_prefix="[张三]: ",
        visible_text="[合并转发]",
        source_kind="user",
    )
    assert complex_msg is not None

    store = FocusCheckpointStore("scope-order", tmp_path)
    store.save(
        [FocusContextEntry([mixed, complex_msg], {"s1"}, 1)],
        {
            "sequence": 1,
            "considered": {},
            "seen": [],
            "wait_until": None,
            "wait_session_id": None,
            "consecutive_waits": 0,
        },
    )
    raw_json = store.path.read_text(encoding="utf-8")
    assert "[图片，识别中.....]" not in raw_json
    assert "hash-should-not-leak" not in raw_json

    loaded = store.load()
    restored_mixed, restored_complex = loaded["entries"][0].messages
    mixed_texts = [part.text for part in restored_mixed.to_context_item().parts]
    assert mixed_texts == [
        "前面文字",
        "[图片 hash-cat] 橘猫",
        "后面文字",
        "[图片 hash-raw] image",
    ]
    complex_texts = [part.text for part in restored_complex.to_context_item().parts]
    assert len(complex_texts) == 1
    assert "hash-should-not-leak" not in complex_texts[0]
    assert "转发正文" in complex_texts[0]
