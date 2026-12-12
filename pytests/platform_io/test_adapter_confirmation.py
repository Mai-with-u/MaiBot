"""长轮询只能越过已确认的消息，临时错误从原游标重试。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, cast
from unittest.mock import AsyncMock, Mock

from maibot_sdk import PluginContext

import asyncio
import logging

import pytest

from src.platform_io.dedupe import mark_inbound_consumed
from src.platform_io.manager import PlatformIOManager
from src.platform_io.types import DriverKind, InboundMessageEnvelope, RouteBinding, RouteKey
from src.plugin_runtime.host.message_utils import PluginMessageUtils
from src.plugin_runtime.host.supervisor import PluginRunnerSupervisor, _MessageGatewayRuntimeState
from src.plugin_runtime.protocol.envelope import Envelope, MessageType
from src.plugin_runtime.protocol.errors import ErrorCode, RPCError
from src.plugins.built_in.telegram_adapter import plugin as telegram
from src.plugins.built_in.telegram_adapter.storage import AdapterStore
from src.plugins.built_in.weixin_clawbot_adapter import connection as weixin
from src.plugins.built_in.weixin_clawbot_adapter.plugin import WeixinClawbotPlugin


@pytest.mark.asyncio
async def test_telegram_offset_waits_for_host_commit_and_retries_failed_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = PlatformIOManager()
    name = telegram.GATEWAY_NAME
    route = RouteKey("telegram", "123")
    manager.receive_route_table.bind(RouteBinding(route, f"gateway:adapter:{name}", DriverKind.PLUGIN))
    started, commit, followup = asyncio.Event(), asyncio.Event(), asyncio.Event()
    attempts = []

    async def dispatch(envelope: InboundMessageEnvelope) -> None:
        attempts.append(envelope.external_message_id)
        started.set()
        await commit.wait()
        if len(attempts) == 1:
            raise OSError("transaction rolled back")
        mark_inbound_consumed()
        await followup.wait()

    manager.set_inbound_dispatcher(dispatch)
    monkeypatch.setattr("src.plugin_runtime.host.supervisor.get_platform_io_manager", lambda: manager)
    supervisor = object.__new__(PluginRunnerSupervisor)
    supervisor._message_gateway_states = {"adapter": {name: _MessageGatewayRuntimeState(
        ready=True, platform="telegram", account_id="123"
    )}}
    gateway = SimpleNamespace(
        name=name, full_name=f"adapter:{name}", supports_receive=True, platform="telegram", protocol="test"
    )
    monkeypatch.setattr(supervisor, "_resolve_message_gateway_entry", lambda *_: gateway)
    monkeypatch.setattr(supervisor, "_evaluate_inbound_adapter_policy", lambda *_: {})
    supervisor._message_gateway = Mock(build_session_message=PluginMessageUtils._build_session_message_from_dict)

    async def route_message(**payload: Any) -> bool:
        request = Envelope(request_id=1, message_type=MessageType.REQUEST, plugin_id="adapter", payload=payload)
        response = await supervisor._handle_route_message(request)
        if response.error:
            raise RPCError.from_dict(response.error)
        return response.payload["accepted"]

    store = AdapterStore(tmp_path / "telegram.sqlite3")
    await store.save_offset("123", 41)
    adapter = telegram.TelegramAdapterPlugin()
    adapter._store = store
    adapter.set_plugin_config({})
    adapter._set_context(cast(PluginContext, SimpleNamespace(
        paths=SimpleNamespace(runtime_dir=tmp_path), logger=logging.getLogger("test.telegram"),
        gateway=SimpleNamespace(update_state=AsyncMock(return_value=True), route_message=route_message),
        chat=SimpleNamespace(get_all_streams=AsyncMock(return_value=[])),
    )))
    offsets = []

    async def call(method: str, params: Dict[str, Any] | None = None) -> Any:
        if method == "getMe":
            return {"id": 123, "username": "bot"}
        if method == "getWebhookInfo":
            return {}
        assert method == "getUpdates" and params
        offsets.append(params["offset"])
        if len(offsets) == 3:
            raise asyncio.CancelledError
        return [{"update_id": 41, "message": {
            "message_id": 7, "date": 1770000000, "text": "hello",
            "chat": {"type": "private", "id": 9}, "from": {"id": 9, "first_name": "Ada"},
        }}]

    monkeypatch.setattr(telegram, "TelegramClient", Mock(return_value=SimpleNamespace(call=call, close=AsyncMock())))
    monkeypatch.setattr(telegram.asyncio, "sleep", AsyncMock())
    worker = asyncio.create_task(adapter._run())
    try:
        await asyncio.wait_for(started.wait(), 3)
        assert await store.offset("123") == 41
        commit.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker, 3)
        assert offsets == [41, 41, 42]
        assert attempts == ["9:7", "9:7"]
        assert await store.failed_update("123", 41) is None
        assert await store.offset("123") == 42
        assert len(manager._inbound_dispatch_tasks) == 1
    finally:
        commit.set()
        followup.set()
        worker.cancel()
        await asyncio.gather(worker, *manager._inbound_dispatch_tasks, return_exceptions=True)
        store.close()


@pytest.mark.asyncio
async def test_weixin_poll_retries_only_the_unconfirmed_tail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = WeixinClawbotPlugin()
    adapter.set_plugin_config({})
    route = AsyncMock(side_effect=[True, RPCError(ErrorCode.E_TIMEOUT), False])
    adapter._set_context(cast(PluginContext, SimpleNamespace(
        paths=SimpleNamespace(data_dir=tmp_path), logger=logging.getLogger("test.weixin"),
        gateway=SimpleNamespace(update_state=AsyncMock(return_value=True), route_message=route),
    )))
    account = adapter.make_connection(0)
    account.store.state.update(token="test", account_id="bot", cursor="initial")
    msgs = [
        {"from_user_id": "user", "message_id": mid, "item_list": [{"type": 1, "text_item": {"text": "hi"}}]}
        for mid in ("1", "2")
    ]
    batch = {"msgs": msgs, "get_updates_buf": "next"}
    updates = AsyncMock(side_effect=[batch, batch, asyncio.CancelledError()])
    monkeypatch.setattr(weixin, "Client", Mock(return_value=SimpleNamespace(updates=updates, close=AsyncMock())))
    monkeypatch.setattr(weixin.asyncio, "sleep", AsyncMock())
    with pytest.raises(asyncio.CancelledError):
        await account.run(login=False)
    assert [call.args[0] for call in updates.await_args_list] == ["initial", "initial", "next"]
    assert [call.kwargs["dedupe_key"] for call in route.await_args_list] == ["bot:user:1", "bot:user:2", "bot:user:2"]
