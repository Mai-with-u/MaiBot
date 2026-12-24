"""进程级 MCP 运行时服务。

该服务在主事件循环中统一持有 MCP 连接，聊天 Runtime 只通过轻量 Provider
访问共享连接，避免每个聊天流重复启动 stdio 子进程和远程 HTTP 会话。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, AsyncIterator, Optional, Sequence, Type

import asyncio
import copy
import json
import threading

from src.common.logger import get_logger
from src.common.startup_diagnostics import diagnostic_stage
from src.core.tooling import ToolExecutionContext, ToolExecutionResult, ToolInvocation, ToolSpec

if TYPE_CHECKING:
    from src.config.official_configs import MCPConfig

    from .host_llm_bridge import MCPHostLLMBridge
    from .manager import MCPManager

logger = get_logger("mcp_service")

# 建连失败后的自动重试退避间隔（秒）。uvx/npx 等首次启动包含联网安装，网络稍慢就会
# 拖过建连超时；失败后按此间隔自动重试，序列耗尽即停止，等待配置变化或重启。
_CONNECTION_RETRY_BACKOFF_SECONDS = (5.0, 15.0)


def _load_manager_class() -> Type[MCPManager]:
    """只在线程中加载类定义，连接及其异步生命周期仍由 bot 循环创建。"""
    from .manager import MCPManager

    return MCPManager


def _load_sampling_bridge_class() -> Type[MCPHostLLMBridge]:
    """Sampling 未启用时，无需加载宿主大模型桥接依赖。"""
    from .host_llm_bridge import MCPHostLLMBridge

    return MCPHostLLMBridge


class MCPService:
    """在进程生命周期内复用 MCP 连接并支持安全热切换。"""

    def __init__(self) -> None:
        self._manager: Optional[MCPManager] = None
        self._config_signature = ""
        self._reload_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        self._active_leases: dict[int, int] = {}
        self._retired_managers: dict[int, MCPManager] = {}
        self._background_reload_tasks: set[asyncio.Task[None]] = set()
        self._reload_callback_registered = False
        self._connection_retry_attempts = 0
        self._connection_retry_task: Optional[asyncio.Task[None]] = None
        self._closed = False
        self._status_lock = threading.Lock()
        self._status_snapshot: dict[str, Any] = {
            "initialized": False,
            "server_count": 0,
            "tool_count": 0,
            "servers": [],
        }

    @staticmethod
    def _build_config_signature(mcp_config: "MCPConfig") -> str:
        """仅按有效运行时配置生成签名，停用草稿变化不会重启连接。"""

        enabled_servers = [server for server in mcp_config.servers if server.enabled] if mcp_config.enable else []
        client_config = mcp_config.client
        enabled_roots = [
            {"uri": root.uri.strip(), "name": root.name.strip()}
            for root in client_config.roots.items
            if root.enabled and root.uri.strip()
        ]
        return json.dumps(
            {
                "servers": [
                    {
                        "name": server.name.strip(),
                        "transport": server.transport,
                        "command": server.command.strip(),
                        "args": [str(argument) for argument in server.args],
                        "env": {str(key): str(value) for key, value in server.env.items()},
                        "url": server.url.strip(),
                        "headers": {str(key): str(value) for key, value in server.headers.items()},
                        "http_timeout_seconds": float(server.http_timeout_seconds),
                        "read_timeout_seconds": float(server.read_timeout_seconds),
                        "authorization": {
                            "mode": server.authorization.mode,
                            "bearer_token": server.authorization.bearer_token.strip(),
                        },
                    }
                    for server in enabled_servers
                ],
                "client": (
                    {
                        "client_name": client_config.client_name.strip() or "MaiBot",
                        "client_version": client_config.client_version.strip() or "1.0.0",
                        "roots": enabled_roots if client_config.roots.enable and enabled_roots else [],
                        "sampling": (
                            {
                                "task_name": client_config.sampling.task_name.strip() or "planner",
                                "tool_support": client_config.sampling.tool_support,
                            }
                            if client_config.sampling.enable
                            else None
                        ),
                    }
                    if enabled_servers
                    else None
                ),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    def register_config_reload_callback(self) -> None:
        """注册主配置热重载回调；重复调用不会重复注册。"""

        if self._reload_callback_registered:
            return

        from src.config.config import config_manager

        # MCP 连接仅在重建时读取 mcp 配置节，其余配置节变更无需重建
        config_manager.register_reload_callback(self.on_config_reload, sections=("mcp",))
        self._reload_callback_registered = True

    async def on_config_reload(self, changed_scopes: Sequence[str] | None = None) -> None:
        """在 bot 配置变化后按有效配置重建 MCP 连接。"""

        normalized_scopes = {str(scope).strip().lower() for scope in changed_scopes or ("bot",)}
        if "bot" not in normalized_scopes:
            return

        from src.config.config import config_manager

        self._schedule_reload(config_manager.get_global_config().mcp)

    def _schedule_reload(self, mcp_config: "MCPConfig") -> None:
        """后台执行热重载，避免阻塞配置文件监听器。"""

        reload_task = asyncio.create_task(
            self.reload(mcp_config),
            name="mcp_config_reload",
        )
        self._background_reload_tasks.add(reload_task)
        reload_task.add_done_callback(self._handle_background_reload_done)

    def _handle_background_reload_done(self, task: asyncio.Task[None]) -> None:
        """回收后台热重载任务并记录真实异常。"""

        self._background_reload_tasks.discard(task)
        if task.cancelled():
            return
        try:
            task.result()
        except Exception as exc:
            logger.exception(f"MCP 配置热重载失败: {exc}")

    async def ensure_initialized(self, mcp_config: "MCPConfig") -> None:
        """确保共享服务已按当前配置初始化。"""

        self.register_config_reload_callback()
        await self.reload(mcp_config)

    async def reload(self, mcp_config: "MCPConfig") -> None:
        """构建新一代连接并原子替换旧管理器。

        配置未变但存在建连失败的服务器时，不直接跳过而是按有限次数重试建连。
        """

        signature = self._build_config_signature(mcp_config)
        async with self._reload_lock:
            if not self._closed and signature == self._config_signature:
                current_manager = self._manager
                if (
                    current_manager is None
                    or not current_manager.connection_errors
                    or self._connection_retry_attempts >= len(_CONNECTION_RETRY_BACKOFF_SECONDS)
                ):
                    return
                # 配置未变但仍有建连失败的服务器：立即重试建连，计入有限重试预算
                self._connection_retry_attempts += 1
            else:
                # 新配置周期开启，重试预算重新计算
                self._connection_retry_attempts = 0

            self._closed = False
            new_manager: Optional[MCPManager] = None
            if mcp_config.enable and any(server.enabled for server in mcp_config.servers):
                # 阶段包含线程排队和模块加载；SDK 首次导入另在工作线程单独计时。
                # 后续配置重载只命中模块缓存，不应当作首次导入的性能数据。
                with diagnostic_stage("mcp.prepare_manager"):
                    manager_class = await asyncio.to_thread(_load_manager_class)
                host_callbacks = None
                if mcp_config.client.sampling.enable:
                    with diagnostic_stage("mcp.prepare_sampling_bridge"):
                        bridge_class = await asyncio.to_thread(_load_sampling_bridge_class)
                        host_callbacks = bridge_class(
                            sampling_task_name=mcp_config.client.sampling.task_name,
                        ).build_callbacks()
                with diagnostic_stage("mcp.connect_servers"):
                    new_manager = await manager_class.from_app_config(
                        mcp_config,
                        host_callbacks=host_callbacks,
                        allow_empty=True,
                    )

            async with self._state_lock:
                old_manager = self._manager
                self._manager = new_manager
                self._config_signature = signature
                close_immediately = self._retire_manager_locked(old_manager)

            self._update_status_snapshot(new_manager)
            if new_manager is not None:
                new_manager.add_status_change_callback(lambda: self._refresh_manager_status(new_manager))
            if close_immediately is not None:
                await close_immediately.close()

            self._resolve_connection_retry(mcp_config, new_manager)

            if new_manager is None:
                logger.info("MCP 共享服务当前没有启用的服务器")
            else:
                logger.info(
                    f"MCP 共享服务已加载：服务器 {new_manager.server_count} 个，工具 {new_manager.tool_count} 个"
                )

    def _resolve_connection_retry(self, mcp_config: "MCPConfig", new_manager: Optional[MCPManager]) -> None:
        """按本次重建结果安排或停止建连失败的自动重试。"""

        # 上一轮遗留的等待任务先取消，以本次结果重新决策
        self._cancel_connection_retry_task()
        failed_servers = new_manager.connection_errors if new_manager is not None else {}
        if not failed_servers:
            self._connection_retry_attempts = 0
            return

        if self._connection_retry_attempts >= len(_CONNECTION_RETRY_BACKOFF_SECONDS):
            logger.warning(
                f"MCP 服务器建连失败且自动重试已达上限: servers={sorted(failed_servers)} "
                f"attempts={self._connection_retry_attempts}"
            )
            return
        backoff_seconds = _CONNECTION_RETRY_BACKOFF_SECONDS[self._connection_retry_attempts]
        self._schedule_connection_retry(mcp_config, backoff_seconds)
        logger.warning(f"MCP 服务器建连失败: servers={sorted(failed_servers)}, 将在 {backoff_seconds:g} 秒后自动重试")

    def _schedule_connection_retry(self, mcp_config: "MCPConfig", delay_seconds: float) -> None:
        """按退避间隔在后台安排一次建连重试。"""

        self._connection_retry_task = asyncio.create_task(
            self._run_connection_retry(delay_seconds, mcp_config),
            name="mcp_connection_retry",
        )

    def _cancel_connection_retry_task(self) -> None:
        """取消尚未触发的自动重试任务；任务只处于退避等待中，不会在建连中途被打断。"""

        task = self._connection_retry_task
        self._connection_retry_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _run_connection_retry(self, delay_seconds: float, mcp_config: "MCPConfig") -> None:
        """退避等待后经热重载路径重试建连；等待期间配置变化或服务关闭则放弃。"""

        await asyncio.sleep(delay_seconds)
        if self._closed or self._build_config_signature(mcp_config) != self._config_signature:
            return
        self._schedule_reload(mcp_config)

    def _retire_manager_locked(self, manager: Optional[MCPManager]) -> Optional[MCPManager]:
        """在持有状态锁时退休旧管理器，并决定是否可立即关闭。"""

        if manager is None:
            return None
        manager_id = id(manager)
        if self._active_leases.get(manager_id, 0) > 0:
            self._retired_managers[manager_id] = manager
            return None
        return manager

    @asynccontextmanager
    async def _lease_manager(self) -> AsyncIterator[Optional[MCPManager]]:
        """租用当前管理器，防止热重载关闭仍在执行工具的连接。"""

        manager: Optional[MCPManager]
        manager_id = 0
        async with self._state_lock:
            manager = self._manager
            if manager is not None:
                manager_id = id(manager)
                self._active_leases[manager_id] = self._active_leases.get(manager_id, 0) + 1

        try:
            yield manager
        finally:
            manager_to_close: Optional[MCPManager] = None
            if manager is not None:
                async with self._state_lock:
                    lease_count = self._active_leases.get(manager_id, 0) - 1
                    if lease_count > 0:
                        self._active_leases[manager_id] = lease_count
                    else:
                        self._active_leases.pop(manager_id, None)
                        manager_to_close = self._retired_managers.pop(manager_id, None)
            if manager_to_close is not None:
                await manager_to_close.close()

    async def list_tools(self) -> list[ToolSpec]:
        """列出共享管理器当前可用的工具。"""

        async with self._lease_manager() as manager:
            return manager.get_tool_specs() if manager is not None else []

    async def call_tool_invocation(
        self,
        invocation: ToolInvocation,
        context: Optional[ToolExecutionContext] = None,
    ) -> ToolExecutionResult:
        """调用共享 MCP 工具，并保留聊天执行上下文用于审计。"""

        async with self._lease_manager() as manager:
            if manager is None:
                return ToolExecutionResult(
                    tool_name=invocation.tool_name,
                    success=False,
                    error_message="MCP 共享服务尚未连接任何服务器",
                )
            result = await manager.call_tool_invocation(invocation)

        if context is not None:
            result.metadata.setdefault("chat_session_id", context.session_id)
            result.metadata.setdefault("chat_stream_id", context.stream_id)
        return result

    def get_status_snapshot(self) -> dict[str, Any]:
        """返回不含异步连接对象的线程安全状态副本。"""

        with self._status_lock:
            return copy.deepcopy(self._status_snapshot)

    def _refresh_manager_status(self, manager: MCPManager) -> None:
        """在主循环发布断连状态，避免旧连接清理覆盖新一代管理器快照。"""

        if manager is self._manager:
            self._update_status_snapshot(manager)

    def _update_status_snapshot(
        self,
        manager: Optional[MCPManager],
        *,
        initialized: bool = True,
    ) -> None:
        snapshot = (
            manager.get_status_snapshot()
            if manager is not None
            else {
                "initialized": initialized,
                "server_count": 0,
                "tool_count": 0,
                "servers": [],
            }
        )
        with self._status_lock:
            self._status_snapshot = snapshot

    async def close(self) -> None:
        """关闭当前及已退休的全部管理器。"""

        # 退避等待中的重试任务直接取消，避免关闭流程被最长 15 秒的等待拖住；
        # 已触发进入热重载的任务由下方统一等待收敛
        retry_task = self._connection_retry_task
        self._connection_retry_task = None
        if retry_task is not None and not retry_task.done():
            retry_task.cancel()
            await asyncio.gather(retry_task, return_exceptions=True)

        pending_reload_tasks = [
            task for task in self._background_reload_tasks if not task.done()
        ]
        if pending_reload_tasks:
            await asyncio.gather(*pending_reload_tasks, return_exceptions=True)

        async with self._reload_lock:
            async with self._state_lock:
                current_manager = self._manager
                self._manager = None
                managers = list(self._retired_managers.values())
                self._retired_managers.clear()
                if current_manager is not None:
                    managers.append(current_manager)
                self._config_signature = ""
                self._closed = True

            if managers:
                await asyncio.gather(*(manager.close() for manager in managers), return_exceptions=True)
            self._update_status_snapshot(None, initialized=False)


_mcp_service = MCPService()


def get_mcp_service() -> MCPService:
    """获取进程级 MCP 服务单例。"""

    return _mcp_service
