from types import SimpleNamespace
from unittest.mock import AsyncMock
import sys

import pytest

from src.platform_io import PlatformIOManager, RouteBinding, RouteKey
from src.platform_io.drivers.legacy_driver import LegacyPlatformDriver
from src.platform_io.drivers.plugin_driver import PluginPlatformDriver
from src.plugin_runtime import avatar_provider
from src.plugin_runtime.host.api_registry import APIRegistry
from src.plugin_runtime.protocol.errors import ErrorCode, RPCError


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch):
    broker = PlatformIOManager()
    registry = APIRegistry()
    invoke = AsyncMock(
        return_value=SimpleNamespace(
            error=None,
            payload={"success": True, "result": {"status": "available", "url": "https://example.com/avatar"}},
        )
    )
    supervisor = SimpleNamespace(api_registry=registry, invoke_api=invoke)
    runtime = SimpleNamespace(supervisors=[supervisor])
    monkeypatch.setattr(avatar_provider, "get_platform_io_manager", lambda: broker)
    monkeypatch.setitem(
        sys.modules, "src.plugin_runtime.integration", SimpleNamespace(get_plugin_runtime_manager=lambda: runtime)
    )
    return broker, registry, invoke, supervisor


def add_adapter(provider, plugin_id: str, account_id: str, *, api: bool = True):
    broker, registry, invoke, supervisor = provider
    driver = PluginPlatformDriver(
        driver_id=plugin_id,
        platform="custom",
        supervisor=supervisor,
        component_name="gateway",
        supports_send=True,
        account_id=account_id,
        scope="connection",
        plugin_id=plugin_id,
    )
    broker.register_driver(driver)
    broker.bind_send_route(
        RouteBinding(
            route_key=driver.descriptor.route_key,
            driver_id=driver.driver_id,
            driver_kind=driver.descriptor.kind,
        )
    )
    if api:
        registry.register_api(
            "adapter.avatar.get", plugin_id, {"public": True, "version": "1", "handler_name": "avatar"}
        )


@pytest.mark.asyncio
async def test_platform_without_provider_is_explicitly_unsupported(provider):
    assert await avatar_provider.query_adapter_avatar("unknown", "1", "user") == {"status": "unsupported"}
    add_adapter(provider, "old_adapter", "1", api=False)
    assert await avatar_provider.query_adapter_avatar("custom", "1", "user", account_id="1") == {
        "status": "unsupported"
    }
    provider[2].assert_not_awaited()


@pytest.mark.asyncio
async def test_routes_to_matching_adapter_and_rejects_ambiguous_default(provider):
    add_adapter(provider, "first", "1")
    add_adapter(provider, "second", "2")
    result = await avatar_provider.query_adapter_avatar("custom", "person", "group", account_id="2")
    assert result["status"] == "available"
    kwargs = provider[2].await_args.kwargs
    assert kwargs["plugin_id"] == "second"
    assert kwargs["args"]["account_id"] == "2"
    assert kwargs["args"]["scope"] == "connection"
    with pytest.raises(ValueError, match="多个适配器"):
        await avatar_provider.query_adapter_avatar("custom", "person", "user")


@pytest.mark.asyncio
async def test_provider_failure_is_not_reported_as_absent(provider):
    add_adapter(provider, "adapter", "1")
    provider[2].side_effect = RPCError(ErrorCode.E_UNKNOWN, "connection failed")
    with pytest.raises(RuntimeError, match="connection failed"):
        await avatar_provider.query_adapter_avatar("custom", "person", "user", account_id="1")


@pytest.mark.asyncio
async def test_legacy_send_driver_does_not_hide_account_scoped_avatar_provider(provider):
    broker, registry, _invoke, supervisor = provider
    legacy = LegacyPlatformDriver(driver_id="legacy.send.custom", platform="custom", account_id="1")
    broker.register_driver(legacy)
    broker._legacy_send_drivers["custom"] = legacy

    # 仅接收的插件未绑定发送路由时，resolve_drivers 仍回退 legacy，但头像查询不能被 legacy 遮蔽。
    receive_only = PluginPlatformDriver(
        driver_id="receive_only",
        platform="custom",
        supervisor=supervisor,
        component_name="gateway",
        supports_send=False,
        account_id="1",
        scope="connection",
        plugin_id="receive_only",
    )
    broker.register_driver(receive_only)
    registry.register_api(
        "adapter.avatar.get", "receive_only", {"public": True, "version": "1", "handler_name": "avatar"}
    )
    assert broker.resolve_drivers(RouteKey(platform="custom")) == [legacy]
    result = await avatar_provider.query_adapter_avatar("custom", "person", "user")
    assert result["status"] == "available"
    assert provider[2].await_args.kwargs["plugin_id"] == "receive_only"
    broker.unregister_driver("receive_only")

    # 存在唯一插件发送路由时，resolve_drivers 必须优先命中插件驱动而非 legacy。
    add_adapter(provider, "adapter", "1")
    plugin_driver = broker.driver_registry.get("adapter")
    assert plugin_driver is not None
    assert broker.resolve_drivers(RouteKey(platform="custom")) == [plugin_driver]
    result = await avatar_provider.query_adapter_avatar("custom", "person", "user")
    assert result["status"] == "available"
    assert provider[2].await_args.kwargs["plugin_id"] == "adapter"

    # legacy 存在时也不能绕过多适配器归属检查。
    add_adapter(provider, "second", "2")
    with pytest.raises(ValueError, match="多个适配器"):
        await avatar_provider.query_adapter_avatar("custom", "person", "user")
    result = await avatar_provider.query_adapter_avatar("custom", "person", "user", account_id="2")
    assert result["status"] == "available"
    assert provider[2].await_args.kwargs["plugin_id"] == "second"


def _register_qq_driver(
    provider,
    plugin_id: str,
    account_id: str,
    *,
    supports_send: bool,
    bind_send: bool,
):
    broker, _registry, _invoke, supervisor = provider
    driver = PluginPlatformDriver(
        driver_id=plugin_id,
        platform="qq",
        supervisor=supervisor,
        component_name="gateway",
        supports_send=supports_send,
        account_id=account_id,
        scope="connection",
        plugin_id=plugin_id,
    )
    broker.register_driver(driver)
    if bind_send:
        broker.bind_send_route(
            RouteBinding(
                route_key=driver.descriptor.route_key,
                driver_id=driver.driver_id,
                driver_kind=driver.descriptor.kind,
            )
        )
    return driver


@pytest.mark.asyncio
async def test_receive_only_gateway_without_avatar_api_does_not_cause_ambiguity(provider):
    registry = provider[1]
    invoke = provider[2]
    _register_qq_driver(provider, "qq_main", "main", supports_send=True, bind_send=True)
    registry.register_api(
        "adapter.avatar.get",
        "qq_main",
        {"public": True, "version": "1", "handler_name": "avatar"},
    )
    _register_qq_driver(provider, "qq_backfill", "backfill", supports_send=False, bind_send=False)
    _register_qq_driver(provider, "qq_private", "private", supports_send=True, bind_send=True)
    registry.register_api(
        "adapter.avatar.get",
        "qq_private",
        {"public": False, "version": "1", "handler_name": "avatar"},
    )

    result = await avatar_provider.query_adapter_avatar("qq", "person", "user")

    assert result == {"status": "available", "url": "https://example.com/avatar"}
    assert invoke.await_args.kwargs["plugin_id"] == "qq_main"


@pytest.mark.asyncio
async def test_two_public_avatar_providers_still_raise_ambiguity(provider):
    add_adapter(provider, "qq_main", "1")
    add_adapter(provider, "qq_backup", "2")

    with pytest.raises(ValueError) as exc_info:
        await avatar_provider.query_adapter_avatar("custom", "person", "user")

    assert str(exc_info.value) == "头像路由存在多个适配器，请指定 account_id 和 scope"
