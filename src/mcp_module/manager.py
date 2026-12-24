"""
MaiSaka - MCP 管理器
管理所有 MCP 服务器连接，提供统一的工具发现与调用入口。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, List, Optional, Tuple

import asyncio

from src.cli.console import console
from src.common.logger import get_logger
from src.common.startup_diagnostics import diagnostic_stage
from src.core.tooling import (
    ToolExecutionResult,
    ToolInvocation,
    ToolSpec,
)

from .hooks import MCPHostCallbacks
from .models import (
    build_tool_annotation,
    build_tool_icon,
)

if TYPE_CHECKING:
    from src.config.official_configs import MCPClientConfig, MCPConfig, MCPServerItemConfig

# 连接层加载包含 SDK 子阶段，两者属于嵌套墙钟耗时，不能相加。
with diagnostic_stage("mcp.import_connection"):
    from .connection import MCPConnection

logger = get_logger("mcp_manager")


def resolve_mcp_connect_timeout_seconds(
    transport: str,
    *,
    http_timeout_seconds: float,
    read_timeout_seconds: float,
) -> float:
    """计算 MCP 服务连接建立阶段的等待超时秒数。"""

    if transport == "stdio":
        return min(300.0, max(5.0, float(read_timeout_seconds)))
    return min(60.0, max(5.0, float(http_timeout_seconds) + 5.0))


class MCPManager:
    """MCP 服务器连接管理器。"""

    def __init__(
        self,
        client_config: "MCPClientConfig",
        host_callbacks: Optional[MCPHostCallbacks] = None,
    ) -> None:
        """初始化 MCP 管理器。

        Args:
            client_config: MCP 客户端宿主能力配置。
            host_callbacks: 宿主侧能力回调集合。
        """

        self._client_config = client_config
        self._host_callbacks = host_callbacks or MCPHostCallbacks()
        self._connections: dict[str, MCPConnection] = {}
        self._connection_errors: dict[str, str] = {}
        self._server_configs: dict[str, MCPServerItemConfig] = {}
        self._tool_to_server: dict[str, str] = {}
        self._cached_tool_specs: Optional[Tuple[ToolSpec, ...]] = None
        self._status_change_callbacks: List[Callable[[], None]] = []

    @classmethod
    async def from_app_config(
        cls,
        mcp_config: "MCPConfig",
        host_callbacks: Optional[MCPHostCallbacks] = None,
        *,
        allow_empty: bool = False,
    ) -> Optional["MCPManager"]:
        """从官方配置创建并初始化 `MCPManager`。

        Args:
            mcp_config: 主程序中的 MCP 配置对象。
            host_callbacks: 宿主侧能力回调集合。
            allow_empty: 全部连接失败时是否仍返回包含诊断信息的管理器。

        Returns:
            Optional[MCPManager]: 初始化完成的管理器；无可用配置或全部连接失败时返回 ``None``。
        """

        configs = [server for server in mcp_config.servers if server.enabled] if mcp_config.enable else []
        if not configs:
            return None

        manager = cls(
            client_config=mcp_config.client,
            host_callbacks=host_callbacks,
        )
        await manager._connect_all(configs)

        if not manager._connections:
            console.print("[warning]⚠️ 所有 MCP 服务器连接失败[/warning]")
            return manager if allow_empty else None

        return manager

    async def _connect_all(self, configs: list["MCPServerItemConfig"]) -> None:
        """连接全部已配置的 MCP 服务器。

        Args:
            configs: 启用的服务器配置列表。
        """

        self._server_configs = {config.name.strip(): config for config in configs}
        connection_results = await self._connect_batch(configs)

        for config, connection, success in connection_results:
            server_name = config.name.strip()
            if not success:
                error_detail = connection.last_error or "连接失败"
                self._connection_errors[server_name] = error_detail
                logger.warning(
                    f"MCP 服务器连接失败: name={server_name} transport={config.transport} error={error_detail}"
                )
                continue

            registered_tool_count = self._register_connection(server_name, connection)
            console.print(
                f"[success]✓ MCP 服务器 '{server_name}' 已连接[/success] "
                f"[muted](工具 {registered_tool_count})[/muted]"
            )
        self._invalidate_tool_cache()

    async def retry_failed_servers(self) -> None:
        """只重建建连失败的服务器，已连接的健康服务器不受影响。

        重试成功的服务器补注册进连接表与工具表并挂接断连回调；仍失败的
        保留最新错误详情，等待下一轮退避或显式重载。
        """

        retry_configs = [self._server_configs[server_name] for server_name in self._connection_errors]
        if not retry_configs:
            return

        connection_results = await self._connect_batch(retry_configs)
        for config, connection, success in connection_results:
            server_name = config.name.strip()
            if not success:
                error_detail = connection.last_error or "连接失败"
                self._connection_errors[server_name] = error_detail
                logger.warning(
                    f"MCP 服务器重连失败: name={server_name} transport={config.transport} error={error_detail}"
                )
                continue

            self._connection_errors.pop(server_name, None)
            registered_tool_count = self._register_connection(server_name, connection)
            console.print(
                f"[success]✓ MCP 服务器 '{server_name}' 重连成功[/success] "
                f"[muted](工具 {registered_tool_count})[/muted]"
            )
        self._invalidate_tool_cache()

    async def _connect_batch(
        self,
        configs: list["MCPServerItemConfig"],
    ) -> List[Tuple["MCPServerItemConfig", MCPConnection, bool]]:
        """并行建连一批服务器，返回保持配置顺序的结果。

        建连批次被取消时，先连同仍在建连的连接一起完成清理，再传播原始
        异常，避免遗留半启动的子进程或会话。
        """

        pending_connections: List[MCPConnection] = []

        async def connect_one(config: "MCPServerItemConfig") -> tuple["MCPServerItemConfig", MCPConnection, bool]:
            """并行建立一个服务连接，但保持后续注册顺序稳定。"""

            connection = MCPConnection(
                config,
                self._client_config,
                self._host_callbacks,
            )
            pending_connections.append(connection)
            connect_timeout_seconds = resolve_mcp_connect_timeout_seconds(
                config.transport,
                http_timeout_seconds=config.http_timeout_seconds,
                read_timeout_seconds=config.read_timeout_seconds,
            )
            try:
                success = await asyncio.wait_for(
                    connection.connect(),
                    timeout=connect_timeout_seconds,
                )
            except TimeoutError:
                connection.last_error = f"连接超过 {connect_timeout_seconds:g} 秒"
                await connection.close()
                success = False
            return config, connection, success

        try:
            return await asyncio.gather(*(connect_one(config) for config in configs))
        except BaseException:
            # 已成功的连接尚未注册，但其持有任务仍在运行；先连同仍在建连
            # 的连接一起完成清理，再传播原始异常
            cleanup = asyncio.gather(*(connection.close() for connection in pending_connections))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
            raise

    def _register_connection(self, server_name: str, connection: MCPConnection) -> int:
        """登记已建连的服务器：注册工具并挂接断连回调。"""

        self._connections[server_name] = connection
        if connection._lifecycle_task is not None:
            connection._lifecycle_task.add_done_callback(lambda _task: self._on_connection_finished())
        return self._register_tools(server_name, connection)

    def _on_connection_finished(self) -> None:
        """连接持有任务结束：失效工具缓存并通知状态订阅者。"""

        self._invalidate_tool_cache()
        for callback in self._status_change_callbacks:
            callback()

    def add_status_change_callback(self, callback: Callable[[], None]) -> None:
        """注册连接状态变化回调，在连接持有任务结束后被调用。

        须在管理器建连完成后调用；重试建连成功的新连接同样会触发通知。
        """

        self._status_change_callbacks.append(callback)

    @property
    def connection_errors(self) -> dict[str, str]:
        """返回建连失败的服务器名到错误详情的映射。"""

        return dict(self._connection_errors)

    def get_status_snapshot(self) -> dict[str, Any]:
        """返回可跨线程读取的纯数据连接状态快照。"""

        servers: list[dict[str, Any]] = []
        for server_name, config in self._server_configs.items():
            connection = self._connections.get(server_name)
            servers.append(
                {
                    "name": server_name,
                    "transport": config.transport,
                    "connected": connection is not None and connection.session is not None,
                    "protocol_version": connection.protocol_version if connection is not None else "",
                    "tool_count": len(connection.tools) if connection is not None else 0,
                    "error": (
                        connection.last_error
                        if connection is not None
                        else self._connection_errors.get(server_name, "")
                    ),
                }
            )
        return {
            "initialized": True,
            "server_count": len(self._connections),
            "tool_count": self.tool_count,
            "servers": servers,
        }

    def _register_tools(self, server_name: str, connection: MCPConnection) -> int:
        """注册单个服务器暴露的 MCP 工具。"""

        registered_count = 0
        for tool in connection.tools:
            tool_name = str(tool.name)
            # 保留所有服务器的工具；裸名称兼容默认查找，统一注册表给重名项添加来源前缀。
            self._tool_to_server.setdefault(tool_name, server_name)
            registered_count += 1
        return registered_count

    def _build_tool_parameters_schema(self, tool: Any) -> dict[str, Any]:
        """构造单个 MCP 工具的参数 Schema。"""

        parameters_schema = (
            dict(tool.inputSchema)
            if hasattr(tool, "inputSchema") and tool.inputSchema
            else {"type": "object", "properties": {}}
        )
        parameters_schema.pop("$schema", None)
        return parameters_schema

    def _build_tool_output_schema(self, tool: Any) -> dict[str, Any] | None:
        """构造单个 MCP 工具的输出 Schema。"""

        output_schema = dict(tool.outputSchema) if hasattr(tool, "outputSchema") and tool.outputSchema else None
        if isinstance(output_schema, dict):
            output_schema.pop("$schema", None)
        return output_schema

    def _invalidate_tool_cache(self) -> None:
        self._cached_tool_specs = None

    def get_tool_specs(self) -> list[ToolSpec]:
        """获取全部已注册 MCP 工具的统一声明。"""

        if self._cached_tool_specs is not None:
            return list(self._cached_tool_specs)

        tool_specs: list[ToolSpec] = []
        for server_name, connection in self._connections.items():
            for tool in connection.tools:
                parameters_schema = self._build_tool_parameters_schema(tool)
                output_schema = self._build_tool_output_schema(tool)
                description = str(tool.description or f"来自 {server_name} 的 MCP 工具").strip()
                tool_specs.append(
                    ToolSpec(
                        name=str(tool.name),
                        title=str(tool.title or "") if hasattr(tool, "title") else "",
                        description=description,
                        parameters_schema=parameters_schema,
                        output_schema=output_schema,
                        provider_name="mcp",
                        provider_type="mcp",
                        icons=[
                            build_tool_icon(item)
                            for item in (tool.icons if hasattr(tool, "icons") and tool.icons else [])
                        ],
                        annotation=build_tool_annotation(tool.annotations if hasattr(tool, "annotations") else None),
                        metadata=(tool.meta if hasattr(tool, "meta") and tool.meta else {}) | {"server_name": server_name},
                    )
                )
        cached = tuple(tool_specs)
        self._cached_tool_specs = cached
        return list(cached)

    async def call_tool_invocation(self, invocation: ToolInvocation) -> ToolExecutionResult:
        """执行统一的 MCP 工具调用。

        Args:
            invocation: 统一工具调用请求。

        Returns:
            ToolExecutionResult: 统一工具执行结果。
        """

        tool_name = invocation.tool_name
        server_name = invocation.metadata.get("mcp_server_name") or self._tool_to_server.get(tool_name)
        if not server_name or server_name not in self._connections:
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error_message=f"MCP 工具 '{tool_name}' 未找到",
            )

        connection = self._connections[server_name]
        if not any(tool.name == tool_name for tool in connection.tools):
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error_message=f"MCP 服务器 '{server_name}' 未提供工具 '{tool_name}'",
            )
        return await connection.call_tool(tool_name, invocation.arguments)

    @property
    def server_count(self) -> int:
        """返回已连接 MCP 服务器数量。"""

        return len(self._connections)

    @property
    def tool_count(self) -> int:
        """返回已注册 MCP 工具总数。"""

        return sum(len(connection.tools) for connection in self._connections.values())

    async def close(self) -> None:
        """关闭所有 MCP 服务器连接。"""

        close_results = await asyncio.gather(
            *(connection.close() for connection in self._connections.values()),
            return_exceptions=True,
        )
        for close_result in close_results:
            if isinstance(close_result, Exception):
                console.print(f"[warning]⚠️ MCP 连接关闭失败: {close_result}[/warning]")
        self._connections.clear()
        self._connection_errors.clear()
        self._server_configs.clear()
        self._tool_to_server.clear()
        self._invalidate_tool_cache()
