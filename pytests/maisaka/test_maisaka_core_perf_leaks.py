"""Maisaka 主循环上下文、视觉水合、工具表与监控落盘的性能回归。"""

from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Iterator, cast
from unittest.mock import patch

import asyncio
import gc
import json
import weakref

import pytest
from sqlalchemy import Table, create_engine, event
from sqlalchemy.orm import class_mapper
from sqlmodel import Session, SQLModel

from src.chat.message_receive.message import SessionMessage
from src.common.data_models.message_component_data_model import ImageComponent, MessageSequence, TextComponent
from src.common.database.database_model import Images, MaisakaMonitorEventRecord
from src.core.tooling import ToolRegistry, ToolSpec
from src.maisaka.context.messages import ContentContextMessage
from src.maisaka.memory.heuristic_injector import HeuristicMemoryRecallState, heuristic_memory_injector
from src.maisaka.monitor.event_store import record_monitor_event
from src.maisaka.monitor.message_payload import build_monitor_message_media
from src.maisaka.context.messages import has_llm_context_content
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.maisaka.visual.chat_history_refresher import (
    _MONITOR_PENDING_IMAGE_REFRESHERS,
    register_monitor_image_placeholder_refresh,
)
from src.maisaka.visual.deferred_images import VisualByteCache
from src.maisaka import chat_loop_service as chat_loop_module
from src.maisaka.context import messages as context_messages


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
        raw_message=MessageSequence([
            TextComponent(text),
            ImageComponent(binary_hash="perf-image", content="", binary_data=binary_data),
        ]),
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
    media = build_monitor_message_media(cast(
        SessionMessage, SimpleNamespace(raw_message=SimpleNamespace(components=[image])),
    ))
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
