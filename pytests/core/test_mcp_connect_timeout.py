"""MCP 连接建立超时与失败诊断日志测试。"""

from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock, Mock

import asyncio
import pytest

from src.config.official_configs import MCPClientConfig, MCPServerItemConfig
from src.mcp_module import manager as mcp_manager_module
from src.mcp_module.manager import MCPManager, resolve_mcp_connect_timeout_seconds
from src.webui.routers import mcp as mcp_router


def test_resolve_mcp_connect_timeout_seconds() -> None:
    assert (
        resolve_mcp_connect_timeout_seconds("stdio", http_timeout_seconds=10.0, read_timeout_seconds=300.0)
        == 300.0
    )
    assert (
        resolve_mcp_connect_timeout_seconds("stdio", http_timeout_seconds=10.0, read_timeout_seconds=120.0)
        == 120.0
    )
    assert (
        resolve_mcp_connect_timeout_seconds("stdio", http_timeout_seconds=10.0, read_timeout_seconds=1.0)
        == 5.0
    )
    assert (
        resolve_mcp_connect_timeout_seconds("stdio", http_timeout_seconds=10.0, read_timeout_seconds=600.0)
        == 300.0
    )
    assert (
        resolve_mcp_connect_timeout_seconds("streamable_http", http_timeout_seconds=30.0, read_timeout_seconds=300.0)
        == 35.0
    )
    assert (
        resolve_mcp_connect_timeout_seconds("sse", http_timeout_seconds=100.0, read_timeout_seconds=300.0)
        == 60.0
    )
    assert (
        resolve_mcp_connect_timeout_seconds("streamable_http", http_timeout_seconds=-2.0, read_timeout_seconds=300.0)
        == 5.0
    )


@pytest.mark.asyncio
async def test_mcp_manager_connect_all_uses_read_timeout_for_stdio_and_logs_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_timeouts: List[float | None] = []
    warnings: List[str] = []
    close_mock = AsyncMock()

    class _FakeConnection:
        def __init__(
            self,
            config: MCPServerItemConfig,
            _client_config: MCPClientConfig,
            _host_callbacks: Any,
        ) -> None:
            self.config = config
            self.last_error = ""
            self.tools: tuple[Any, ...] = ()
            self._lifecycle_task = None

        async def connect(self) -> bool:
            return False

        async def close(self) -> None:
            await close_mock()

    async def fake_wait_for(awaitable: Any, *, timeout: float | None = None) -> Any:
        observed_timeouts.append(timeout)
        if asyncio.iscoroutine(awaitable):
            awaitable.close()
        raise TimeoutError

    monkeypatch.setattr(mcp_manager_module, "MCPConnection", _FakeConnection)
    monkeypatch.setattr(mcp_manager_module.asyncio, "wait_for", fake_wait_for)
    monkeypatch.setattr(mcp_manager_module, "logger", Mock(warning=warnings.append))

    manager = MCPManager(MCPClientConfig())
    stdio_config = MCPServerItemConfig(
        name="slow_stdio",
        transport="stdio",
        command="uvx",
        read_timeout_seconds=180.0,
    )
    await manager._connect_all([stdio_config])

    assert observed_timeouts == [180.0]
    close_mock.assert_awaited_once()
    assert manager._connection_errors["slow_stdio"] == "连接超过 180 秒"
    assert len(warnings) == 1
    assert "slow_stdio" in warnings[0]
    assert "stdio" in warnings[0]
    assert "连接超过 180 秒" in warnings[0]


@pytest.mark.asyncio
async def test_mcp_connection_endpoint_honors_stdio_read_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_timeouts: List[float | None] = []

    class _FakeConnection:
        def __init__(
            self,
            config: MCPServerItemConfig,
            _client_config: MCPClientConfig,
        ) -> None:
            del config
            self.last_error = ""
            self.protocol_version = "2025-03-26"
            self.tools: tuple[Any, ...] = ()

        async def connect(self) -> bool:
            return True

        async def close(self) -> None:
            return None

    async def fake_wait_for(awaitable: Any, timeout: float | None = None) -> Any:
        observed_timeouts.append(timeout)
        return await awaitable

    monkeypatch.setattr(mcp_router, "MCPConnection", _FakeConnection)
    monkeypatch.setattr(mcp_router.asyncio, "wait_for", fake_wait_for)

    payload = MCPServerItemConfig(
        name="slow_stdio",
        transport="stdio",
        command="uvx",
        read_timeout_seconds=240.0,
    )
    result = await mcp_router.test_mcp_connection(payload)

    assert observed_timeouts == [240.0]
    assert result.success is True
    assert result.protocol_version == "2025-03-26"


@pytest.mark.asyncio
async def test_mcp_manager_invalidates_tool_specs_cache_on_disconnect_and_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool_obj = SimpleNamespace(
        name="ping",
        description="ping",
        inputSchema={"type": "object", "properties": {}},
    )

    class _FakeConnection:
        def __init__(
            self,
            config: MCPServerItemConfig,
            _client_config: MCPClientConfig,
            _host_callbacks: Any,
        ) -> None:
            self.config = config
            self.last_error = ""
            self.tools = [tool_obj]
            self.session: Any = object()
            self._lifecycle_task: asyncio.Task[None] | None = asyncio.create_task(asyncio.sleep(60))

        async def connect(self) -> bool:
            return True

        async def close(self) -> None:
            self.session = None
            self.tools = []
            if self._lifecycle_task is not None and not self._lifecycle_task.done():
                self._lifecycle_task.cancel()
                try:
                    await self._lifecycle_task
                except asyncio.CancelledError:
                    pass

    monkeypatch.setattr(mcp_manager_module, "MCPConnection", _FakeConnection)

    manager = MCPManager(MCPClientConfig())
    server = MCPServerItemConfig(name="demo", transport="stdio", command="uvx")
    await manager._connect_all([server])

    first = manager.get_tool_specs()
    assert len(first) == 1
    assert first[0].name == "ping"
    assert manager._cached_tool_specs is not None
    cached_ref = manager._cached_tool_specs
    second = manager.get_tool_specs()
    assert second == first
    assert manager._cached_tool_specs is cached_ref

    # 模拟连接断开并触发失效回调
    connection = manager._connections["demo"]
    connection.tools = []
    assert connection._lifecycle_task is not None
    connection._lifecycle_task.cancel()
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert manager._cached_tool_specs is None
    assert manager.get_tool_specs() == []

    await manager.close()
    assert manager._cached_tool_specs is None
    assert manager.get_tool_specs() == []
