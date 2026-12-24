"""入站并发限制、去重和重投边界。"""

from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock, Mock

import asyncio

import pytest

from src.chat.heart_flow import heartflow_message_processor as processor
from src.chat.message_receive import bot
from src.platform_io.dedupe import mark_inbound_consumed
from src.platform_io.manager import InboundBusyError, InboundDispatcher, PlatformIOManager
from src.platform_io.types import DriverKind, InboundMessageEnvelope, RouteBinding, RouteKey
from src.plugin_runtime.host.supervisor import PluginRunnerSupervisor, _MessageGatewayRuntimeState
from src.plugin_runtime.protocol.envelope import Envelope, MessageType
from src.plugin_runtime.protocol.errors import ErrorCode

ROUTE = RouteKey("qq", "bot")
DRIVER = "gateway:adapter:gateway"


def _inbound(message_id: Optional[str]) -> InboundMessageEnvelope:
    return InboundMessageEnvelope(ROUTE, DRIVER, DriverKind.PLUGIN, external_message_id=message_id)


def _manager(dispatch: InboundDispatcher, limit: int = 1) -> PlatformIOManager:
    manager = PlatformIOManager(max_inbound_tasks=limit)
    manager.receive_route_table.bind(RouteBinding(ROUTE, DRIVER, DriverKind.PLUGIN))
    manager.set_inbound_dispatcher(dispatch)
    return manager


@pytest.mark.asyncio
async def test_inbound_limit_rejects_burst_without_reserving_ids(monkeypatch):
    gate = asyncio.Event()
    now = 0
    monkeypatch.setattr("src.platform_io.dedupe.time", SimpleNamespace(monotonic=lambda: now))

    async def dispatch(_: InboundMessageEnvelope) -> None:
        await gate.wait()

    manager = _manager(dispatch, limit=2)
    first = asyncio.create_task(manager.accept_inbound(_inbound("first")))
    unkeyed = asyncio.create_task(manager.accept_inbound(_inbound(None)))
    await asyncio.sleep(0)
    now += 600  # 在途键不能被 TTL 淘汰，重复投递需等待首次处理结果。
    duplicate = asyncio.create_task(manager.accept_inbound(_inbound("first")))
    await asyncio.sleep(0)
    assert not any(task.done() for task in (first, unkeyed, duplicate))
    for index in range(1000):
        with pytest.raises(InboundBusyError):
            await manager.accept_inbound(_inbound(str(index)))
    assert len(manager._inbound_dispatch_tasks) == 2
    gate.set()
    assert await asyncio.gather(first, unkeyed, duplicate) == [True, True, False]
    assert not await manager.accept_inbound(_inbound("first"))
    assert await manager.accept_inbound(_inbound("0"))
    now += 600
    assert await manager.accept_inbound(_inbound("first"))


@pytest.mark.asyncio
async def test_cancelled_rpc_keeps_commit_and_confirms_before_followup() -> None:
    started = asyncio.Event()
    commit = asyncio.Event()
    followup = asyncio.Event()
    calls = 0

    async def dispatch(_: InboundMessageEnvelope) -> None:
        nonlocal calls
        calls += 1
        started.set()
        await commit.wait()
        mark_inbound_consumed()
        await followup.wait()

    manager = _manager(dispatch)
    first = asyncio.create_task(manager.accept_inbound(_inbound("id")))
    await started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    retry = asyncio.create_task(manager.accept_inbound(_inbound("id")))
    await asyncio.sleep(0)
    assert not retry.done()
    commit.set()
    assert not await asyncio.wait_for(retry, 1)
    assert calls == 1 and len(manager._inbound_dispatch_tasks) == 1
    followup.set()
    await asyncio.gather(*manager._inbound_dispatch_tasks)


@pytest.mark.asyncio
async def test_concurrent_duplicates_retry_together_on_failed_commit() -> None:
    commit = asyncio.Event()

    async def dispatch(_: InboundMessageEnvelope) -> None:
        await commit.wait()
        raise OSError("write failed")

    manager = _manager(dispatch)
    submissions = [asyncio.create_task(manager.accept_inbound(_inbound("id"))) for _ in range(2)]
    await asyncio.sleep(0)
    assert len(manager._inbound_dispatch_tasks) == 1
    commit.set()
    results = await asyncio.gather(*submissions, return_exceptions=True)
    assert all(isinstance(result, InboundBusyError) for result in results)
    manager.set_inbound_dispatcher(AsyncMock())
    assert await manager.accept_inbound(_inbound("id"))


@pytest.mark.asyncio
async def test_gateway_reports_busy_via_back_pressure(monkeypatch):
    gate = asyncio.Event()
    async def dispatch(_: InboundMessageEnvelope) -> None:
        await gate.wait()

    manager = _manager(dispatch)
    first = asyncio.create_task(manager.accept_inbound(_inbound("first")))
    await asyncio.sleep(0)
    monkeypatch.setattr("src.plugin_runtime.host.supervisor.get_platform_io_manager", lambda: manager)
    supervisor = object.__new__(PluginRunnerSupervisor)
    state = _MessageGatewayRuntimeState(ready=True, platform="qq", account_id="bot")
    supervisor._message_gateway_states = {"adapter": {"gateway": state}}
    gateway = SimpleNamespace(
        name="gateway", full_name="adapter:gateway", supports_receive=True, platform="qq", protocol="test"
    )
    monkeypatch.setattr(supervisor, "_resolve_message_gateway_entry", lambda *_: gateway)
    monkeypatch.setattr(supervisor, "_evaluate_inbound_adapter_policy", lambda *_: {})
    monkeypatch.setattr(
        "src.plugin_runtime.host.supervisor.PluginMessageUtils._build_session_message_from_dict",
        Mock(return_value=SimpleNamespace()),
    )
    monkeypatch.setattr(supervisor, "_attach_inbound_route_metadata", lambda *_: None)
    request = Envelope(
        request_id=1,
        message_type=MessageType.REQUEST,
        plugin_id="adapter",
        payload={
            "gateway_name": "gateway",
            "message": {
                "message_id": "other",
                "platform": "qq",
                "account_id": "bot",
                "scope": None,
            },
        },
    )
    response = await supervisor._handle_route_message(request)
    assert response.error is not None and response.error["code"] == ErrorCode.E_BACK_PRESSURE.value
    gate.set()
    assert await first
    state.ready = False
    response = await supervisor._handle_route_message(request)
    assert response.error is not None and response.error["code"] == ErrorCode.E_BACK_PRESSURE.value
    state.ready = True
    response = await supervisor._handle_route_message(request)
    assert response.payload["accepted"] is True
    manager.clear_inbound_dispatcher()
    response = await supervisor._handle_route_message(request)
    assert response.error is not None and response.error["code"] == ErrorCode.E_BACK_PRESSURE.value


@pytest.mark.asyncio
async def test_storage_failure_allows_retry_but_post_commit_failure_does_not(monkeypatch):
    log = Mock()
    monkeypatch.setattr("src.platform_io.manager.logger.exception", log)
    chat = SimpleNamespace(
        chat_stream=SimpleNamespace(is_group_session=False),
        register_message=AsyncMock(side_effect=RuntimeError("after commit")),
    )
    monkeypatch.setattr(processor.heartflow_manager, "get_or_create_heartflow_chat", AsyncMock(return_value=chat))
    monkeypatch.setattr(processor.chat_pause_state, "is_paused", lambda *_: False)
    store = AsyncMock(side_effect=[RuntimeError("before commit"), None])
    monkeypatch.setattr(processor.MessageUtils, "store_message_to_db_async", store)
    message = Mock(
        message_id="id",
        session_id="session",
        platform="qq",
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id="user", user_nickname="name"), group_info=None),
    )

    async def dispatch(_: InboundMessageEnvelope) -> None:
        await processor.HeartFCMessageReceiver().process_message(message)

    manager = _manager(dispatch)
    with pytest.raises(InboundBusyError):
        await manager.accept_inbound(_inbound("id"))
    assert await manager.accept_inbound(_inbound("id"))
    await asyncio.sleep(0)
    assert not await manager.accept_inbound(_inbound("id"))
    assert store.await_count == 2
    chat.register_message.assert_awaited_once()
    assert log.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [processor.ChatPausedError, processor.HeartflowPolicyDeniedError])
async def test_receive_only_sessions_still_store_messages(monkeypatch, reason):
    monkeypatch.setattr(processor.heartflow_manager, "get_or_create_heartflow_chat", AsyncMock(side_effect=reason))
    store = AsyncMock()
    monkeypatch.setattr(processor.MessageUtils, "store_message_to_db_async", store)
    monkeypatch.setattr("src.services.memory_flow_service.memory_automation_service.on_incoming_message", AsyncMock())
    monkeypatch.setattr(processor.chat_manager, "get_session_name", lambda _: "test")
    monkeypatch.setattr(processor.Person, "has_unchanged_registration", lambda **_: True)
    message = Mock(
        message_id="id",
        session_id="session",
        platform="qq",
        processed_plain_text="text",
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id="user", user_nickname="name"), group_info=None),
    )
    await processor.HeartFCMessageReceiver().process_message(message)
    store.assert_awaited_once_with(message)


@pytest.mark.asyncio
async def test_executed_command_is_not_replayed_after_storage_error(monkeypatch):
    instance = bot.ChatBot.__new__(bot.ChatBot)
    message = Mock(
        message_id="id",
        session_id="session",
        platform="qq",
        processed_plain_text="/test",
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id="user"), additional_config={}),
    )
    execute = AsyncMock(return_value=(True, "ok", 1))
    command = SimpleNamespace(name="test", plugin_name="plugin", permission="all")
    monkeypatch.setattr(bot.component_query_service, "find_command_by_text", lambda _: (execute, {}, command))
    monkeypatch.setattr(bot.component_query_service, "get_plugin_config", lambda _: {})
    monkeypatch.setattr(bot, "is_command_target_allowed", lambda _: True)
    monkeypatch.setattr(bot, "get_command_text", lambda _: "/test")
    monkeypatch.setattr(bot, "is_command_disabled", lambda _: False)
    monkeypatch.setattr(bot, "can_use_plugin", lambda *args, **kwargs: True)
    hook = SimpleNamespace(aborted=False, kwargs={})
    monkeypatch.setattr(instance, "_invoke_message_hook", AsyncMock(return_value=(hook, message)))
    store = AsyncMock(side_effect=RuntimeError("write"))
    monkeypatch.setattr(bot.MessageUtils, "store_message_to_db_async", store)

    async def dispatch(envelope: InboundMessageEnvelope) -> None:
        _, result, proceed = await instance._process_commands(message)
        await instance._handle_command_processing_result(message, result, proceed)

    manager = _manager(dispatch)
    assert await manager.accept_inbound(_inbound("id"))
    await asyncio.gather(*manager._inbound_dispatch_tasks, return_exceptions=True)
    store.assert_awaited_once_with(message)
    assert not await manager.accept_inbound(_inbound("id"))
    execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_stop_waits_for_write_and_cleans_up_even_before_dispatch_starts(monkeypatch):
    started = asyncio.Event()
    finish = asyncio.Event()

    async def write(_) -> None:
        started.set()
        await finish.wait()

    monkeypatch.setattr(processor.MessageUtils, "store_message_to_db_async", write)

    async def dispatch(_: InboundMessageEnvelope) -> None:
        await processor.store_inbound_message(Mock())

    manager = _manager(dispatch)
    pending = asyncio.create_task(manager.accept_inbound(_inbound("id")))
    await asyncio.sleep(0)
    await manager.stop()
    with pytest.raises(InboundBusyError):
        await pending
    assert not manager._inbound_dispatch_tasks
    assert not manager._inbound_pending_keys
    await manager.start()
    pending = asyncio.create_task(manager.accept_inbound(_inbound("id")))
    await started.wait()
    shutdown = asyncio.create_task(manager.stop())
    await asyncio.sleep(0)
    with pytest.raises(InboundBusyError):
        await manager.accept_inbound(_inbound("another"))
    await asyncio.sleep(0)
    assert not shutdown.done()
    finish.set()
    await shutdown
    assert await pending
    assert not manager._inbound_dispatch_tasks
    assert not manager._inbound_pending_keys


@pytest.mark.asyncio
async def test_stopped_runtime_during_storage_is_refetched_for_register_and_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale_chat = SimpleNamespace(
        _running=True,
        stop_pending=False,
        chat_stream=SimpleNamespace(is_group_session=False),
        register_message=AsyncMock(side_effect=AssertionError("旧运行时已停止时不应再调用 register_message")),
    )
    fresh_chat = SimpleNamespace(
        _running=True,
        stop_pending=False,
        chat_stream=SimpleNamespace(is_group_session=False),
        register_message=AsyncMock(),
    )

    get_chat = AsyncMock(side_effect=[stale_chat, fresh_chat])
    monkeypatch.setattr(processor.heartflow_manager, "get_or_create_heartflow_chat", get_chat)
    monkeypatch.setattr(processor.chat_pause_state, "is_paused", lambda *_: False)

    async def store_and_stop_old(_msg: object) -> None:
        stale_chat._running = False
        stale_chat.stop_pending = True

    monkeypatch.setattr(processor.MessageUtils, "store_message_to_db_async", store_and_stop_old)
    on_incoming = AsyncMock()
    monkeypatch.setattr("src.services.memory_flow_service.memory_automation_service.on_incoming_message", on_incoming)
    monkeypatch.setattr(processor.chat_manager, "get_session_name", lambda _: "test")
    monkeypatch.setattr(processor.Person, "has_unchanged_registration", lambda **_: True)

    message = Mock(
        message_id="msg-1",
        session_id="session-1",
        platform="qq",
        processed_plain_text="hello",
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id="user", user_nickname="nick"), group_info=None),
    )
    await processor.HeartFCMessageReceiver().process_message(message)

    assert get_chat.await_count == 2
    fresh_chat.register_message.assert_awaited_once_with(message)
    on_incoming.assert_awaited_once_with(message)


@pytest.mark.asyncio
async def test_concurrent_runtime_stop_during_register_refetches_and_handles_policy_denial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    concurrent_stopped_chat = SimpleNamespace(
        _running=True,
        stop_pending=False,
        chat_stream=SimpleNamespace(is_group_session=False),
    )

    async def fail_on_stop(_msg: object) -> None:
        concurrent_stopped_chat._running = False
        raise RuntimeError("聊天运行时已停止")

    concurrent_stopped_chat.register_message = AsyncMock(side_effect=fail_on_stop)
    get_chat = AsyncMock(side_effect=[concurrent_stopped_chat, processor.HeartflowPolicyDeniedError("blocked")])
    monkeypatch.setattr(processor.heartflow_manager, "get_or_create_heartflow_chat", get_chat)
    monkeypatch.setattr(processor.chat_pause_state, "is_paused", lambda *_: False)
    monkeypatch.setattr(processor.MessageUtils, "store_message_to_db_async", AsyncMock())
    on_incoming = AsyncMock()
    monkeypatch.setattr("src.services.memory_flow_service.memory_automation_service.on_incoming_message", on_incoming)
    monkeypatch.setattr(processor.chat_manager, "get_session_name", lambda _: "test")
    monkeypatch.setattr(processor.Person, "has_unchanged_registration", lambda **_: True)

    message = Mock(
        message_id="msg-2",
        session_id="session-2",
        platform="qq",
        processed_plain_text="hello",
        message_info=SimpleNamespace(user_info=SimpleNamespace(user_id="user", user_nickname="nick"), group_info=None),
    )
    await processor.HeartFCMessageReceiver().process_message(message)

    assert get_chat.await_count == 2
    on_incoming.assert_awaited_once_with(message)


def test_deduplicator_ordered_dict_and_platform_io_dead_code_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.platform_io import dedupe as dedupe_module
    from src.platform_io.drivers.base import PlatformIODriver
    from src.platform_io.route_key_factory import RouteKeyFactory
    from src.platform_io.types import DeliveryStatus

    now = 100.0
    monkeypatch.setattr(dedupe_module.time, "monotonic", lambda: now)
    deduper = dedupe_module.MessageDeduplicator(ttl_seconds=10.0, max_entries=2)
    assert not hasattr(deduper, "_expire_heap")
    assert deduper.mark_seen("a") is True
    now += 1.0
    assert deduper.mark_seen("b") is True
    assert deduper.mark_seen("a") is False
    now += 1.0
    assert deduper.mark_seen("c") is True
    assert deduper.has_seen("a") is False
    assert deduper.has_seen("b") is True
    now += 15.0
    assert deduper.has_seen("b") is False
    assert deduper.has_seen("c") is False

    assert not hasattr(DeliveryStatus, "PENDING")
    assert not hasattr(RouteKey, "to_dedupe_scope")
    assert not hasattr(RouteKeyFactory, "from_platform")
    assert not hasattr(PlatformIODriver, "emit_inbound")
    assert not hasattr(PlatformIOManager, "build_route_key_from_message_dict")
