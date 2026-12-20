"""Hook 短路、after_process 二进制回填、RPC 取消与熔断器半开释放。"""

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional, Sequence, cast
from unittest.mock import AsyncMock

from sqlalchemy import Table
from sqlalchemy.orm import sessionmaker
from sqlmodel import Session, create_engine

import asyncio
import hashlib

import pytest

from src.chat.message_receive.bot import ChatBot
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import (
    ImageComponent,
    MessageSequence,
    VoiceComponent,
)
from src.common.database import database
from src.common.database.database_model import BinaryData
from src.common.utils.utils_file import FileUtils
from src.plugin_runtime.host.circuit_breaker import CircuitBreaker
from src.plugin_runtime.host.component_registry import ComponentRegistry
from src.plugin_runtime.host.event_dispatcher import EventDispatcher
from src.plugin_runtime.host.hook_dispatcher import HookDispatchResult, HookDispatcher
from src.plugin_runtime.host.message_utils import PluginMessageUtils
from src.plugin_runtime.host.rpc_server import RPCServer
from src.plugin_runtime.host.supervisor import PluginRunnerSupervisor
from src.plugin_runtime.transport.base import Connection, TransportServer
from src.services import send_service


def _session_with_image(
    binary_data: bytes, binary_hash: str = "cleared-image-hash"
) -> tuple[SessionMessage, ImageComponent]:
    component = ImageComponent(binary_hash=binary_hash, content="[图片：猫]", binary_data=binary_data)
    message = SessionMessage(message_id="msg-1", timestamp=datetime(2026, 1, 1), platform="qq")
    message.message_info = MessageInfo(user_info=UserInfo(user_id="user-1", user_nickname="用户"))
    message.raw_message = MessageSequence([component])
    message.session_id = "session-1"
    message.account_id = "bot-1"
    message.processed_plain_text = "[图片：猫]"
    message.received_at = datetime(2026, 1, 1, 0, 0, 1)
    message.file_source = {"origin": "adapter"}
    return message, component


def _runtime_manager(has_handlers: bool, hook_result: HookDispatchResult | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        has_hook_handlers=lambda hook_name: has_handlers,
        invoke_hook=AsyncMock(return_value=hook_result),
    )


@pytest.mark.asyncio
async def test_after_process_without_handlers_skips_serialize(monkeypatch: pytest.MonkeyPatch) -> None:
    """0 插件时不序列化，已清空的图片字节保持为空。"""

    def fail_serialize(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise AssertionError("serialize_session_message should not be called")

    monkeypatch.setattr("src.chat.message_receive.bot.serialize_session_message", fail_serialize)
    monkeypatch.setattr(PluginMessageUtils, "_session_message_to_dict", staticmethod(fail_serialize))
    monkeypatch.setattr(
        ChatBot,
        "_get_runtime_manager",
        staticmethod(lambda: _runtime_manager(False)),
    )
    message, component = _session_with_image(b"")
    result, returned = await ChatBot()._invoke_message_hook("chat.receive.after_process", message)

    assert result.hook_name == "chat.receive.after_process"
    assert result.modified is False
    assert returned is message
    assert component.binary_data == b""


def test_cleared_image_binary_is_not_reread_from_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """已清空的 binary_data 禁止逆向读盘回填。"""

    def fail_db(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("cleared binary_data must not be reloaded from disk")

    monkeypatch.setattr("src.common.database.database.get_db_session", fail_db)
    message, component = _session_with_image(b"")
    payload = PluginMessageUtils._session_message_to_dict(
        message,
        include_binary_data=True,
        reload_cleared_binary=False,
    )

    assert component.binary_data == b""
    raw_message = payload.get("raw_message")
    assert raw_message is not None
    assert "binary_data_base64" not in raw_message[0]


@pytest.mark.asyncio
async def test_after_process_modified_message_is_returned_and_unmodified_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有插件真正改写 after_process 时返回新消息；未改写时保持原对象。"""

    message, _component = _session_with_image(b"")
    payload = dict(PluginMessageUtils._session_message_to_dict(message, include_binary_data=False))
    payload["processed_plain_text"] = "插件改写"
    modified = HookDispatchResult(
        hook_name="chat.receive.after_process",
        kwargs={"message": payload},
        modified=True,
    )
    monkeypatch.setattr(
        ChatBot,
        "_get_runtime_manager",
        staticmethod(lambda: _runtime_manager(True, modified)),
    )
    _result, returned = await ChatBot()._invoke_message_hook("chat.receive.after_process", message)
    assert returned is not message
    assert returned.processed_plain_text == "插件改写"
    assert returned.received_at == message.received_at
    assert returned.file_source == message.file_source

    untouched = HookDispatchResult(
        hook_name="chat.receive.after_process",
        kwargs={"message": payload},
        modified=False,
    )
    monkeypatch.setattr(
        ChatBot,
        "_get_runtime_manager",
        staticmethod(lambda: _runtime_manager(True, untouched)),
    )
    _result, same = await ChatBot()._invoke_message_hook("chat.receive.after_process", message)
    assert same is message
    assert message.processed_plain_text == "[图片：猫]"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [None, {"message_id": 1, "platform": "qq"}])
async def test_invalid_hook_message_stops_delivery_and_inbound_processing(
    monkeypatch: pytest.MonkeyPatch, invalid: Any
) -> None:
    message, _ = _session_with_image(b"image")
    result = HookDispatchResult("send_service.before_send", kwargs={"message": invalid}, modified=True)
    runtime = _runtime_manager(True, result)
    monkeypatch.setattr(send_service, "_get_runtime_manager", lambda: runtime)
    monkeypatch.setattr(send_service, "get_platform_io_manager", lambda: pytest.fail("不能继续投递原消息"))
    with pytest.raises(ValueError):
        await send_service._send_via_platform_io(
            message, typing=False, set_reply=False, reply_message_id=None, storage_message=True, show_log=False
        )

    result.hook_name = "chat.receive.before_process"
    monkeypatch.setattr(ChatBot, "_get_runtime_manager", staticmethod(lambda: runtime))
    with pytest.raises(ValueError):
        await ChatBot()._invoke_message_hook(result.hook_name, message)


@pytest.mark.asyncio
async def test_send_hook_keeps_message_for_option_changes_and_explicit_abort(monkeypatch: pytest.MonkeyPatch) -> None:
    message, _ = _session_with_image(b"image")
    result = HookDispatchResult("send_service.before_send", kwargs={"typing": True}, modified=True)
    monkeypatch.setattr(send_service, "_get_runtime_manager", lambda: _runtime_manager(True, result))
    options, same = await send_service._invoke_send_hook(result.hook_name, message)
    assert same is message
    assert options.kwargs == {"typing": True}

    result.kwargs = {"message": None}
    result.aborted = True
    result.abort_reason = "取消投递"
    aborted, same = await send_service._invoke_send_hook(result.hook_name, message)
    assert same is message
    assert aborted.aborted and aborted.abort_reason == "取消投递"


@pytest.mark.asyncio
async def test_send_request_cancellation_clears_pending() -> None:
    """CancelledError 必须清掉 pending future 与诊断元数据。"""

    server = RPCServer(transport=cast(TransportServer, SimpleNamespace()), host_version="1.0.0")
    server._connection = cast(Optional[Connection], SimpleNamespace(is_closed=False))

    async def _enqueue(_conn: object, _data: bytes, *, deadline: Optional[float] = None) -> None:
        _ = deadline
        return None

    server._enqueue_send = _enqueue  # type: ignore[method-assign]
    task = asyncio.create_task(server.send_request("plugin.ping", plugin_id="demo.plugin", timeout_ms=5000))
    for _ in range(50):
        if server._pending_requests:
            break
        await asyncio.sleep(0)
    else:
        raise AssertionError("send_request did not register a pending request")

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert server._pending_requests == {}
    assert server._pending_request_metadata == {}


def _open_then_half_open(breaker: CircuitBreaker) -> None:
    permit = breaker.try_acquire("demo.plugin", "demo.plugin.handler", "hook:demo.hook")
    assert permit.allowed
    breaker.record_failure(permit, "boom")
    breaker._states["demo.plugin"].opened_until = 0.0


@pytest.mark.asyncio
async def test_half_open_cancelled_probe_does_not_stick(monkeypatch: pytest.MonkeyPatch) -> None:
    """half_open 探测被取消后，下一次 try_acquire 不能被 inflight 永久锁死。"""

    breaker = CircuitBreaker(failure_threshold=1, base_cooldown_sec=1.0)
    monkeypatch.setattr("src.plugin_runtime.host.hook_dispatcher.get_plugin_circuit_breaker", lambda: breaker)
    monkeypatch.setattr("src.plugin_runtime.host.event_dispatcher.get_plugin_circuit_breaker", lambda: breaker)
    _open_then_half_open(breaker)

    registry = ComponentRegistry()
    registry.register_component(
        "on_hook",
        "HOOK_HANDLER",
        "demo.plugin",
        {"hook": "demo.hook", "mode": "blocking"},
    )

    async def _cancelled(*_args: object, **_kwargs: object) -> None:
        raise asyncio.CancelledError

    supervisor = SimpleNamespace(
        group_name="builtin",
        component_registry=registry,
        invoke_plugin=_cancelled,
    )
    with pytest.raises(asyncio.CancelledError):
        await HookDispatcher().invoke_hook(
            "demo.hook",
            supervisors=cast(Optional[Sequence[PluginRunnerSupervisor]], [supervisor]),
            payload={},
        )

    retried = breaker.try_acquire("demo.plugin", "demo.plugin.handler", "hook:demo.hook")
    assert retried.allowed
    assert retried.half_open
    breaker.release_permit(retried)

    event_registry = ComponentRegistry()
    event_registry.register_component(
        "on_event",
        "EVENT_HANDLER",
        "demo.plugin",
        {"event_type": "on_message", "intercept_message": True},
    )
    _open_then_half_open(breaker)
    with pytest.raises(asyncio.CancelledError):
        await EventDispatcher(event_registry).dispatch_event("on_message", cast(PluginRunnerSupervisor, supervisor))

    retried_event = breaker.try_acquire("demo.plugin", "demo.plugin.on_event", "event:on_message")
    assert retried_event.allowed
    assert retried_event.half_open


def test_dispatcher_and_runtime_manager_report_hook_handlers() -> None:
    """has_hook_handlers 对 0 订阅者返回 False，运行时管理器聚合分发器结果。"""

    from src.plugin_runtime.integration import PluginRuntimeManager

    dispatcher = HookDispatcher(lambda: [])
    assert dispatcher.has_hook_handlers("chat.receive.after_process") is False

    manager = PluginRuntimeManager()
    seen: list[str] = []

    def _has(hook_name: str) -> bool:
        seen.append(hook_name)
        return True

    manager._hook_dispatcher.has_hook_handlers = _has  # type: ignore[method-assign]
    assert manager.has_hook_handlers("chat.receive.after_process") is True
    assert seen == ["chat.receive.after_process"]


@pytest.mark.asyncio
async def test_process_voice_component_clears_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """语音转写完成并落盘写入索引后丢掉原始字节。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'voice_test.db'}")
    cast(Table, cast(Any, BinaryData).__table__).create(engine)
    monkeypatch.setattr(database, "initialize_database", lambda: None)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(engine, class_=Session, autoflush=False))
    monkeypatch.setenv("MAIBOT_INSTANCE_DIR", str(tmp_path))

    async def _transcribe(voice_bytes: bytes) -> str:
        assert voice_bytes == b"voice-bytes"
        return "你好"

    monkeypatch.setattr("src.common.utils.utils_voice.get_voice_text", _transcribe)
    message = SessionMessage(message_id="voice-1", timestamp=datetime(2026, 1, 1), platform="qq")
    component = VoiceComponent(binary_hash="stale-hash", binary_data=b"voice-bytes")
    try:
        text = await message.process_voice_component(component)
        expected_hash = hashlib.sha256(b"voice-bytes").hexdigest()

        assert text == "[语音: 你好]"
        assert component.binary_data == b""
        assert component.binary_hash == expected_hash
        assert FileUtils.read_voice(expected_hash) == b"voice-bytes"
    finally:
        engine.dispose()
