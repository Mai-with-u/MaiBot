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
from src.plugin_runtime.host.api_registry import APIRegistry
from src.plugin_runtime.host.circuit_breaker import CircuitBreaker, get_plugin_circuit_breaker
from src.plugin_runtime.host.component_registry import ComponentRegistry
from src.plugin_runtime.host.event_dispatcher import EventDispatcher
from src.plugin_runtime.host.hook_dispatcher import HookDispatchResult, HookDispatcher
from src.plugin_runtime.host.message_utils import PluginMessageUtils
from src.plugin_runtime.host.rpc_server import RPCServer
from src.plugin_runtime.host.supervisor import PluginRunnerSupervisor
from src.plugin_runtime.protocol.envelope import (
    ComponentDeclaration,
    Envelope,
    MessageType,
    RegisterPluginPayload,
    UnregisterPluginPayload,
)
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


@pytest.mark.asyncio
async def test_register_plugin_prevalidates_atomically_and_resets_circuit_breaker() -> None:
    """插件注册预校验失败时不污染旧组件/API/授权，成功注册或注销后重置熔断状态。"""

    supervisor = PluginRunnerSupervisor()
    plugin_id = "demo.atomic"
    breaker = get_plugin_circuit_breaker()
    breaker.reset_plugin(plugin_id)
    try:
        valid_payload = RegisterPluginPayload(
            plugin_id=plugin_id,
            capabilities_required=["config.get_plugin"],
            components=[
                ComponentDeclaration(
                    name="cmd", component_type="COMMAND", plugin_id=plugin_id, metadata={"command_pattern": "^/ping$"}
                ),
                ComponentDeclaration(name="api_v1", component_type="API", plugin_id=plugin_id, metadata={"version": "1"}),
            ],
        )
        ok_resp = await supervisor._handle_register_plugin(
            Envelope(
                request_id=1,
                message_type=MessageType.REQUEST,
                method="plugin.register_components",
                plugin_id=plugin_id,
                payload=valid_payload.model_dump(),
            )
        )
        assert ok_resp.error is None and ok_resp.payload["accepted"] is True

        for _ in range(3):
            permit = breaker.try_acquire(plugin_id, f"{plugin_id}.cmd", "hook:test")
            breaker.record_failure(permit, "boom")
        assert plugin_id in breaker.get_plugin_statuses()

        # 构造一个含非法组件声明（重复 REPLY_EXTENSION）的二次注册包，验证预校验失败后旧组件、API 和授权保持不变。
        invalid_payload = RegisterPluginPayload(
            plugin_id=plugin_id,
            capabilities_required=["send_text"],
            components=[
                ComponentDeclaration(name="rep", component_type="REPLY_EXTENSION", plugin_id=plugin_id, metadata={}),
                ComponentDeclaration(name="rep", component_type="REPLY_EXTENSION", plugin_id=plugin_id, metadata={}),
                ComponentDeclaration(name="api_v2", component_type="API", plugin_id=plugin_id, metadata={"version": "2"}),
            ],
        )
        fail_resp = await supervisor._handle_register_plugin(
            Envelope(
                request_id=2,
                message_type=MessageType.REQUEST,
                method="plugin.register_components",
                plugin_id=plugin_id,
                payload=invalid_payload.model_dump(),
            )
        )
        assert fail_resp.error is not None
        assert supervisor.component_registry.get_component(f"{plugin_id}.cmd") is not None
        assert supervisor.api_registry.get_api(plugin_id, "api_v1") is not None
        assert supervisor.api_registry.get_api(plugin_id, "api_v2") is None
        assert supervisor.authorization_manager.check_capability(plugin_id, "config.get_plugin")

        # 再次合法注册及显式注销均会清理该插件熔断态。
        ok_resp2 = await supervisor._handle_register_plugin(
            Envelope(
                request_id=3,
                message_type=MessageType.REQUEST,
                method="plugin.register_components",
                plugin_id=plugin_id,
                payload=valid_payload.model_dump(),
            )
        )
        assert ok_resp2.error is None
        assert plugin_id not in breaker.get_plugin_statuses()

        for _ in range(3):
            permit = breaker.try_acquire(plugin_id, f"{plugin_id}.cmd", "hook:test")
            breaker.record_failure(permit, "boom")
        assert plugin_id in breaker.get_plugin_statuses()
        unreg_resp = await supervisor._handle_unregister_plugin(
            Envelope(
                request_id=4,
                message_type=MessageType.REQUEST,
                method="plugin.unregister",
                plugin_id=plugin_id,
                payload=UnregisterPluginPayload(plugin_id=plugin_id, reason="test").model_dump(),
            )
        )
        assert unreg_resp.error is None
        assert plugin_id not in breaker.get_plugin_statuses()
    finally:
        breaker.reset_plugin(plugin_id)


@pytest.mark.asyncio
async def test_update_message_gateway_state_rolls_back_driver_on_concurrent_unregister(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """消息网关挂载期间遭遇并发注销，await 返回后必须复核身份并立刻回滚驱动。"""

    supervisor = PluginRunnerSupervisor()
    plugin_id = "demo.gateway"
    reg_payload = RegisterPluginPayload(
        plugin_id=plugin_id,
        plugin_type="adapter",
        components=[
            ComponentDeclaration(
                name="gw",
                component_type="MESSAGE_GATEWAY",
                plugin_id=plugin_id,
                metadata={"platform": "qq", "protocol": "onebot", "route_type": "duplex"},
            )
        ],
    )
    reg_resp = await supervisor._handle_register_plugin(
        Envelope(
            request_id=1,
            message_type=MessageType.REQUEST,
            method="plugin.register_components",
            plugin_id=plugin_id,
            payload=reg_payload.model_dump(),
        )
    )
    assert reg_resp.error is None

    in_register = asyncio.Event()
    unregistered_drivers: list[tuple[str, str]] = []

    async def fake_register_driver(*_args: object, **_kwargs: object) -> None:
        in_register.set()
        await asyncio.sleep(0.05)

    async def fake_unregister_driver(pid: str, gateway_name: str) -> None:
        unregistered_drivers.append((pid, gateway_name))

    monkeypatch.setattr(supervisor, "_register_message_gateway_driver", fake_register_driver)
    monkeypatch.setattr(supervisor, "_unregister_message_gateway_driver", fake_unregister_driver)

    state_task = asyncio.create_task(
        supervisor._handle_update_message_gateway_state(
            Envelope(
                request_id=2,
                message_type=MessageType.REQUEST,
                method="plugin.update_message_gateway_state",
                plugin_id=plugin_id,
                payload={"gateway_name": "gw", "ready": True, "platform": "qq"},
            )
        )
    )
    await asyncio.wait_for(in_register.wait(), timeout=2.0)

    unreg_task = asyncio.create_task(
        supervisor._handle_unregister_plugin(
            Envelope(
                request_id=3,
                message_type=MessageType.REQUEST,
                method="plugin.unregister",
                plugin_id=plugin_id,
                payload=UnregisterPluginPayload(plugin_id=plugin_id, reason="unload").model_dump(),
            )
        )
    )
    state_resp, unreg_resp = await asyncio.gather(state_task, unreg_task)
    assert unreg_resp.error is None
    assert state_resp.error is not None
    assert (plugin_id, "gw") in unregistered_drivers
    assert plugin_id not in supervisor._message_gateway_states


def test_replace_plugin_dynamic_apis_skips_offlined_and_bounds_tombstones() -> None:
    """重复替换动态 API 不得覆盖既有 offline_reason 或重复累加下线数，且墓碑受 LRU 上限裁剪。"""

    registry = APIRegistry(max_offline_tombstones=2)
    registry.replace_plugin_dynamic_apis(
        "demo",
        [
            ComponentDeclaration(name="a", component_type="API", plugin_id="demo", metadata={}),
            ComponentDeclaration(name="b", component_type="API", plugin_id="demo", metadata={}),
            ComponentDeclaration(name="c", component_type="API", plugin_id="demo", metadata={}),
        ],
    )
    _, offlined_first = registry.replace_plugin_dynamic_apis(
        "demo",
        [ComponentDeclaration(name="b", component_type="API", plugin_id="demo", metadata={})],
        offline_reason="first-reason",
    )
    assert offlined_first == 2

    # 再次刷新，已下线的 a/c 不应被重新计数或覆写原因。
    _, offlined_second = registry.replace_plugin_dynamic_apis(
        "demo",
        [ComponentDeclaration(name="b", component_type="API", plugin_id="demo", metadata={})],
        offline_reason="second-reason",
    )
    assert offlined_second == 0
    offlined_a = registry.get_api("demo", "a", enabled_only=False)
    assert offlined_a is not None
    assert offlined_a.offline_reason == "first-reason"

    # 再下线 b，触发 max_offline_tombstones=2 的 LRU 淘汰（最早下线的 a 被驱逐）。
    _, offlined_third = registry.replace_plugin_dynamic_apis("demo", [], offline_reason="third-reason")
    assert offlined_third == 1
    assert registry.get_api("demo", "a", enabled_only=False) is None
    assert len(registry.get_apis(plugin_id="demo", enabled_only=False)) == 2


def test_loader_purges_pep420_namespace_subpackages_and_failed_imports(tmp_path: Path) -> None:
    """purge_plugin_modules 须清理 PEP 420 命名空间子包，且失败导入必须彻底清理。"""
    import sys
    from src.plugin_runtime.runner.plugin_loader import PluginLoader

    plugin_dir = tmp_path / "ns_plugin"
    ns_dir = plugin_dir / "ns_pkg"
    ns_dir.mkdir(parents=True)
    (plugin_dir / "_manifest.json").write_text(
        '{"manifest_version":2,"id":"demo.ns","name":"NS","version":"1.0.0",'
        '"description":"ns","author":{"name":"MaiBot","url":"https://example.com"},'
        '"license":"GPL-v3.0-or-later","urls":{"repository":"https://example.com/repo"},'
        '"host_application":{"min_version":"1.0.0","max_version":"9.9.9"},'
        '"sdk":{"min_version":"2.0.0","max_version":"9.9.9"},'
        '"capabilities":[],"i18n":{"default_locale":"zh-CN","supported_locales":["zh-CN"]}}',
        encoding="utf-8",
    )
    (plugin_dir / "plugin.py").write_text("from . import ns_pkg\nraise RuntimeError('import boom')\n", encoding="utf-8")

    loader = PluginLoader(host_version="1.0.0")
    candidates, _ = loader.discover_candidates([str(tmp_path)])
    with pytest.raises(RuntimeError, match="import boom"):
        loader.load_candidate("demo.ns", candidates["demo.ns"])

    safe_name = loader._build_safe_module_name("demo.ns")
    assert safe_name not in sys.modules
    assert f"{safe_name}.ns_pkg" not in sys.modules


@pytest.mark.asyncio
async def test_runner_cold_inspect_acquires_lock_and_reload_recovers_on_load_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """冷加载配置检视持有生命周期锁且仅匹配目标插件；reload 时 load_candidate 异常不跳过回滚。"""
    from src.plugin_runtime.runner.runner_main import PluginActivationStatus, PluginRunner

    target_dir = tmp_path / "plug_a"
    other_dir = tmp_path / "plug_b"
    target_dir.mkdir()
    other_dir.mkdir()
    (target_dir / "_manifest.json").write_text(
        '{"manifest_version":2,"id":"demo.a","name":"A","version":"1.0.0",'
        '"description":"a","author":{"name":"MaiBot","url":"https://example.com"},'
        '"license":"GPL-v3.0-or-later","urls":{"repository":"https://example.com/repo"},'
        '"host_application":{"min_version":"1.0.0","max_version":"9.9.9"},'
        '"sdk":{"min_version":"2.0.0","max_version":"9.9.9"},'
        '"capabilities":[],"i18n":{"default_locale":"zh-CN","supported_locales":["zh-CN"]}}',
        encoding="utf-8",
    )
    (target_dir / "plugin.py").write_text("def create_plugin():\n    return object()\n", encoding="utf-8")
    (other_dir / "_manifest.json").write_text("invalid json", encoding="utf-8")
    (other_dir / "plugin.py").write_text("", encoding="utf-8")

    runner = PluginRunner("unused", "token", [str(tmp_path)])
    await runner._lifecycle_lock.acquire()
    task = asyncio.create_task(
        runner._handle_inspect_plugin_config(
            Envelope(
                request_id=1,
                message_type=MessageType.REQUEST,
                method="plugin.inspect_config",
                plugin_id="demo.a",
                payload={"use_provided_config": True, "config_data": {}},
            )
        )
    )
    await asyncio.sleep(0.02)
    assert not task.done()
    runner._lifecycle_lock.release()
    resp = await asyncio.wait_for(task, timeout=2.0)
    assert resp.error is None and resp.payload["success"] is True

    # _reload_plugins_by_ids 遇 load_candidate 异常必须记入 failed_plugins 并执行回滚。
    monkeypatch.setattr(runner._loader, "load_candidate", lambda *_args, **_kwargs: (_ for _ in ()).throw(SyntaxError("bad")))
    result = await runner._reload_plugins_by_ids(["demo.a"], reason="test")
    assert result.success is False
    assert "SyntaxError" in result.failed_plugins["demo.a"]

    # 未注册成功前不调用 on_unload；schema 方法异常不再被静默吞掉。
    class _BrokenSchemaPlugin:
        def get_webui_config_schema(self, **_kwargs: object) -> dict:
            raise ValueError("schema broken")

    unloaded_called = False

    async def _fail_on_unload(_meta: object) -> None:
        nonlocal unloaded_called
        unloaded_called = True

    monkeypatch.setattr(runner, "_invoke_plugin_on_unload", _fail_on_unload)
    monkeypatch.setattr(runner, "_deactivate_plugin", AsyncMock())
    monkeypatch.setattr(runner._loader, "purge_plugin_modules", lambda *_args: [])
    candidate = runner._loader.discover_candidate_for_plugin([str(tmp_path)], "demo.a")[0]
    assert candidate is not None
    meta = SimpleNamespace(
        plugin_id="demo.a",
        plugin_dir=str(target_dir),
        instance=_BrokenSchemaPlugin(),
        manifest=candidate[1],
        version="1.0.0",
        load_error="",
        config_error="",
    )
    with pytest.raises(ValueError, match="schema broken"):
        runner._get_plugin_config_schema(meta)  # type: ignore[arg-type]

    monkeypatch.setattr(runner, "_bootstrap_plugin", AsyncMock(return_value=True))
    monkeypatch.setattr(runner, "_register_plugin", AsyncMock(return_value=False))
    status = await runner._activate_plugin(meta)  # type: ignore[arg-type]
    assert status == PluginActivationStatus.FAILED
    assert unloaded_called is False
