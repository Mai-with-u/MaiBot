"""Host 与 Platform IO 热路径的缓存、连接池和容量上限。"""

from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from typing import cast

from fastapi import HTTPException, Response
from fastapi.testclient import TestClient
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request

from unittest.mock import AsyncMock, Mock

import asyncio

import pytest
import tomlkit

from src.host.anti_crawler import AntiCrawlerMiddleware, ClientIPResolver
from src.host.config import HostConfig
from src.host.layout import Workspace
from src.host.maintenance import HostMaintenance
from src.host.proxy import BotProxy
from src.host.registry import Registry
from src.chat.message_receive.message import SessionMessage
from src.host.supervisor import BotSupervisor
from src.host.webui import create_host_app
from src.platform_io.adapter_policy import AdapterIdentity, AdapterPolicyManager
from src.platform_io.drivers.base import PlatformIODriver
from src.platform_io.manager import PlatformIOManager
from src.platform_io.types import DeliveryReceipt, DeliveryStatus, DriverDescriptor, DriverKind, RouteBinding, RouteKey


def test_api_cache_control_keeps_explicit_policy_and_defaults_to_no_store(tmp_path: Path) -> None:
    config = HostConfig(webui_enabled=False, anti_crawler_mode="false")
    workspace = Workspace(tmp_path, Registry(tmp_path), config)
    supervisor = BotSupervisor(workspace, public_base_url=config.local_base_url())
    app = create_host_app(
        supervisor, HostMaintenance(supervisor), None, None, asyncio.Event(), config=config,
    )

    @app.get("/api/perf-cache")
    def cached() -> Response:
        return Response(content="asset", headers={"Cache-Control": "public, max-age=31536000, immutable"})

    @app.get("/api/perf-uncached")
    def plain() -> Response:
        return Response(content="data")

    with TestClient(app) as client:
        cached_response = client.get("/api/perf-cache")
        plain_response = client.get("/api/perf-uncached")

    assert cached_response.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert plain_response.headers["cache-control"] == "no-store"


def test_anti_crawler_evicts_oldest_ips_from_the_head() -> None:
    async def app(scope, receive, send) -> None:
        return None

    middleware = AntiCrawlerMiddleware(
        app, mode="strict", allowed_ips="", get_client_ip=lambda _request: "127.0.0.1",
        is_authenticated=lambda _request: False,
    )
    middleware.max_tracked_ips = 50
    for index in range(120):
        middleware._check_rate_limit(f"ip-{index}")

    assert isinstance(middleware.request_times, OrderedDict)
    assert len(middleware.request_times) <= middleware.max_tracked_ips
    assert "ip-0" not in middleware.request_times
    assert "ip-119" in middleware.request_times
    assert next(iter(middleware.request_times)) != "ip-0"


def test_adapter_policy_parses_file_once_until_mtime_or_size_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    policy_path = tmp_path / "adapter_policy.toml"
    policy_path.write_text(
        tomlkit.dumps(
            {
                "adapters": [
                    {
                        "plugin_id": "adapter.qq",
                        "platform": "qq",
                        "group": {"list_type": "whitelist", "ids": ["200"]},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    manager = AdapterPolicyManager(policy_path)
    identity = AdapterIdentity(plugin_id="adapter.qq", platform="qq")
    calls = {"count": 0}
    import src.platform_io.adapter_policy as adapter_policy

    original_load = adapter_policy.tomllib.load

    def counting_load(policy_file):
        calls["count"] += 1
        return original_load(policy_file)

    monkeypatch.setattr(adapter_policy.tomllib, "load", counting_load)

    for _ in range(50):
        result = manager.evaluate(identity, chat_type="group", target_id="100")
        assert result.allowed is False
    assert calls["count"] == 1

    policy_path.write_text(
        tomlkit.dumps(
            {
                "adapters": [
                    {
                        "plugin_id": "adapter.qq",
                        "platform": "qq",
                        "group": {"list_type": "whitelist", "ids": ["100", "200", "extra-target"]},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    reloaded = manager.evaluate(identity, chat_type="group", target_id="100")
    assert calls["count"] == 2
    assert reloaded.allowed is True


class _CancellingDriver(PlatformIODriver):
    async def send_message(self, message, route_key, metadata=None):
        raise asyncio.CancelledError()


class _BlockingDriver(PlatformIODriver):
    def __init__(self, descriptor: DriverDescriptor) -> None:
        super().__init__(descriptor)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def send_message(self, message, route_key, metadata=None):
        self.started.set()
        await self.release.wait()
        return DeliveryReceipt(
            internal_message_id=message.message_id,
            route_key=route_key,
            status=DeliveryStatus.SENT,
            driver_id=self.driver_id,
            driver_kind=self.descriptor.kind,
        )


def test_in_flight_sends_rejects_duplicate_and_releases_cancelled_send() -> None:
    manager = PlatformIOManager()
    blocking_driver = _BlockingDriver(
        DriverDescriptor(driver_id="driver-block", kind=DriverKind.PLUGIN, platform="internal", plugin_id="plugin")
    )
    manager.register_driver(blocking_driver)
    route = RouteKey(platform="internal")
    manager.bind_send_route(
        RouteBinding(route_key=route, driver_id=blocking_driver.driver_id, driver_kind=blocking_driver.descriptor.kind)
    )
    message = cast(SessionMessage, SimpleNamespace(
        message_id="dup-message",
        message_info=SimpleNamespace(group_info=None, additional_config={"platform_io_target_user_id": "user-1"}),
    ))

    async def verify_duplicate() -> None:
        first_task = asyncio.create_task(manager.send_message(message, route))
        await blocking_driver.started.wait()
        duplicate_batch = await manager.send_message(message, route)
        assert not duplicate_batch.has_success
        assert duplicate_batch.receipts[0].status == DeliveryStatus.FAILED
        blocking_driver.release.set()
        first_batch = await first_task
        assert first_batch.has_success
        assert (message.message_id, blocking_driver.driver_id) not in manager._in_flight_sends

    asyncio.run(verify_duplicate())

    cancel_manager = PlatformIOManager()
    cancel_driver = _CancellingDriver(
        DriverDescriptor(driver_id="driver-cancel", kind=DriverKind.PLUGIN, platform="internal", plugin_id="plugin")
    )
    cancel_manager.register_driver(cancel_driver)
    cancel_manager.bind_send_route(
        RouteBinding(route_key=route, driver_id=cancel_driver.driver_id, driver_kind=cancel_driver.descriptor.kind)
    )
    cancelled_message = cast(SessionMessage, SimpleNamespace(
        message_id="cancelled-message",
        message_info=SimpleNamespace(group_info=None, additional_config={"platform_io_target_user_id": "user-1"}),
    ))

    async def send_cancelled() -> None:
        with pytest.raises(asyncio.CancelledError):
            await cancel_manager.send_message(cancelled_message, route)

    asyncio.run(send_cancelled())
    assert (cancelled_message.message_id, cancel_driver.driver_id) not in cancel_manager._in_flight_sends


def test_client_ip_resolver_strips_trusted_proxies_from_right_to_left() -> None:
    resolver = ClientIPResolver("10.0.0.0/8, 127.0.0.1", trust_xff=True)

    def make_request(client_host: str, headers: list[tuple[bytes, bytes]]) -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/test",
                "headers": headers,
                "query_string": b"",
                "client": (client_host, 12345),
            }
        )

    assert resolver.get_client_ip(
        make_request("10.0.0.1", [(b"x-forwarded-for", b"127.0.0.1, 203.0.113.5, 10.0.0.2")])
    ) == "203.0.113.5"
    assert resolver.get_client_ip(
        make_request(
            "10.0.0.1",
            [(b"x-forwarded-for", b"127.0.0.1"), (b"x-forwarded-for", b"203.0.113.9, 10.0.0.2")],
        )
    ) == "203.0.113.9"
    assert resolver.get_client_ip(
        make_request("10.0.0.1", [(b"x-forwarded-for", b"127.0.0.1, invalid-ip, 10.0.0.2")])
    ) == "10.0.0.2"
    assert resolver.get_client_ip(
        make_request("10.0.0.1", [(b"x-forwarded-for", b"127.0.0.1, invalid-ip"), (b"x-real-ip", b"127.0.0.1")])
    ) == "10.0.0.1"
    assert resolver.get_client_ip(
        make_request("8.8.8.8", [(b"x-forwarded-for", b"127.0.0.1")])
    ) == "8.8.8.8"


def test_anti_crawler_scanner_headers_merged_detection() -> None:
    async def app(_scope, _receive, _send) -> None:
        return None

    middleware = AntiCrawlerMiddleware(
        app,
        mode="strict",
        allowed_ips="",
        get_client_ip=lambda _request: "203.0.113.10",
        is_authenticated=lambda _request: False,
    )

    def make_request(headers: list[tuple[bytes, bytes]]) -> Request:
        return Request({"type": "http", "method": "GET", "path": "/api/test", "headers": headers, "query_string": b""})

    assert middleware._detect_asset_scanner(make_request([(b"x-scan", b"nmap/7.9")])) == (True, "nmap")
    assert middleware._detect_asset_scanner(make_request([(b"x-scan", b"Shodan/1.0")])) == (True, "shodan")
    assert middleware._detect_asset_scanner(make_request([(b"x-originating-ip", b"1.2.3.4")])) == (
        True,
        "unknown_scanner",
    )
    assert middleware._detect_asset_scanner(make_request([(b"x-originating-ip", b"")])) == (False, None)


def test_host_app_uses_pure_asgi_with_outermost_cors(tmp_path: Path) -> None:
    config = HostConfig(webui_enabled=False, anti_crawler_mode="strict", allowed_ips="")
    workspace = Workspace(tmp_path, Registry(tmp_path), config)
    supervisor = BotSupervisor(workspace, public_base_url=config.local_base_url())
    app = create_host_app(supervisor, HostMaintenance(supervisor), None, None, asyncio.Event(), config=config)

    stack = app.build_middleware_stack()
    layers = []
    cur = stack
    while cur is not None:
        layers.append(type(cur))
        cur = getattr(cur, "app", None)
    assert BaseHTTPMiddleware not in layers
    user_layers = [cls for cls in layers if cls in {CORSMiddleware, AntiCrawlerMiddleware} or cls.__name__ == "_RequestProtectionMiddleware"]
    assert user_layers[0] is CORSMiddleware
    assert user_layers[1] is AntiCrawlerMiddleware

    with TestClient(app) as client:
        preflight = client.options(
            "/api/host/selection",
            headers={
                "Origin": "http://localhost:7999",
                "Access-Control-Request-Method": "POST",
                "User-Agent": "sqlmap/1.8",
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers["access-control-allow-origin"] == "http://localhost:7999"

        crawler_blocked = client.get(
            "/api/test",
            headers={"Origin": "http://localhost:7999", "User-Agent": "sqlmap/1.8"},
        )
        assert crawler_blocked.status_code == 403
        assert crawler_blocked.headers["access-control-allow-origin"] == "http://localhost:7999"

        host_blocked = client.post(
            "/api/host/selection",
            headers={"Origin": "http://localhost:7999", "User-Agent": "Mozilla/5.0"},
        )
        assert host_blocked.status_code == 403
        assert host_blocked.headers["access-control-allow-origin"] == "http://localhost:7999"


@pytest.mark.asyncio
async def test_bot_proxy_closes_upstream_on_header_or_ws_accept_failure(tmp_path: Path) -> None:
    workspace = Workspace(tmp_path, Registry(tmp_path), HostConfig())
    supervisor = BotSupervisor(workspace, public_base_url="http://localhost")
    proxy = BotProxy(supervisor, sessions=None)
    bot_id = "a" * 32

    upstream_http = Mock(status=302, headers={"location": "https://evil.example/steal"})
    upstream_http.close = Mock()
    client = SimpleNamespace(request=AsyncMock(return_value=upstream_http))
    proxy._client = AsyncMock(return_value=client)  # type: ignore[method-assign]
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/test",
            "headers": [],
            "query_string": b"",
        }
    )
    with pytest.raises(HTTPException) as exc_info:
        await proxy._forward_http(request, bot_id, "api/test")
    assert exc_info.value.status_code == 502
    upstream_http.close.assert_called_once_with()

    upstream_ws = SimpleNamespace(close=AsyncMock())
    ws_client = SimpleNamespace(ws_connect=AsyncMock(return_value=upstream_ws))
    proxy._client = AsyncMock(return_value=ws_client)  # type: ignore[method-assign]
    proxy.is_authenticated = Mock(return_value=True)  # type: ignore[method-assign]
    websocket = SimpleNamespace(
        scope={"query_string": b""},
        headers={},
        accept=AsyncMock(side_effect=RuntimeError("accept failed")),
    )
    with pytest.raises(RuntimeError, match="accept failed"):
        await proxy.websocket(websocket, bot_id, "api/ws")  # type: ignore[arg-type]
    upstream_ws.close.assert_awaited_once_with()
