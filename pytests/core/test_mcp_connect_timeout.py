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


@pytest.mark.asyncio
async def test_mcp_connection_exits_on_end_of_stream_and_call_tool_closed_resource() -> None:
    """AGENT-P1-09: _MonitoredReadStream 在读流被动关闭时唤醒退出且 call_tool 断链标记非空错误。"""
    import anyio
    from src.mcp_module.connection import MCPConnection, _MonitoredReadStream

    send_stream, recv_stream = anyio.create_memory_object_stream[Any](1)
    reasons: List[str] = []
    monitored = _MonitoredReadStream(recv_stream, on_disconnect=reasons.append)
    await send_stream.aclose()
    with pytest.raises(anyio.EndOfStream):
        await monitored.receive()
    assert len(reasons) == 1

    # _run_connection 遇到被动断开应立即退出，不滞留僵尸协程
    item_cfg = MCPServerItemConfig(name="srv-eos", transport="stdio", command="echo", enabled=True)
    conn = MCPConnection(item_cfg, MCPClientConfig())
    ready: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

    async def _fake_connect_transport() -> Any:
        s_in, r_in = anyio.create_memory_object_stream[Any](1)
        await s_in.aclose()
        return r_in, s_in

    class _ImmediateExitSession:
        def __init__(self, read_stream: Any, _write_stream: Any, **_kwargs: Any) -> None:
            self._read_stream = read_stream

        async def __aenter__(self) -> "_ImmediateExitSession":
            try:
                await self._read_stream.receive()
            except anyio.EndOfStream:
                pass
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def initialize(self) -> Any:
            return SimpleNamespace(protocolVersion="2025-03-26", capabilities=None, serverInfo=None)

    conn._connect_transport = _fake_connect_transport  # type: ignore[method-assign]
    import src.mcp_module.connection as conn_mod

    orig_cs = conn_mod.ClientSession
    conn_mod.ClientSession = _ImmediateExitSession  # type: ignore[assignment]
    try:
        run_task = asyncio.create_task(conn._run_connection(ready))
        assert await asyncio.wait_for(ready, timeout=2.0) is True
        await asyncio.wait_for(run_task, timeout=2.0)
    finally:
        conn_mod.ClientSession = orig_cs  # type: ignore[assignment]

    # call_tool 遇到 ClosedResourceError 应标记传输断开并设非空 last_error
    conn2 = MCPConnection(item_cfg, MCPClientConfig())

    class _ClosedToolSession:
        async def call_tool(self, _name: str, **_kwargs: Any) -> Any:
            raise anyio.ClosedResourceError()

    conn2.session = _ClosedToolSession()  # type: ignore[assignment]
    res = await conn2.call_tool("ping", {})
    assert res.success is False
    assert "ClosedResourceError" in res.error_message
    assert conn2._transport_error
    assert conn2._transport_closed.is_set() is True


@pytest.mark.asyncio
async def test_mcp_service_close_unregisters_cancels_reloads_and_dedups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AGENT-P1-10 & AGENT-P2-15: MCPService.close() 先设 _closed 并注销回调、取消等待重载，且同签名重载去重。"""
    import src.config.config as cfg_mod
    from src.config.official_configs import MCPConfig
    from src.mcp_module.service import MCPService

    svc = MCPService()
    unregistered: List[Any] = []
    registered: List[Any] = []
    monkeypatch.setattr(cfg_mod.config_manager, "register_reload_callback", lambda cb, sections=(): registered.append(cb))
    monkeypatch.setattr(cfg_mod.config_manager, "unregister_reload_callback", lambda cb: unregistered.append(cb))

    svc.register_config_reload_callback()
    assert svc.on_config_reload in registered

    reload_started = asyncio.Event()
    reload_cancelled = asyncio.Event()

    async def _slow_reload(_cfg: MCPConfig) -> None:
        reload_started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            reload_cancelled.set()
            raise

    monkeypatch.setattr(svc, "reload", _slow_reload)
    cfg = MCPConfig(enable=True, client=MCPClientConfig())
    svc._schedule_reload(cfg)
    svc._schedule_reload(cfg)  # 相同签名去重，不重复建任务
    assert len(svc._background_reload_tasks) == 1
    await asyncio.wait_for(reload_started.wait(), timeout=2.0)

    await svc.close()
    assert svc._closed is True
    assert svc.on_config_reload in unregistered
    assert reload_cancelled.is_set() is True
    assert svc._background_reload_tasks == set()

    # 关闭后 on_config_reload / ensure_initialized 不得再激活连接
    await svc.ensure_initialized(cfg)
    assert svc._manager is None

    # 已初始化时 ensure_initialized 不阻塞在 _reload_lock
    svc2 = MCPService()
    svc2._initialized = True
    async with svc2._reload_lock:
        await asyncio.wait_for(svc2.ensure_initialized(cfg), timeout=0.5)


def test_mcp_manager_server_count_counts_only_connected() -> None:
    """AGENT-P2-17: MCPManager.server_count 仅统计 session 非空的已连接服务器。"""
    mgr = MCPManager(MCPClientConfig())
    mgr._connections = {
        "connected_srv": SimpleNamespace(session=object(), tools=[]),  # type: ignore[dict-item]
        "failed_srv": SimpleNamespace(session=None, tools=[]),  # type: ignore[dict-item]
    }
    assert mgr.server_count == 1
    assert mgr.get_status_snapshot()["server_count"] == 1


@pytest.mark.asyncio
async def test_mcp_host_llm_bridge_sampling_uses_mcp_types_models(monkeypatch: pytest.MonkeyPatch) -> None:
    """AGENT-P3-10: MCPHostLLMBridge.handle_sampling_request 直接处理 mcp.types 模型对象并返回 CreateMessageResult。"""
    from mcp import types as mcp_types
    from src.mcp_module.host_llm_bridge import MCPHostLLMBridge

    bridge = MCPHostLLMBridge("planner")

    async def _fake_generate(context_factory: Any, options: Any = None, **_kwargs: Any) -> Any:
        fake_client = SimpleNamespace(get_support_image_formats=lambda: ["png", "jpeg"])
        items = context_factory(fake_client)
        assert len(items) >= 2
        assert options is not None and options.tool_options and len(options.tool_options) == 1
        return SimpleNamespace(response="sampled ok", tool_calls=[], model_name="mock-model")

    monkeypatch.setattr(bridge._sampling_client, "generate_response_with_context", _fake_generate)

    params = mcp_types.CreateMessageRequestParams(
        messages=[
            mcp_types.SamplingMessage(
                role="user",
                content=mcp_types.TextContent(type="text", text="please summarize"),
            )
        ],
        maxTokens=128,
        systemPrompt="be concise",
        tools=[mcp_types.Tool(name="echo", description="echo input", inputSchema={"type": "object"})],
        toolChoice=mcp_types.ToolChoice(mode="auto"),
    )
    res = await bridge.handle_sampling_request(None, params)
    assert isinstance(res, mcp_types.CreateMessageResultWithTools)
    assert res.model == "mock-model"
    assert res.stopReason == "endTurn"
