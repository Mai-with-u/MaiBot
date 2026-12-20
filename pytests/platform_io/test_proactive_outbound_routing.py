from datetime import datetime
from types import SimpleNamespace
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock, Mock

import pytest

from src.chat.message_receive.chat_manager import BotChatSession, chat_manager
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.mai_message_data_model import GroupInfo, MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import MessageSequence, TextComponent
from src.platform_io import (
    DeliveryReceipt,
    DeliveryStatus,
    DriverDescriptor,
    DriverKind,
    PlatformIOManager,
    RouteBinding,
    RouteKey,
    RouteKeyFactory,
)
from src.platform_io import manager as platform_io_manager_module
from src.platform_io.drivers.base import PlatformIODriver
from src.platform_io.drivers.legacy_driver import LegacyPlatformDriver
from src.platform_io.drivers.plugin_driver import PluginPlatformDriver
from src.plugin_runtime.protocol.envelope import Envelope, InvokeResultPayload, MessageType
from src.services import send_service


class _DummyPluginSendDriver(PlatformIODriver):
    def __init__(
        self,
        driver_id: str,
        *,
        platform: str = "qq",
        account_id: Optional[str] = None,
        scope: Optional[str] = None,
        plugin_id: str = "demo.adapter",
    ) -> None:
        super().__init__(
            DriverDescriptor(
                driver_id=driver_id,
                kind=DriverKind.PLUGIN,
                platform=platform,
                account_id=account_id,
                scope=scope,
                plugin_id=plugin_id,
            )
        )
        self.sent_messages: list[tuple[SessionMessage, RouteKey]] = []

    async def send_message(
        self,
        message: SessionMessage,
        route_key: RouteKey,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> DeliveryReceipt:
        del metadata
        self.sent_messages.append((message, route_key))
        return DeliveryReceipt(
            internal_message_id=message.message_id,
            route_key=route_key,
            status=DeliveryStatus.SENT,
            driver_id=self.driver_id,
            driver_kind=self.descriptor.kind,
            external_message_id=f"ext-{message.message_id}",
        )


def _build_proactive_group_message(
    message_id: str = "proactive-1",
    *,
    platform: str = "qq",
    group_id: str = "10001",
    account_id: Optional[str] = None,
    scope: Optional[str] = None,
    session_id: str = "",
) -> SessionMessage:
    msg = SessionMessage(message_id=message_id, timestamp=datetime.now(), platform=platform)
    msg.account_id = account_id
    msg.scope = scope
    msg.session_id = session_id
    msg.message_info = MessageInfo(
        user_info=UserInfo(user_id="bot", user_nickname="Mai"),
        group_info=GroupInfo(group_id=group_id, group_name="测试群"),
        additional_config={},
    )
    msg.raw_message = MessageSequence([TextComponent("早安")])
    msg.processed_plain_text = "早安"
    return msg


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result, status, external_id",
    [
        (False, DeliveryStatus.FAILED, None),
        ({"success": False, "error": "发送被拒绝"}, DeliveryStatus.FAILED, None),
        (True, DeliveryStatus.SENT, None),
        (None, DeliveryStatus.SENT, None),
        (" msg-1 ", DeliveryStatus.SENT, "msg-1"),
        ({"success": True, "external_message_id": "msg-2", "metadata": {"echo": 1}}, DeliveryStatus.SENT, "msg-2"),
    ],
)
async def test_gateway_delivery_uses_handler_result(
    result: Any, status: DeliveryStatus, external_id: Optional[str]
) -> None:
    response = Envelope(
        request_id=1,
        message_type=MessageType.RESPONSE,
        payload=InvokeResultPayload(success=True, result=result).model_dump(),
    )
    supervisor = Mock(invoke_message_gateway=AsyncMock(return_value=response))
    driver = PluginPlatformDriver("gateway", "qq", supervisor, "send", supports_send=True, plugin_id="demo.adapter")
    receipt = await driver.send_message(_build_proactive_group_message("msg"), driver.descriptor.route_key)
    assert receipt.status == status
    assert receipt.external_message_id == external_id
    assert bool(receipt.error) == (status == DeliveryStatus.FAILED)
    if isinstance(result, dict):
        assert receipt.metadata == result.get("metadata", {})
        assert receipt.error == result.get("error")


@pytest.mark.asyncio
async def test_proactive_message_without_account_id_routes_to_unique_plugin_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = PlatformIOManager()
    plugin_driver = _DummyPluginSendDriver(
        "gateway:napcat:main",
        platform="qq",
        account_id="123456",
        scope="napcat",
        plugin_id="napcat_adapter",
    )
    broker.register_driver(plugin_driver)
    broker.bind_send_route(
        RouteBinding(
            route_key=plugin_driver.descriptor.route_key,
            driver_id=plugin_driver.driver_id,
            driver_kind=plugin_driver.descriptor.kind,
        )
    )
    # Even when a legacy fallback driver is present, outbound resolution prefers the unique active plugin gateway.
    legacy = LegacyPlatformDriver(driver_id="legacy.send.qq", platform="qq", account_id="123456")
    broker.register_driver(legacy)
    broker._legacy_send_drivers["qq"] = legacy
    await broker.start()

    monkeypatch.setattr(chat_manager, "sessions", {})

    msg = _build_proactive_group_message("proactive-single", platform="qq", group_id="90001", account_id=None)
    resolved_key = broker.resolve_outbound_route_key(msg)
    assert resolved_key == RouteKey(platform="qq", account_id="123456", scope="napcat")
    assert msg.account_id == "123456"
    assert msg.scope == "napcat"

    batch = await broker.send_message(msg, resolved_key)
    assert batch.has_success
    assert len(plugin_driver.sent_messages) == 1


@pytest.mark.asyncio
async def test_proactive_message_backfills_account_and_scope_from_existing_chat_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = PlatformIOManager()
    driver_a = _DummyPluginSendDriver("gateway:qq:a", platform="qq", account_id="bot-a", scope="onebot")
    driver_b = _DummyPluginSendDriver("gateway:qq:b", platform="qq", account_id="bot-b", scope="official")
    for drv in (driver_a, driver_b):
        broker.register_driver(drv)
        broker.bind_send_route(
            RouteBinding(
                route_key=drv.descriptor.route_key,
                driver_id=drv.driver_id,
                driver_kind=drv.descriptor.kind,
            )
        )
    await broker.start()

    # Legacy session without account_id alongside real inbound session for the same group owned by bot-b.
    legacy_session = BotChatSession(session_id="legacy-group", platform="qq", group_id="777888", account_id=None)
    active_session = BotChatSession(
        session_id="active-group",
        platform="qq",
        group_id="777888",
        account_id="bot-b",
        scope="official",
    )
    sessions_map: dict[str, Any] = {
        legacy_session.session_id: legacy_session,
        active_session.session_id: active_session,
    }
    monkeypatch.setattr(send_service._chat_manager, "sessions", sessions_map)
    monkeypatch.setattr(send_service, "get_platform_io_manager", lambda: broker)
    monkeypatch.setattr(send_service, "get_bot_account", lambda _platform, account_id: account_id or "")

    built = send_service._build_outbound_session_message(
        MessageSequence([TextComponent("主动提醒")]),
        legacy_session.session_id,
    )
    assert built is not None
    assert built.account_id == "bot-b"
    assert built.scope == "official"

    route_key = broker.resolve_outbound_route_key(built)
    batch = await broker.send_message(built, route_key)
    assert batch.has_success
    assert len(driver_a.sent_messages) == 0
    assert len(driver_b.sent_messages) == 1


@pytest.mark.asyncio
async def test_proactive_message_refuses_ambiguous_multi_account_platform_with_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = PlatformIOManager()
    driver_a = _DummyPluginSendDriver("gateway:qq:a", platform="qq", account_id="bot-a", scope="onebot")
    driver_b = _DummyPluginSendDriver("gateway:qq:b", platform="qq", account_id="bot-b", scope="official")
    for drv in (driver_a, driver_b):
        broker.register_driver(drv)
        broker.bind_send_route(
            RouteBinding(
                route_key=drv.descriptor.route_key,
                driver_id=drv.driver_id,
                driver_kind=drv.descriptor.kind,
            )
        )
    await broker.start()

    warnings: list[str] = []
    monkeypatch.setattr(
        platform_io_manager_module.logger,
        "warning",
        Mock(side_effect=lambda text: warnings.append(str(text))),
    )
    monkeypatch.setattr(chat_manager, "sessions", {})

    msg = _build_proactive_group_message("proactive-ambiguous", platform="qq", group_id="555666", account_id=None)
    resolved_key = broker.resolve_outbound_route_key(msg)
    assert resolved_key == RouteKey(platform="qq", account_id=None, scope=None)

    batch = await broker.send_message(msg, resolved_key)
    assert not batch.has_success
    assert driver_a.sent_messages == []
    assert driver_b.sent_messages == []
    assert any("拒绝猜测" in item for item in warnings)
    assert any("未找到可用发送驱动" in item for item in warnings)


@pytest.mark.asyncio
async def test_resolve_drivers_refuses_ambiguous_multi_route_even_when_legacy_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = PlatformIOManager()
    driver_a = _DummyPluginSendDriver("gateway:qq:a", platform="qq", account_id="bot-a", scope="onebot")
    broker.register_driver(driver_a)
    broker.bind_send_route(
        RouteBinding(
            route_key=driver_a.descriptor.route_key,
            driver_id=driver_a.driver_id,
            driver_kind=driver_a.descriptor.kind,
        )
    )
    single_route = RouteKey(platform="qq", account_id=None, scope=None)
    assert broker.resolve_drivers(single_route) == [driver_a]

    driver_b = _DummyPluginSendDriver("gateway:qq:b", platform="qq", account_id="bot-b", scope="official")
    broker.register_driver(driver_b)
    broker.bind_send_route(
        RouteBinding(
            route_key=driver_b.descriptor.route_key,
            driver_id=driver_b.driver_id,
            driver_kind=driver_b.descriptor.kind,
        )
    )
    legacy = LegacyPlatformDriver(driver_id="legacy.send.qq", platform="qq")
    broker.register_driver(legacy)
    broker._legacy_send_drivers["qq"] = legacy
    await broker.start()

    warnings: list[str] = []
    monkeypatch.setattr(
        platform_io_manager_module.logger,
        "warning",
        Mock(side_effect=lambda text: warnings.append(str(text))),
    )
    monkeypatch.setattr(chat_manager, "sessions", {})

    assert broker.resolve_drivers(single_route) == []
    msg = _build_proactive_group_message("proactive-multi-legacy", platform="qq", group_id="555666", account_id=None)
    resolved_key = broker.resolve_outbound_route_key(msg)
    batch = await broker.send_message(msg, resolved_key)
    assert not batch.has_success
    assert driver_a.sent_messages == []
    assert driver_b.sent_messages == []
    assert any("拒绝猜测" in item for item in warnings)


@pytest.mark.asyncio
async def test_plugin_driver_copies_metadata_and_populates_gateway_name(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_metadata: Dict[str, Any] = {"timeout_ms": 2500}
    supervisor = Mock()
    driver = PluginPlatformDriver(
        "gateway:demo:main_gw",
        "qq",
        supervisor,
        "main_gw",
        supports_send=True,
        plugin_id="demo.plugin",
        metadata=raw_metadata,
    )
    raw_metadata["timeout_ms"] = 9999
    assert driver.descriptor.metadata["gateway_name"] == "main_gw"
    assert "gateway_name" not in raw_metadata
    assert driver._timeout_ms == 2500

    explicit_driver = PluginPlatformDriver(
        "gateway:demo:custom_gw",
        "qq",
        supervisor,
        "fallback_gw",
        supports_send=True,
        plugin_id="demo.plugin",
        metadata={"gateway_name": "explicit_gw"},
    )
    assert explicit_driver.descriptor.metadata["gateway_name"] == "explicit_gw"

    captured_identities: list[Any] = []

    class _PolicyMgr:
        async def evaluate_async(self, identity: Any, *, chat_type: str, target_id: str) -> Any:
            captured_identities.append((identity, chat_type, target_id))
            return SimpleNamespace(allowed=True, source="default", reason="ok", to_dict=lambda: {})

    monkeypatch.setattr(platform_io_manager_module, "get_adapter_policy_manager", lambda: _PolicyMgr())
    broker = PlatformIOManager()
    await broker.evaluate_target_policy(driver, RouteKey("qq", "bot-1"), "group", "10001")
    assert captured_identities[0][0].gateway_name == "main_gw"


@pytest.mark.asyncio
async def test_resolve_drivers_prefers_unique_plugin_over_legacy_and_blocks_ambiguous_session_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = PlatformIOManager()
    driver_a = _DummyPluginSendDriver("gateway:qq:a", platform="qq", account_id="bot-a", scope="onebot")
    broker.register_driver(driver_a)
    broker.bind_send_route(
        RouteBinding(
            route_key=driver_a.descriptor.route_key,
            driver_id=driver_a.driver_id,
            driver_kind=driver_a.descriptor.kind,
        )
    )
    legacy = LegacyPlatformDriver(driver_id="legacy.send.qq", platform="qq", account_id="bot-a")
    broker.register_driver(legacy)
    broker._legacy_send_drivers["qq"] = legacy
    await broker.start()

    assert broker.resolve_drivers(RouteKey(platform="qq")) == [driver_a]

    # 即便当前仅有一个在线插件驱动且存在 legacy 兜底，历史会话歧义也必须阻断投递。
    session_a = BotChatSession("s-a", "qq", group_id="555666", account_id="bot-a", scope="onebot")
    session_b = BotChatSession("s-b", "qq", group_id="555666", account_id="bot-b", scope="official")
    monkeypatch.setattr(chat_manager, "sessions", {"s-a": session_a, "s-b": session_b})

    msg = _build_proactive_group_message("proactive-session-ambig", platform="qq", group_id="555666")
    resolved_key = broker.resolve_outbound_route_key(msg)
    assert resolved_key.rejected is True
    assert broker.resolve_drivers(resolved_key) == []
    assert await broker.is_target_allowed(resolved_key, chat_type="group", target_id="555666") is False
    batch = await broker.send_message(msg, resolved_key)
    assert not batch.has_success
    assert driver_a.sent_messages == []


@pytest.mark.asyncio
async def test_driver_exceptions_propagate_and_manager_logs_stack_with_class_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    supervisor = Mock(invoke_message_gateway=AsyncMock(side_effect=TimeoutError()))
    plugin_driver = PluginPlatformDriver("gateway:qq:p", "qq", supervisor, "gw", supports_send=True, plugin_id="demo")
    with pytest.raises(TimeoutError):
        await plugin_driver.send_message(_build_proactive_group_message("m1"), RouteKey("qq"))

    monkeypatch.setattr(
        "src.chat.message_receive.uni_message_sender.send_prepared_message_to_platform",
        AsyncMock(side_effect=TimeoutError()),
    )
    legacy_driver = LegacyPlatformDriver("legacy.send.qq", "qq")
    with pytest.raises(TimeoutError):
        await legacy_driver.send_message(_build_proactive_group_message("m2"), RouteKey("qq"))

    broker = PlatformIOManager()
    broker.register_driver(plugin_driver)
    route = RouteKey("qq")
    broker.bind_send_route(RouteBinding(route, plugin_driver.driver_id, DriverKind.PLUGIN))
    logged = Mock()
    monkeypatch.setattr(platform_io_manager_module.logger, "exception", logged)
    monkeypatch.setattr(
        broker,
        "evaluate_target_policy",
        AsyncMock(return_value=SimpleNamespace(allowed=True, source="", reason="", to_dict=lambda: {})),
    )

    batch = await broker.send_message(_build_proactive_group_message("m3"), route)
    assert not batch.has_success
    assert batch.receipts[0].status == DeliveryStatus.FAILED
    assert batch.receipts[0].error == "TimeoutError"
    logged.assert_called_once()


def test_route_key_factory_preserves_scope_and_avoids_spurious_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.platform_io import route_key_factory as rkf_module

    warnings: list[str] = []
    monkeypatch.setattr(rkf_module.logger, "warning", warnings.append)

    msg = _build_proactive_group_message("m-scope", platform="qq", account_id=None, scope="napcat")
    key = RouteKeyFactory.from_session_message(msg)
    assert key == RouteKey(platform="qq", account_id=None, scope="napcat")
    assert warnings == []

    msg_with_extra = _build_proactive_group_message("m-extra", platform="qq", account_id=None, scope="napcat")
    msg_with_extra.message_info.additional_config = {"unrelated": "value"}
    key2 = RouteKeyFactory.from_session_message(msg_with_extra)
    assert key2 == RouteKey(platform="qq", account_id=None, scope="napcat")
    assert warnings == []

    dict_no_legacy = {"platform": "qq", "message_id": "m-dict", "message_info": {"additional_config": {}}}
    assert RouteKeyFactory.from_message_dict(dict_no_legacy) == RouteKey(platform="qq")
    assert warnings == []
