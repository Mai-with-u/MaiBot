"""监控持久化、取消和广播顺序。"""

from typing import Any, Dict, List
import asyncio
import pytest
import threading

from src.maisaka.monitor import event_store, events as monitor_events


@pytest.mark.asyncio
async def test_monitor_cancel_after_commit_keeps_broadcasting(monkeypatch: pytest.MonkeyPatch) -> None:
    committed = threading.Event()
    release = threading.Event()
    sent: List[int] = []

    def record(event: str, data: Dict[str, Any]) -> Dict[str, Any]:
        if data["event_id"] == 2:
            committed.set()
            assert release.wait(3)
        return data

    async def send(event: str, data: Dict[str, Any]) -> None:
        sent.append(data["event_id"])

    monkeypatch.setattr(event_store, "record_monitor_event", record)
    monkeypatch.setattr(monitor_events, "_send_monitor_event", send)
    await monitor_events._persist_and_broadcast("flow.step", [{"event_id": 1}])
    second = asyncio.create_task(monitor_events._persist_and_broadcast("flow.step", [{"event_id": 2}]))
    try:
        assert await asyncio.to_thread(committed.wait, 1)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
    finally:
        release.set()

    await monitor_events._persist_and_broadcast("flow.step", [{"event_id": 3}, {"event_id": 5}])
    assert sent == [1, 2, 3, 5]


@pytest.mark.asyncio
async def test_monitor_slow_send_does_not_block_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    sending = asyncio.Event()
    release = asyncio.Event()
    committed = threading.Event()
    sent: List[int] = []

    def record(event: str, data: Dict[str, Any]) -> Dict[str, Any]:
        if data["event_id"] == 2:
            committed.set()
        return data

    async def send(event: str, data: Dict[str, Any]) -> None:
        if data["event_id"] == 1:
            sending.set()
            await release.wait()
        sent.append(data["event_id"])

    monkeypatch.setattr(event_store, "record_monitor_event", record)
    monkeypatch.setattr(monitor_events, "_send_monitor_event", send)
    first = asyncio.create_task(monitor_events._persist_and_broadcast("flow.step", [{"event_id": 1}]))
    await asyncio.wait_for(sending.wait(), timeout=1)
    second = asyncio.create_task(monitor_events._persist_and_broadcast("flow.step", [{"event_id": 2}]))
    try:
        assert await asyncio.to_thread(committed.wait, 1)
        assert sent == []
    finally:
        release.set()
        await asyncio.gather(first, second)
    assert sent == [1, 2]


@pytest.mark.asyncio
async def test_monitor_stage_snapshot_does_not_wait_for_sqlite(monkeypatch: pytest.MonkeyPatch) -> None:
    writing = threading.Event()
    release = threading.Event()
    sent: List[str] = []

    def record(event: str, data: Dict[str, Any]) -> Dict[str, Any]:
        writing.set()
        assert release.wait(3)
        return {**data, "event_id": 1}

    async def send(event: str, data: Dict[str, Any]) -> None:
        sent.append(event)

    monkeypatch.setattr(event_store, "record_monitor_event", record)
    monkeypatch.setattr(monitor_events, "_send_monitor_event", send)
    monkeypatch.setattr(monitor_events, "_enrich_session_identity", lambda data: data)
    pending = asyncio.create_task(monitor_events._broadcast("flow.step", {"session_id": "s"}))
    try:
        assert await asyncio.to_thread(writing.wait, 1)
        await asyncio.wait_for(monitor_events._broadcast("stage.snapshot", {"session_id": "s"}), timeout=1)
        assert sent == ["stage.snapshot"]
    finally:
        release.set()
        await pending
    assert sent == ["stage.snapshot", "flow.step"]


@pytest.mark.asyncio
async def test_planner_snapshot_omits_messages_and_detail_and_uses_direct_attrs(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.llm_models.payload_content.native_tool import NativeToolCallSummary
    from src.maisaka.monitor.planner_delta import PlannerDeltaEncoder, project_planner_snapshot

    assert not hasattr(monitor_events, "_extract_text_content")
    assert not hasattr(monitor_events, "_serialize_message")
    assert not hasattr(monitor_events, "_serialize_messages")

    captured: List[tuple[str, Dict[str, Any]]] = []

    async def fake_broadcast(event: str, data: Dict[str, Any]) -> None:
        captured.append((event, data))

    monkeypatch.setattr(monitor_events, "_broadcast", fake_broadcast)
    await monitor_events.emit_planner_snapshot(
        event_type="planner.finalized",
        session_id="s1",
        cycle_id=1,
        run_id="run-1",
        planner_request_messages=[{"role": "user", "content": "hidden"}],
        planner_selected_history_count=2,
        planner_tool_count=1,
        planner_content="ok",
        planner_reasoning="",
        planner_tool_calls=[],
        planner_native_tool_calls=[
            NativeToolCallSummary(
                tool_type="web_search",
                call_id="nc-1",
                status="completed",
                action_type="search",
                details=["q1"],
                source_count=3,
            )
        ],
        planner_prompt_tokens=10,
        planner_completion_tokens=5,
        planner_total_tokens=15,
        planner_duration_ms=10.0,
        tools=[
            {
                "tool_name": "reply",
                "tool_call_id": "tc-1",
                "detail": {
                    "output_text": "回复正文",
                    "metrics": {"model_name": "model-x"},
                    "request_messages": [{"huge": "blob"}],
                },
            }
        ],
    )

    event_name, payload = captured[0]
    assert event_name == "planner.finalized"
    assert "messages" not in payload["request"]
    assert payload["planner"]["native_tool_calls"] == [
        {
            "tool_type": "web_search",
            "call_id": "nc-1",
            "status": "completed",
            "action_type": "search",
            "details": ["q1"],
            "source_count": 3,
        }
    ]
    tool_entry = payload["tools"][0]
    assert "detail" not in tool_entry
    assert tool_entry["reply_text"] == "回复正文"
    assert tool_entry["model_name"] == "model-x"

    # 新结构已裁剪，project_planner_snapshot 直接原样返回；旧账本格式仍兼容裁剪。
    clean_payload = {**payload, "event_id": 1}
    assert project_planner_snapshot(clean_payload) is clean_payload

    legacy_payload = {
        "session_id": "s1",
        "run_id": "run-1",
        "cycle_id": 2,
        "event_id": 2,
        "request": {"messages": [{"role": "user"}], "tool_count": 1},
        "tools": [{"tool_name": "reply", "detail": {"output_text": "旧回复", "extra": 1}}],
    }
    encoder = PlannerDeltaEncoder()
    encoded = encoder.encode({"domain": "maisaka_monitor", "event": "planner.finalized", "data": legacy_payload})
    assert "messages" not in encoded["data"]["request"]
    assert "detail" not in encoded["data"]["tools"][0]
    assert encoded["data"]["tools"][0]["reply_text"] == "旧回复"


def test_message_payload_warns_on_errors_and_runtime_mixin_uses_direct_session_name(monkeypatch, tmp_path) -> None:
    import logging
    from datetime import datetime
    from src.chat.message_receive.message import SessionMessage
    from src.common.data_models.message_component_data_model import ImageComponent, MessageSequence, ReplyComponent
    from src.maisaka.display import prompt_preview_logger as logger_module
    from src.maisaka.display.runtime_mixin import MaisakaRuntimeDisplayMixin
    from src.maisaka.monitor import message_payload

    warnings: List[str] = []
    monkeypatch.setattr(message_payload, "resolve_enable_visual_planner", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(message_payload.logger, "warning", lambda msg, **_kw: warnings.append(str(msg)))

    msg = SessionMessage(message_id="m1", timestamp=datetime.now(), platform="qq")
    msg.raw_message = MessageSequence([ImageComponent(binary_hash="h1"), ReplyComponent(target_message_id=" src-1 ")])
    media = message_payload.build_monitor_message_media(msg, log_prefix="[test]")
    assert media[0]["default_original"] is False
    assert warnings and "boom" in warnings[0]
    preview = message_payload.build_monitor_reply_preview(
        msg,
        find_source_message_by_id=lambda _id: None,
        build_source_content=lambda _m: "",
    )
    assert preview is not None and preview["message_id"] == "src-1"

    class _DummyDisplay(MaisakaRuntimeDisplayMixin):
        def __init__(self) -> None:
            self.session_id = "sid-1"
            self.session_name = "测试群聊"
            self.log_prefix = "[测试]"
            self._max_internal_rounds = 1
            self._chat_history = []

        def _get_effective_reply_frequency(self) -> float:
            return 1.0

        @staticmethod
        def _format_reply_frequency_for_display(frequency: float) -> str:
            return "1.0"

    display = _DummyDisplay()
    monkeypatch.setattr(logging.getLogger(), "handlers", logging.getLogger().handlers)
    from src.maisaka.display import runtime_mixin as rm_module
    monkeypatch.setattr(rm_module.global_config.debug, "show_maisaka_thinking", True)
    printed: List[Any] = []
    monkeypatch.setattr(rm_module.console, "print", lambda panel: printed.append(panel))
    display._render_context_usage_panel(cycle_id=1)
    assert printed and "测试群聊" in str(printed[0].renderable.renderables[0])

    # _trim_overflow 使用滞回余量且不传递 force=True
    chat_dir = tmp_path / "preview" / "chat"
    chat_dir.mkdir(parents=True)
    for i in range(6):
        (chat_dir / f"{1000 + i}.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(logger_module.PromptPreviewLogger, "_get_max_preview_groups_per_chat", classmethod(lambda cls: 4))
    monkeypatch.setattr(logger_module.PromptPreviewLogger, "_ensure_image_index", classmethod(lambda cls: None))
    persist_calls: List[Any] = []
    monkeypatch.setattr(
        logger_module.PromptPreviewLogger,
        "_persist_image_index",
        classmethod(lambda cls, *, force=False: persist_calls.append(force)),
    )
    logger_module.PromptPreviewLogger._trim_overflow(chat_dir)
    assert sorted(p.name for p in chat_dir.iterdir()) == ["1002.json", "1003.json", "1004.json", "1005.json"]
    assert persist_calls == [False]
