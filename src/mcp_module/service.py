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
        signature = self._build_config_signature(mcp_config)
        if self._reuse_committed_signature(signature):
            # 锁前无 await 的复用检查：后台重试或热重载持锁建连期间，新会话
            # 的初始化无需等待，直接复用已提交状态；未命中再进锁内复查
            return
        async with self._reload_lock:
            if self._reuse_committed_signature(signature):
                # 等待期间并发初始化已提交同签名状态
                return
            await self._rebuild_locked(mcp_config, signature)

    def _reuse_committed_signature(self, signature: str) -> bool:
        """同签名且服务未关闭时，已提交状态可直接复用。

        含存在建连失败的情形（由自动重试收敛）与无启用服务器的空管理器。
        """

        return not self._closed and signature == self._config_signature

    async def reload(self, mcp_config: "MCPConfig") -> None:
        """构建新一代连接并原子替换旧管理器。

        同签名已提交时：全部服务器健康则跳过；存在建连失败则视为新一轮
        恢复——重置自动重试预算并立即重试失败的服务器，已连接的健康服务
        器不受影响，仍失败则按退避继续。
        """

        signature = self._build_config_signature(mcp_config)
        async with self._reload_lock:
            if self._reuse_committed_signature(signature):
                manager = self._manager
                if manager is None or not manager.connection_errors:
                    return
                # 同签名存在建连失败：显式重载重置预算并立即重试失败服务器
                self._connection_retry_attempts = 0
                await self._retry_failed_connections_locked(manager)
                return
            await self._rebuild_locked(mcp_config, signature)

    async def _rebuild_locked(self, mcp_config: "MCPConfig", signature: str) -> None:
        """构建新一代连接并原子替换旧管理器（须持有 _reload_lock）。"""

        self._closed = False
        # 新一代连接开启，自动重试预算重新计算
        self._connection_retry_attempts = 0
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

        self._resolve_connection_retry(new_manager)

        if new_manager is None:
            logger.info("MCP 共享服务当前没有启用的服务器")
        else:
            logger.info(
                f"MCP 共享服务已加载：服务器 {new_manager.server_count} 个，工具 {new_manager.tool_count} 个"
            )

    async def _retry_failed_connections_locked(self, manager: MCPManager) -> None:
        """立即重试建连失败的服务器并按结果安排后续退避（须持有 _reload_lock）。"""

        self._cancel_connection_retry_task()
        await manager.retry_failed_servers()
        self._update_status_snapshot(manager)
        self._resolve_connection_retry(manager)

    def _resolve_connection_retry(self, manager: Optional[MCPManager]) -> None:
        """按当前建连结果安排或停止自动重试（须持有 _reload_lock）。"""

        self._cancel_connection_retry_task()
        if manager is None or not manager.connection_errors:
            self._connection_retry_attempts = 0
            return
        failed_servers = manager.connection_errors

        if self._connection_retry_attempts >= len(_CONNECTION_RETRY_BACKOFF_SECONDS):
            logger.warning(
                f"MCP 服务器建连失败且自动重试已达上限: servers={sorted(failed_servers)} "
                f"attempts={self._connection_retry_attempts}"
            )
            return
        backoff_seconds = _CONNECTION_RETRY_BACKOFF_SECONDS[self._connection_retry_attempts]
        self._connection_retry_attempts += 1
        retry_task = asyncio.create_task(
            self._run_connection_retry(backoff_seconds, manager),
            name="mcp_connection_retry",
        )
        self._connection_retry_task = retry_task
        retry_task.add_done_callback(self._handle_connection_retry_done)
        logger.warning(f"MCP 服务器建连失败: servers={sorted(failed_servers)}, 将在 {backoff_seconds:g} 秒后自动重试")

    def _handle_connection_retry_done(self, task: asyncio.Task[None]) -> None:
        """自动重试任务结束后清理引用并记录真实异常。"""

        if self._connection_retry_task is task:
            self._connection_retry_task = None
        if task.cancelled():
            return
        try:
            task.result()
        except Exception as exc:
            logger.exception(f"MCP 自动重试失败: {exc}")

    def _cancel_connection_retry_task(self) -> None:
        """取消尚未结束的自动重试任务（须持有 _reload_lock）。

        重试任务只在取得该锁后才建连，此刻必然处于退避等待或等锁状态，
        不会被在建连中途打断；关停路径在锁外取消时，建连中的清理由
        管理器的取消保护完成。
        """

        task = self._connection_retry_task
        self._connection_retry_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _run_connection_retry(self, delay_seconds: float, target_manager: MCPManager) -> None:
        """退避等待后只重试目标管理器中建连失败的服务器，成功即恢复。

        任务绑定派发时的管理器实例：关停、配置切换或新一轮重建后
        self._manager 不再是该实例，本任务在锁内自动失效退出，无需额外
        的轮次或配置代次校验。
        """

        await asyncio.sleep(delay_seconds)
        while True:
            async with self._reload_lock:
                if self._closed or self._manager is not target_manager:
                    return
                await target_manager.retry_failed_servers()
                self._update_status_snapshot(target_manager)
                failed_servers = target_manager.connection_errors
                if not failed_servers:
                    self._connection_retry_attempts = 0
                    logger.info("MCP 建连失败的服务器已全部恢复")
                    return
                if self._connection_retry_attempts >= len(_CONNECTION_RETRY_BACKOFF_SECONDS):
                    logger.warning(
                        f"MCP 服务器建连失败且自动重试已达上限: servers={sorted(failed_servers)} "
                        f"attempts={self._connection_retry_attempts}"
                    )
                    return
                next_backoff_seconds = _CONNECTION_RETRY_BACKOFF_SECONDS[self._connection_retry_attempts]
                self._connection_retry_attempts += 1
            await asyncio.sleep(next_backoff_seconds)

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

        # 自动重试任务先取消：退避等待不应拖住关停窗口；若重试正在建连，
        # 取消会中断握手，在建连接的清理由管理器的取消保护完成后任务才结束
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
            # 等待收敛的在途热重载可能又安排了新的自动重试任务，锁内再次取消
            lingering_retry = self._connection_retry_task
            self._connection_retry_task = None
            if lingering_retry is not None and not lingering_retry.done():
                lingering_retry.cancel()
                await asyncio.gather(lingering_retry, return_exceptions=True)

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
