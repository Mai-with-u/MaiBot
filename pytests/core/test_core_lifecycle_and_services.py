"""核心生命周期关机链、HTML 渲染恢复、相通组实时解析、/pm 公开接口与防爬虫单测。"""

from types import SimpleNamespace
from typing import Any, List, cast
from unittest.mock import AsyncMock, Mock

from starlette.requests import Request

import asyncio
import pytest

from src.core.commands.plugin_management import PluginManagementCommand
from src.host.anti_crawler import AntiCrawlerMiddleware, ClientIPResolver
from src.main import MainSystem, run_periodic
from src.plugin_runtime.host.event_dispatcher import EventDispatcher
from src.services import html_render_service as html_render_module
from src.services import sharing_group_service
from src.services.html_render_service import HTMLRenderService, HtmlRenderRequest, HtmlRenderResult


@pytest.mark.asyncio
async def test_run_periodic_isolates_errors_and_cancels_cleanly() -> None:
    calls = 0
    second_done = asyncio.Event()

    async def job() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient error")
        second_done.set()

    task = asyncio.create_task(run_periodic("demo", 0.01, job))
    await asyncio.wait_for(second_done.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls >= 2


@pytest.mark.asyncio
async def test_main_system_shutdown_is_idempotent_and_releases_tail_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: List[str] = []

    async def record(name: str, *, fail: bool = False) -> None:
        events.append(name)
        if fail:
            raise RuntimeError(f"{name} failed")

    monkeypatch.setattr("src.main.request_shutdown", lambda _reason: events.append("request_shutdown"))
    monkeypatch.setattr("src.main.report_phase", lambda phase: events.append(f"phase:{phase}"))
    monkeypatch.setattr("src.common.logger.stop_ws_broadcasts", lambda: record("stop_ws_broadcasts"))
    monkeypatch.setattr("src.services.schedules.service.schedule_service.stop", lambda: record("schedule_service"))
    monkeypatch.setattr("src.desktop_pet.service.desktop_pet_service.stop", lambda: record("desktop_pet"))
    monkeypatch.setattr("src.chat.heart_flow.heartflow_manager.heartflow_manager.shutdown", lambda: record("heartflow"))
    monkeypatch.setattr("src.agent.service.agent_service.stop", lambda: record("agent"))
    monkeypatch.setattr("src.main.config_manager.stop_file_watcher", lambda: record("config_watcher"))
    monkeypatch.setattr(
        "src.services.expression_vector_service.expression_vector_service.stop",
        lambda: record("expression_vector"),
    )

    async def fake_bridge(name: str) -> tuple[bool, None]:
        await record(f"bridge:{name}", fail=True)
        return True, None

    async def fake_plugins_stop() -> None:
        await record("plugins.stop")

    fake_plugins = SimpleNamespace(
        bridge_event=AsyncMock(side_effect=fake_bridge),
        stop=AsyncMock(side_effect=fake_plugins_stop),
    )
    monkeypatch.setattr("src.plugin_runtime.integration.get_plugin_runtime_manager", lambda: fake_plugins)
    monkeypatch.setattr("src.chat.image_system.image_manager.image_manager.shutdown", lambda: record("image_manager"))
    monkeypatch.setattr(
        "src.services.memory_flow_service.memory_automation_service.shutdown",
        lambda: record("memory_automation"),
    )
    monkeypatch.setattr("src.A_memorix.host_service.a_memorix_host_service.stop", lambda: record("a_memorix"))
    monkeypatch.setattr("src.emoji_system.emoji_manager.emoji_manager.shutdown", lambda: events.append("emoji"))
    monkeypatch.setattr(
        "src.mcp_module.service.get_mcp_service",
        lambda: SimpleNamespace(close=lambda: record("mcp")),
    )
    monkeypatch.setattr("src.web_search.adapters.http.aclose_shared_clients", lambda: record("aclose_shared_clients"))

    async def fake_reset_browser(*, restart_playwright: bool = False) -> None:
        await record(f"reset_browser:{restart_playwright}")

    reset_browser = AsyncMock(side_effect=fake_reset_browser)
    monkeypatch.setattr(
        "src.services.html_render_service.get_html_render_service",
        lambda: SimpleNamespace(reset_browser=reset_browser),
    )
    monkeypatch.setattr("src.common.http_service.console.close_console", lambda: record("close_console"))
    monkeypatch.setattr("src.manager.local_store_manager.local_storage.flush", lambda: events.append("local_storage.flush"))

    system = MainSystem()
    system.app = cast(Any, SimpleNamespace(stop=lambda: record("app.stop")))
    system.http_server = cast(Any, SimpleNamespace(shutdown=lambda: record("http_server.shutdown")))

    first, second = await asyncio.gather(
        system.shutdown(reason="test", cancel_remaining_tasks=False),
        system.shutdown(reason="test", cancel_remaining_tasks=False),
    )

    assert first is False
    assert second is False
    reset_browser.assert_awaited_once_with(restart_playwright=False)
    assert events.count("local_storage.flush") == 1
    assert "bridge:on_stop" in events
    assert "plugins.stop" in events
    assert events[-5:] == [
        "aclose_shared_clients",
        "reset_browser:False",
        "close_console",
        "http_server.shutdown",
        "local_storage.flush",
    ]


@pytest.mark.asyncio
async def test_event_dispatcher_allows_on_stop_during_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    handlers = {
        "on_stop": [SimpleNamespace(name="on_stop_handler", full_name="demo.on_stop_handler", intercept_message=True)],
        "on_message": [
            SimpleNamespace(name="on_message_handler", full_name="demo.on_message_handler", intercept_message=True)
        ],
    }
    registry = SimpleNamespace(get_event_handlers=lambda event_type: handlers.get(event_type, []))
    dispatcher = EventDispatcher(cast(Any, registry))
    monkeypatch.setattr("src.plugin_runtime.host.event_dispatcher.is_shutdown_requested", lambda: True)

    invoked: List[str] = []

    async def fake_invoke(_supervisor: Any, entry: Any, _args: Any, event_type: str) -> Any:
        invoked.append(f"{event_type}:{entry.name}")
        return None

    monkeypatch.setattr(dispatcher, "_invoke_handler", fake_invoke)

    await dispatcher.dispatch_event("on_message", cast(Any, SimpleNamespace()))
    assert invoked == []

    await dispatcher.dispatch_event("on_stop", cast(Any, SimpleNamespace()))
    assert invoked == ["on_stop:on_stop_handler"]


@pytest.mark.asyncio
async def test_html_render_resets_browser_only_when_disconnected(monkeypatch: pytest.MonkeyPatch) -> None:
    service = HTMLRenderService()
    config = SimpleNamespace(
        enabled=True,
        concurrency_limit=2,
        render_timeout_sec=5.0,
        restart_after_render_count=0,
    )
    monkeypatch.setattr(service, "_get_render_config", lambda: config)
    reset_mock = AsyncMock()
    monkeypatch.setattr(service, "reset_browser", reset_mock)

    connected_browser = SimpleNamespace(
        is_connected=lambda: True,
        new_context=AsyncMock(side_effect=RuntimeError("bad selector")),
    )
    service._browser = connected_browser
    monkeypatch.setattr(service, "_ensure_browser", AsyncMock(return_value=connected_browser))
    with pytest.raises(RuntimeError, match="bad selector"):
        await service.render_html_to_png(HtmlRenderRequest(html="<div>hi</div>"))
    reset_mock.assert_not_awaited()

    disconnected_browser = SimpleNamespace(
        is_connected=lambda: False,
        new_context=AsyncMock(side_effect=RuntimeError("browser crashed")),
    )
    service._browser = disconnected_browser
    monkeypatch.setattr(service, "_ensure_browser", AsyncMock(return_value=disconnected_browser))
    with pytest.raises(RuntimeError, match="browser crashed"):
        await service.render_html_to_png(HtmlRenderRequest(html="<div>hi</div>"))
    reset_mock.assert_awaited_once_with(restart_playwright=False)


def test_sharing_group_resolve_scope_reflects_replaced_session_with_same_len(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.chat.message_receive.chat_manager import chat_manager

    sessions = {
        "s1": SimpleNamespace(session_id="s1", platform="qq", is_group_session=True, group_id="g1", user_id=""),
    }
    snapshot = [
        {
            "id": "group-1",
            "enabled": True,
            "capabilities": {"expression": True},
            "rules": [{"platform": "qq", "item_id": "*", "rule_type": "group"}],
            "resolved_ids": ["s0"],
        }
    ]
    monkeypatch.setattr(sharing_group_service, "_snapshot", snapshot)
    monkeypatch.setattr(chat_manager, "sessions", sessions)

    assert sharing_group_service.resolve_scope("s0", "expression") == ({"s0", "s1"}, False)

    # 删除 1 个会话再新增 1 个会话，保持 len(sessions) == 1 不变，验证无脏缓存。
    sessions.pop("s1")
    sessions["s2"] = SimpleNamespace(session_id="s2", platform="qq", is_group_session=True, group_id="g2", user_id="")
    assert sharing_group_service.resolve_scope("s0", "expression") == ({"s0", "s2"}, False)
    assert sharing_group_service.resolve_scope("s2", "expression") == ({"s0", "s2"}, False)


@pytest.mark.asyncio
async def test_pm_command_uses_public_manager_api_and_direct_html_render(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent_texts: List[str] = []
    sent_images: List[str] = []

    async def fake_text(text: str, _stream_id: str) -> bool:
        sent_texts.append(text)
        return True

    async def fake_image(image_b64: str, _stream_id: str) -> bool:
        sent_images.append(image_b64)
        return True

    fake_manager = SimpleNamespace(
        list_registered_plugins=lambda: ["builtin.demo"],
        list_loaded_plugins=lambda: ["builtin.demo"],
        get_all_plugins_info=lambda: {
            "success": True,
            "plugins": {
                "builtin.demo": {
                    "display_name": "Demo",
                    "components": [
                        {
                            "name": "ping",
                            "type": "command",
                            "enabled": True,
                            "metadata": {"description": "ping", "pattern": "/ping"},
                        }
                    ],
                }
            },
        },
        toggle_component_enabled=Mock(return_value={"success": True}),
    )
    render_mock = AsyncMock(
        return_value=HtmlRenderResult(
            image_base64="ZmFrZQ==",
            mime_type="image/png",
            width=100,
            height=50,
            render_ms=5,
        )
    )

    monkeypatch.setattr("src.core.commands.plugin_management.text_to_stream", fake_text)
    monkeypatch.setattr("src.core.commands.plugin_management.image_to_stream", fake_image)
    monkeypatch.setattr("src.core.commands.plugin_management.get_plugin_runtime_manager", lambda: fake_manager)
    monkeypatch.setattr(
        "src.core.commands.plugin_management.get_html_render_service",
        lambda: SimpleNamespace(render_html_to_png=render_mock),
    )
    monkeypatch.setattr(
        "src.core.commands.plugin_management.global_config",
        SimpleNamespace(webui=SimpleNamespace(webui_style=0)),
    )
    monkeypatch.setattr(html_render_module, "_html_render_service", None)

    cmd = PluginManagementCommand()
    await cmd.execute("/pm plugin list", "stream-1")
    await cmd.execute("/pm cmd pic", "stream-1")
    await cmd.execute("/pm component enable global ping command", "stream-1")

    assert sent_texts[0] == "已注册的插件: builtin.demo"
    assert sent_images == ["ZmFrZQ=="]
    render_mock.assert_awaited_once()
    fake_manager.toggle_component_enabled.assert_called_once_with(
        name="ping",
        component_type="command",
        enabled=True,
        scope="global",
    )


def test_anti_crawler_ip_rules_and_single_pass_scanner_detection() -> None:
    resolver = ClientIPResolver("127.0.0.1, 10.0.0.0/8, 192.168.*.*", trust_xff=True)
    assert resolver._is_trusted_proxy("127.0.0.1") is True
    assert resolver._is_trusted_proxy("10.1.2.3") is True
    assert resolver._is_trusted_proxy("192.168.5.6") is True
    assert resolver._is_trusted_proxy("8.8.8.8") is False

    async def app(_scope: Any, _receive: Any, _send: Any) -> None:
        return None

    middleware = AntiCrawlerMiddleware(
        app,
        mode="strict",
        allowed_ips="192.168.1.0/24",
        get_client_ip=resolver.get_client_ip,
        is_authenticated=lambda _req: False,
    )
    assert middleware._is_ip_allowed("192.168.1.42") is True
    assert middleware._is_ip_allowed("192.168.2.42") is False

    def make_request(headers: List[tuple[bytes, bytes]]) -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/test",
                "headers": headers,
                "query_string": b"",
            }
        )

    assert middleware._detect_asset_scanner(make_request([(b"x-scan", b"Shodan/1.0")])) == (True, "shodan")
    assert middleware._detect_asset_scanner(make_request([(b"x-originating-ip", b"1.2.3.4")])) == (
        True,
        "unknown_scanner",
    )
    assert middleware._detect_asset_scanner(make_request([(b"user-agent", b"Mozilla/5.0")])) == (False, None)
