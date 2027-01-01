"""MCP 连接建立超时与失败诊断日志测试。"""

from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock, Mock

import asyncio
import pytest

from src.config.official_configs import MCPClientConfig, MCPConfig, MCPServerItemConfig
from src.mcp_module import manager as mcp_manager_module
from src.mcp_module import service as mcp_service_module
from src.mcp_module.manager import MCPManager, resolve_mcp_connect_timeout_seconds
from src.mcp_module.service import MCPService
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
async def test_mcp_manager_retry_failed_servers_reconnects_and_notifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重连成功的服务器补注册工具并挂接断连回调，健康服务器不受影响。"""

    tool_obj = SimpleNamespace(
        name="ping",
        description="ping",
        inputSchema={"type": "object", "properties": {}},
    )
    results = {"a": True, "b": False}

    class _FakeConnection:
        def __init__(
            self,
            config: MCPServerItemConfig,
            _client_config: MCPClientConfig,
            _host_callbacks: Any = None,
        ) -> None:
            self.config = config
            self.last_error = ""
            self.protocol_version = ""
            self.tools: list[Any] = []
            self.session: Any = None
            self._lifecycle_task: asyncio.Task[None] | None = None

        async def connect(self) -> bool:
            if not results.get(self.config.name, False):
                self.last_error = "模拟连接失败"
                return False
            self.session = object()
            self.tools = [tool_obj]
            self._lifecycle_task = asyncio.create_task(asyncio.sleep(60))
            return True

        async def close(self) -> None:
            self.session = None
            if self._lifecycle_task is not None and not self._lifecycle_task.done():
                self._lifecycle_task.cancel()
                try:
                    await self._lifecycle_task
                except asyncio.CancelledError:
                    pass

    monkeypatch.setattr(mcp_manager_module, "MCPConnection", _FakeConnection)

    manager = MCPManager(MCPClientConfig())
    await manager._connect_all(
        [
            MCPServerItemConfig(name="a", transport="stdio", command="uvx"),
            MCPServerItemConfig(name="b", transport="stdio", command="uvx"),
        ]
    )
    connection_a = manager._connections["a"]
    assert manager.connection_errors == {"b": "模拟连接失败"}
    assert manager.tool_count == 1

    status_changes: List[int] = []
    manager.add_status_change_callback(lambda: status_changes.append(1))

    results["b"] = True
    await manager.retry_failed_servers()

    assert manager.connection_errors == {}
    assert manager._connections["a"] is connection_a
    assert manager._connections["b"].session is not None
    assert manager.tool_count == 2

    # 重连后的连接断开时仍通知状态订阅者并失效工具缓存
    connection_b = manager._connections["b"]
    connection_b.tools = []
    assert connection_b._lifecycle_task is not None
    connection_b._lifecycle_task.cancel()
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert status_changes == [1]
    assert manager._cached_tool_specs is None
    assert manager.tool_count == 1

    await manager.close()


def _mcp_config_with_slow_stdio() -> MCPConfig:
    return MCPConfig(
        servers=[
            MCPServerItemConfig(name="slow_stdio", transport="stdio", command="uvx"),
        ],
    )


class _FailingConnection:
    """始终建连失败的假连接，用类级计数器统计建连次数。"""

    attempts = 0

    def __init__(
        self,
        config: MCPServerItemConfig,
        _client_config: MCPClientConfig,
        _host_callbacks: Any = None,
    ) -> None:
        self.config = config
        self.last_error = "模拟连接失败"
        self.protocol_version = ""
        self.tools: list[Any] = []
        self.session: Any = None
        self._lifecycle_task = None

    async def connect(self) -> bool:
        _FailingConnection.attempts += 1
        return False

    async def close(self) -> None:
        self.session = None


@pytest.mark.asyncio
async def test_mcp_service_reload_retries_failed_servers_with_unchanged_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """配置未变但存在建连失败的服务器时，reload 重试失败项而不是整包重建。"""

    connect_results = [False, True]

    class _FakeConnection:
        def __init__(
            self,
            config: MCPServerItemConfig,
            _client_config: MCPClientConfig,
            _host_callbacks: Any,
        ) -> None:
            self.config = config
            self.last_error = ""
            self.protocol_version = ""
            self.tools: list[Any] = []
            self.session: Any = None
            self._lifecycle_task = None

        async def connect(self) -> bool:
            success = connect_results.pop(0) if connect_results else False
            if success:
                self.session = object()
                return True
            self.last_error = "模拟连接失败"
            return False

        async def close(self) -> None:
            self.session = None

    monkeypatch.setattr(mcp_manager_module, "MCPConnection", _FakeConnection)

    mcp_config = _mcp_config_with_slow_stdio()
    service = MCPService()
    await service.reload(mcp_config)

    assert service._manager is not None
    assert service._manager.connection_errors == {"slow_stdio": "模拟连接失败"}

    # 配置未变：reload 只重试失败的服务器并恢复连接
    await service.reload(mcp_config)

    assert service._manager is not None
    assert service._manager.server_count == 1
    assert service._manager.connection_errors == {}

    await service.close()


@pytest.mark.asyncio
async def test_mcp_service_auto_retry_budget_is_bounded_and_explicit_reload_resets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """自动重试有上限，耗尽后不再自动重试，但显式重载始终有效并重置预算。"""

    monkeypatch.setattr(mcp_service_module, "_CONNECTION_RETRY_BACKOFF_SECONDS", (0.01,))
    connect_attempts = {"count": 0}

    class _FakeConnection:
        def __init__(
            self,
            config: MCPServerItemConfig,
            _client_config: MCPClientConfig,
            _host_callbacks: Any = None,
        ) -> None:
            self.config = config
            self.last_error = ""
            self.protocol_version = ""
            self.tools: list[Any] = []
            self.session: Any = None
            self._lifecycle_task = None

        async def connect(self) -> bool:
            connect_attempts["count"] += 1
            self.last_error = "模拟连接失败"
            return False

        async def close(self) -> None:
            self.session = None

    monkeypatch.setattr(mcp_manager_module, "MCPConnection", _FakeConnection)
    warnings: List[str] = []
    monkeypatch.setattr(mcp_service_module, "logger", Mock(warning=warnings.append))
    mcp_config = _mcp_config_with_slow_stdio()

    service = MCPService()
    await service.reload(mcp_config)
    assert connect_attempts["count"] == 1

    # 退避序列长度为 1：一轮自动重试后预算耗尽，不再自动建连
    for _ in range(200):
        if service._connection_retry_task is None and connect_attempts["count"] >= 2:
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("后台自动重试未在期限内执行")
    assert connect_attempts["count"] == 2
    assert service._connection_retry_task is None

    # 显式重载：重置预算并立即重试一次，随后又自动重试一轮后停止
    await service.reload(mcp_config)
    for _ in range(200):
        if service._connection_retry_task is None and connect_attempts["count"] >= 4:
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("显式重载后的自动重试未在期限内执行")

    # 初始 1 次 + 首轮自动重试 1 次 + 显式重载立即重试 1 次 + 新一轮自动重试 1 次
    assert connect_attempts["count"] == 4
    assert any("slow_stdio" in warning and "自动重试" in warning for warning in warnings)
    assert any("已达上限" in warning for warning in warnings)
    assert service._manager is not None
    assert service._manager.connection_errors == {"slow_stdio": "模拟连接失败"}

    await service.close()


@pytest.mark.asyncio
async def test_mcp_service_retry_task_does_not_reopen_after_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """close 之后已派发的自动重试任务被取消，不再重新打开服务。"""

    monkeypatch.setattr(mcp_service_module, "_CONNECTION_RETRY_BACKOFF_SECONDS", (0.01,))
    monkeypatch.setattr(mcp_manager_module, "MCPConnection", _FailingConnection)
    mcp_config = _mcp_config_with_slow_stdio()
    service = MCPService()
    await service.reload(mcp_config)
    assert service._manager is not None
    assert service._connection_retry_task is not None

    await service.close()

    assert service._manager is None
    assert service._closed is True
    assert service._connection_retry_task is None

    # 退避期满后也不再有自动建连发生
    attempts_after_close = _FailingConnection.attempts
    await asyncio.sleep(0.05)
    assert _FailingConnection.attempts == attempts_after_close


@pytest.mark.asyncio
async def test_mcp_service_retry_task_rejected_by_manager_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重试任务绑定派发时的管理器实例：关停或换代理管理器后自动失效。"""

    monkeypatch.setattr(mcp_manager_module, "MCPConnection", _FailingConnection)
    stale_config = _mcp_config_with_slow_stdio()
    fresh_config = MCPConfig(
        servers=[MCPServerItemConfig(name="other_stdio", transport="stdio", command="uvx")],
    )
    service = MCPService()
    await service.reload(stale_config)
    stale_manager = service._manager
    assert stale_manager is not None
    attempts_after_stale = _FailingConnection.attempts

    await service.close()
    # 服务已关停：绑定旧管理器的重试任务在锁内直接退出
    await service._run_connection_retry(0.0, stale_manager)
    assert _FailingConnection.attempts == attempts_after_stale

    # 换配置重建后：旧管理器不再是当前管理器，重试任务同样拒绝执行
    await service.reload(fresh_config)
    assert service._manager is not None and service._manager is not stale_manager
    attempts_after_fresh = _FailingConnection.attempts
    await service._run_connection_retry(0.0, stale_manager)
    assert _FailingConnection.attempts == attempts_after_fresh

    await service.close()


@pytest.mark.asyncio
async def test_mcp_service_config_switch_invalidates_pending_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """退避等待期间配置切换：旧重试任务不再带着旧配置重建连接。"""

    monkeypatch.setattr(mcp_service_module, "_CONNECTION_RETRY_BACKOFF_SECONDS", (0.02,))
    connect_counts: dict[str, int] = {}
    connect_gate = asyncio.Event()

    class _FakeConnection:
        def __init__(
            self,
            config: MCPServerItemConfig,
            _client_config: MCPClientConfig,
            _host_callbacks: Any = None,
        ) -> None:
            self.config = config
            self.last_error = ""
            self.protocol_version = ""
            self.tools: list[Any] = []
            self.session: Any = None
            self._lifecycle_task = None

        async def connect(self) -> bool:
            connect_counts[self.config.name] = connect_counts.get(self.config.name, 0) + 1
            if self.config.name == "slow_stdio":
                self.last_error = "模拟连接失败"
                return False
            # 新配置的建连等待测试放行，模拟慢速握手占住重载锁
            await connect_gate.wait()
            self.session = object()
            return True

        async def close(self) -> None:
            self.session = None

    monkeypatch.setattr(mcp_manager_module, "MCPConnection", _FakeConnection)
    stale_config = _mcp_config_with_slow_stdio()
    fresh_config = MCPConfig(
        servers=[MCPServerItemConfig(name="other_stdio", transport="stdio", command="uvx")],
    )
    service = MCPService()
    await service.reload(stale_config)
    assert service._manager is not None
    assert service._manager.connection_errors == {"slow_stdio": "模拟连接失败"}

    # 新配置的重建持锁等待建连；期间旧退避任务醒来抢锁
    reload_task = asyncio.create_task(service.reload(fresh_config))
    await asyncio.sleep(0.05)
    assert not reload_task.done()
    connect_gate.set()
    await asyncio.wait_for(reload_task, timeout=5.0)

    assert service._manager is not None
    assert "other_stdio" in service._manager._connections
    # 旧任务要么被取消、要么在锁内按管理器实例失配退出，均不再建连
    for _ in range(200):
        if service._connection_retry_task is None:
            break
        await asyncio.sleep(0.01)
    assert service._connection_retry_task is None
    assert connect_counts == {"slow_stdio": 1, "other_stdio": 1}

    await service.close()


@pytest.mark.asyncio
async def test_mcp_service_ensure_initialized_same_signature_reuses_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同签名已初始化时 ensure_initialized 复用现有状态，不重建也不重置预算。"""

    monkeypatch.setattr(mcp_manager_module, "MCPConnection", _FailingConnection)
    mcp_config = _mcp_config_with_slow_stdio()
    service = MCPService()
    monkeypatch.setattr(service, "register_config_reload_callback", lambda: None)
    await service.reload(mcp_config)

    assert service._manager is not None
    assert service._manager.connection_errors == {"slow_stdio": "模拟连接失败"}
    attempts_before = _FailingConnection.attempts
    budget_before = service._connection_retry_attempts

    await service.ensure_initialized(mcp_config)

    # 未重建连接、未消耗也未重置自动重试预算
    assert _FailingConnection.attempts == attempts_before
    assert service._connection_retry_attempts == budget_before

    await service.close()


@pytest.mark.asyncio
async def test_mcp_service_ensure_initialized_does_not_wait_for_locked_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """后台重试持锁建连期间，同签名会话初始化直接复用已提交状态。"""

    monkeypatch.setattr(mcp_service_module, "_CONNECTION_RETRY_BACKOFF_SECONDS", (0.01,))
    mcp_config = _mcp_config_with_slow_stdio()
    handshake_entered = asyncio.Event()
    mode = {"connect": "fail"}

    class _HangingRetryConnection:
        def __init__(
            self,
            config: MCPServerItemConfig,
            _client_config: MCPClientConfig,
            _host_callbacks: Any = None,
        ) -> None:
            self.config = config
            self.last_error = ""
            self.protocol_version = ""
            self.tools: list[Any] = []
            self.session: Any = None
            self._lifecycle_task = None

        async def connect(self) -> bool:
            if mode["connect"] == "fail":
                self.last_error = "模拟连接失败"
                return False
            # 确认重试真实进入慢速握手分支，而非停在退避等待
            handshake_entered.set()
            await asyncio.sleep(30.0)
            return True

        async def close(self) -> None:
            self.session = None

    monkeypatch.setattr(mcp_manager_module, "MCPConnection", _HangingRetryConnection)
    service = MCPService()
    monkeypatch.setattr(service, "register_config_reload_callback", lambda: None)
    await service.reload(mcp_config)
    assert service._manager is not None

    # 首轮失败后安排退避；退避唤醒的重试进入慢速握手并持有重载锁
    mode["connect"] = "hang"
    await asyncio.wait_for(handshake_entered.wait(), timeout=5.0)

    # 同签名初始化无需等待持锁的重试，锁前快速复用已提交状态
    await asyncio.wait_for(service.ensure_initialized(mcp_config), timeout=1.0)
    assert service._manager is not None

    await asyncio.wait_for(service.close(), timeout=5.0)
    assert service._closed is True


@pytest.mark.asyncio
async def test_mcp_service_close_cancels_slow_retry_handshake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """关停时取消正在慢速握手的自动重试，不被长握手拖住关闭流程。"""

    monkeypatch.setattr(mcp_service_module, "_CONNECTION_RETRY_BACKOFF_SECONDS", (0.01,))
    mcp_config = _mcp_config_with_slow_stdio()
    handshake_entered = asyncio.Event()
    mode = {"connect": "fail"}

    class _HangingRetryConnection:
        def __init__(
            self,
            config: MCPServerItemConfig,
            _client_config: MCPClientConfig,
            _host_callbacks: Any = None,
        ) -> None:
            self.config = config
            self.last_error = ""
            self.protocol_version = ""
            self.tools: list[Any] = []
            self.session: Any = None
            self._lifecycle_task = None

        async def connect(self) -> bool:
            if mode["connect"] == "fail":
                self.last_error = "模拟连接失败"
                return False
            # 确认重试真实进入慢速握手分支，而非停在退避等待
            handshake_entered.set()
            await asyncio.sleep(30.0)
            return True

        async def close(self) -> None:
            self.session = None

    monkeypatch.setattr(mcp_manager_module, "MCPConnection", _HangingRetryConnection)
    service = MCPService()
    await service.reload(mcp_config)
    # 首轮失败后安排退避；退避唤醒的重试进入 30 秒慢速握手
    mode["connect"] = "hang"

    await asyncio.wait_for(handshake_entered.wait(), timeout=5.0)
    # close 取消慢速建连中的自动重试，不被 30 秒握手拖住
    await asyncio.wait_for(service.close(), timeout=5.0)
    assert service._closed is True
    assert service._connection_retry_task is None


@pytest.mark.asyncio
async def test_mcp_service_retry_keeps_healthy_server_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """自动重试只重建失败的服务器，健康连接不被重复拉起或替换。"""

    monkeypatch.setattr(mcp_service_module, "_CONNECTION_RETRY_BACKOFF_SECONDS", (0.01,))
    results = {"a": True, "b": False}
    created: List[str] = []

    class _FakeConnection:
        def __init__(
            self,
            config: MCPServerItemConfig,
            _client_config: MCPClientConfig,
            _host_callbacks: Any = None,
        ) -> None:
            self.config = config
            created.append(config.name)
            self.last_error = ""
            self.protocol_version = ""
            self.tools: list[Any] = []
            self.session: Any = None
            self._lifecycle_task = None

        async def connect(self) -> bool:
            if not results.get(self.config.name, False):
                self.last_error = "模拟连接失败"
                return False
            self.session = object()
            return True

        async def close(self) -> None:
            self.session = None

    monkeypatch.setattr(mcp_manager_module, "MCPConnection", _FakeConnection)
    mcp_config = MCPConfig(
        servers=[
            MCPServerItemConfig(name="a", transport="stdio", command="uvx"),
            MCPServerItemConfig(name="b", transport="stdio", command="uvx"),
        ],
    )
    service = MCPService()
    await service.reload(mcp_config)
    manager = service._manager
    assert manager is not None
    assert manager.connection_errors == {"b": "模拟连接失败"}
    connection_a = manager._connections["a"]
    assert created == ["a", "b"]

    # b 恢复后自动重试：只重建 b，a 的连接实例保持不变
    results["b"] = True
    for _ in range(200):
        if not manager.connection_errors:
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("后台自动重试未在期限内恢复 b 的连接")

    assert created == ["a", "b", "b"]
    assert manager._connections["a"] is connection_a
    assert manager.server_count == 2
    assert manager._connections["b"].session is not None
    assert service.get_status_snapshot()["server_count"] == 2

    # 全部服务器健康后同签名重载：直接跳过，不再建连
    await service.reload(mcp_config)
    assert created == ["a", "b", "b"]

    await service.close()


@pytest.mark.asyncio
async def test_mcp_service_cancelled_retry_completes_pending_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取消打断自动重试时，在建连接的清理仍完成后再传播取消。"""

    monkeypatch.setattr(mcp_service_module, "_CONNECTION_RETRY_BACKOFF_SECONDS", (0.01,))
    handshake_entered = asyncio.Event()
    closed_done = asyncio.Event()
    results = {"a": True, "b": False}
    mode = {"connect": "fail"}

    class _SlowCloseConnection:
        def __init__(
            self,
            config: MCPServerItemConfig,
            _client_config: MCPClientConfig,
            _host_callbacks: Any = None,
        ) -> None:
            self.config = config
            self.last_error = ""
            self.protocol_version = ""
            self.tools: list[Any] = []
            self.session: Any = None
            self._lifecycle_task = None

        async def connect(self) -> bool:
            if self.config.name == "b" and mode["connect"] == "hang":
                handshake_entered.set()
                await asyncio.sleep(30.0)
                return True
            if not results.get(self.config.name, False):
                self.last_error = "模拟连接失败"
                return False
            self.session = object()
            return True

        async def close(self) -> None:
            if self.config.name == "b" and mode["connect"] == "hang":
                await asyncio.sleep(0.2)
                closed_done.set()
                return
            self.session = None

    monkeypatch.setattr(mcp_manager_module, "MCPConnection", _SlowCloseConnection)
    mcp_config = MCPConfig(
        servers=[
            MCPServerItemConfig(name="a", transport="stdio", command="uvx"),
            MCPServerItemConfig(name="b", transport="stdio", command="uvx"),
        ],
    )
    service = MCPService()
    await service.reload(mcp_config)
    manager = service._manager
    assert manager is not None
    assert manager._connections["a"].session is not None

    # 退避唤醒的重试对 b 进入慢速握手
    mode["connect"] = "hang"
    retry_task = service._connection_retry_task
    assert retry_task is not None
    await asyncio.wait_for(handshake_entered.wait(), timeout=5.0)

    # 模拟关停路径对重试任务的取消
    retry_task.cancel()
    task_results = await asyncio.gather(retry_task, return_exceptions=True)
    assert isinstance(task_results[0], asyncio.CancelledError)

    # 取消已向上传播，但在建连接的清理在传播前完成
    assert closed_done.is_set()
    assert manager._connections["a"].session is not None

    await service.close()


@pytest.mark.asyncio
async def test_mcp_service_auto_retries_failed_connection_in_background(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一次建连失败后，服务在退避间隔后自动重试并在成功后恢复连接。"""

    monkeypatch.setattr(mcp_service_module, "_CONNECTION_RETRY_BACKOFF_SECONDS", (0.05,))
    mcp_config = _mcp_config_with_slow_stdio()
    connect_results = [False, True]

    class _FakeConnection:
        def __init__(
            self,
            config: MCPServerItemConfig,
            _client_config: MCPClientConfig,
            _host_callbacks: Any,
        ) -> None:
            self.config = config
            self.last_error = ""
            self.protocol_version = ""
            self.tools: list[Any] = []
            self.session: Any = None
            self._lifecycle_task = None

        async def connect(self) -> bool:
            success = connect_results.pop(0) if connect_results else False
            if success:
                self.session = object()
                return True
            self.last_error = "模拟连接失败"
            return False

        async def close(self) -> None:
            self.session = None

    monkeypatch.setattr(mcp_manager_module, "MCPConnection", _FakeConnection)
    warnings: List[str] = []
    monkeypatch.setattr(mcp_service_module, "logger", Mock(warning=warnings.append))

    service = MCPService()
    await service.reload(mcp_config)

    assert service._manager is not None
    assert service._manager.connection_errors == {"slow_stdio": "模拟连接失败"}

    # 等待后台按退避间隔自动重试并恢复连接
    for _ in range(200):
        if service._manager is not None and service._manager.server_count == 1:
            break
        await asyncio.sleep(0.01)
    else:
        pytest.fail("后台自动重试未在期限内恢复连接")

    assert service._manager is not None
    assert service._manager.connection_errors == {}
    assert connect_results == []
    assert any("slow_stdio" in warning and "自动重试" in warning for warning in warnings)

    await service.close()
