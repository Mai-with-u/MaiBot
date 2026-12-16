"""
MaiSaka - 单个 MCP 服务器连接管理
封装单个 MCP 服务器的连接生命周期：连接 → 发现工具 → 调用工具 → 断开。
"""

from __future__ import annotations

from contextlib import AsyncExitStack
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Callable, Optional, Set, cast

import anyio
import asyncio
import httpx
import logging
import sys

from src.cli.console import console
from src.common.http_client import get_shared_ssl_context, get_shared_ssl_context_async
from src.common.startup_diagnostics import diagnostic_stage
from src.core.tooling import ToolExecutionResult

from .hooks import MCPHostCallbacks
from .models import build_tool_content_items
from .stdio_filter import tolerant_stdio_client

if TYPE_CHECKING:
    from mcp.client.session import ListRootsFnT, SamplingFnT

    from src.config.official_configs import MCPClientConfig, MCPServerItemConfig

# 已有 SDK 模块时可能命中缓存或等待另一线程；与首次导入阶段区分。
_sdk_import_stage = "mcp.resolve_sdk" if "mcp" in sys.modules else "mcp.import_sdk"
with diagnostic_stage(_sdk_import_stage):
    from mcp import ClientSession, types as mcp_types
    from mcp.client.sse import sse_client
    from mcp.client.stdio import StdioServerParameters
    from mcp.client.streamable_http import streamable_http_client

logger = logging.getLogger(__name__)
MAX_MCP_PAGES = 200


class _MonitoredReadStream:
    """包装底层 read_stream，在非主动关闭断开或 EOF 时立即触发连接生命周期退出。"""

    def __init__(
        self,
        inner: Any,
        on_disconnect: Callable[[str], None],
    ) -> None:
        self._inner = inner
        self._on_disconnect = on_disconnect
        self._last_stream_error = ""

    async def __aenter__(self) -> "_MonitoredReadStream":
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
        return await self._inner.__aexit__(exc_type, exc_val, exc_tb)

    def __aiter__(self) -> "_MonitoredReadStream":
        return self

    async def __anext__(self) -> Any:
        try:
            return await self.receive()
        except anyio.EndOfStream:
            raise StopAsyncIteration from None

    async def receive(self) -> Any:
        try:
            item = await self._inner.receive()
        except (anyio.EndOfStream, anyio.ClosedResourceError) as exc:
            detail = self._last_stream_error or (
                "MCP 服务器连接已断开 (EOF)"
                if isinstance(exc, anyio.EndOfStream)
                else "MCP 读取流已关闭"
            )
            self._on_disconnect(detail)
            raise
        if isinstance(item, Exception):
            self._last_stream_error = str(item).strip() or item.__class__.__name__
        return item

    async def aclose(self) -> None:
        await self._inner.aclose()

    def close(self) -> None:
        self._inner.close()

    def receive_nowait(self) -> Any:
        return self._inner.receive_nowait()

    def clone(self) -> "_MonitoredReadStream":
        return _MonitoredReadStream(self._inner.clone(), self._on_disconnect)

    def statistics(self) -> Any:
        return self._inner.statistics()


def note_mcp_cursor(cursor: Optional[str], seen_cursors: Set[str], page: int, server_name: str) -> Optional[str]:
    """拒绝重复游标和超长分页，避免坏 MCP 服务端把列表拉取卡死。"""

    if page >= MAX_MCP_PAGES:
        raise RuntimeError(f"MCP 服务器 '{server_name}' 分页超过 {MAX_MCP_PAGES} 页")
    if not cursor:
        return None
    if cursor in seen_cursors:
        raise RuntimeError(f"MCP 服务器 '{server_name}' 分页游标重复")
    seen_cursors.add(cursor)
    return cursor


def build_mcp_http_headers(server_config: "MCPServerItemConfig") -> dict[str, str]:
    """构建远程 HTTP/SSE 连接需要附加的请求头（含 Bearer 认证）。"""

    headers = {str(key): str(value) for key, value in server_config.headers.items()}
    token = server_config.authorization.bearer_token.strip()
    if server_config.authorization.mode == "bearer" and token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


class MCPConnection:
    """管理单个 MCP 服务器的连接生命周期。"""

    def __init__(
        self,
        config: "MCPServerItemConfig",
        client_config: "MCPClientConfig",
        host_callbacks: Optional[MCPHostCallbacks] = None,
    ) -> None:
        """初始化单个 MCP 连接。

        Args:
            config: 当前服务器的官方配置。
            client_config: MCP 客户端宿主能力配置。
            host_callbacks: 宿主侧能力回调集合。
        """

        self.config = config
        self.client_config = client_config
        self.host_callbacks = host_callbacks or MCPHostCallbacks()

        self.session: Optional[ClientSession] = None
        self.server_capabilities: Optional[Any] = None
        self.tools: list[Any] = []
        self.protocol_version: str = ""
        self.last_error: str = ""

        self._http_client: Optional[httpx.AsyncClient] = None
        self._session_id_getter: Optional[Callable[[], str | None]] = None
        self._exit_stack = AsyncExitStack()
        self._lifecycle_task: Optional[asyncio.Task[None]] = None
        self._ready: Optional[asyncio.Future[bool]] = None
        self._close_requested = asyncio.Event()
        self._transport_closed = asyncio.Event()
        self._transport_error: str = ""

    @property
    def _server_name(self) -> str:
        return self.config.name.strip()

    @property
    def session_id(self) -> str:
        """返回当前连接协商得到的 MCP 会话标识。

        Returns:
            str: 当前会话 ID；无会话时返回空字符串。
        """

        if self._session_id_getter is None:
            return ""
        return self._session_id_getter() or ""

    def _mark_transport_disconnected(self, reason: str) -> None:
        if self._close_requested.is_set():
            return
        if reason and not self._transport_error:
            self._transport_error = reason
        self._transport_closed.set()

    async def connect(self) -> bool:
        """连接到 MCP 服务器并发现可用工具。

        Returns:
            bool: `True` 表示连接成功，`False` 表示失败。
        """

        if self._lifecycle_task is None or self._lifecycle_task.done():
            self.last_error = ""
            self._ready = asyncio.get_running_loop().create_future()
            self._close_requested = asyncio.Event()
            self._transport_closed = asyncio.Event()
            self._transport_error = ""
            self._lifecycle_task = asyncio.create_task(self._run_connection(self._ready))

        assert self._ready is not None
        try:
            return await asyncio.shield(self._ready) and self.session is not None
        except asyncio.CancelledError:
            await self.close()
            raise

    async def _run_connection(self, ready: asyncio.Future[bool]) -> None:
        """由同一持续运行的任务进入、持有和退出 SDK 的异步作用域。"""
        try:
            async with self._exit_stack:
                read_stream, write_stream = await self._connect_transport()
                monitored_read_stream = _MonitoredReadStream(read_stream, self._mark_transport_disconnected)
                session = await self._create_client_session(monitored_read_stream, write_stream)
                self.session = session
                initialize_result = await session.initialize()
                self.server_capabilities = initialize_result.capabilities
                self.protocol_version = str(initialize_result.protocolVersion)

                self.tools = await self._list_tools() if self.supports_tools() else []
                ready.set_result(True)
                try:
                    close_wait = asyncio.create_task(self._close_requested.wait())
                    disconnect_wait = asyncio.create_task(self._transport_closed.wait())
                    try:
                        await asyncio.wait({close_wait, disconnect_wait}, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        for wait_task in (close_wait, disconnect_wait):
                            if not wait_task.done():
                                wait_task.cancel()
                        await asyncio.gather(close_wait, disconnect_wait, return_exceptions=True)
                    if self._transport_closed.is_set() and not self._close_requested.is_set():
                        self.last_error = self._transport_error or "MCP 服务器连接已断开"
                        logger.warning("MCP 服务器 '%s' 连接已断开: %s", self._server_name, self.last_error)
                finally:
                    self.session = None
        except Exception as exc:
            self.last_error = str(exc).strip() or exc.__class__.__name__
            logger.exception("MCP 服务器 '%s' 连接失败或异常断开", self._server_name)
        finally:
            self.session = None
            self.server_capabilities = None
            self.tools = []
            self.protocol_version = ""
            self._http_client = None
            self._session_id_getter = None
            self._exit_stack = AsyncExitStack()
            if not ready.done():
                ready.set_result(False)

    async def _connect_transport(self) -> tuple[Any, Any]:
        """根据配置建立底层传输连接。

        Returns:
            tuple[Any, Any]: 读写流对象。
        """

        if self.config.transport == "stdio":
            return await self._connect_stdio()
        if self.config.transport in {"streamable_http", "sse"}:
            # SDK 的客户端工厂是同步回调，提前异步准备其共享证书。
            await get_shared_ssl_context_async()
        if self.config.transport == "streamable_http":
            return await self._connect_streamable_http()
        if self.config.transport == "sse":
            return await self._connect_sse()

        raise ValueError(f"MCP 服务器 '{self._server_name}' 使用了未知传输类型: {self.config.transport}")

    async def _connect_stdio(self) -> tuple[Any, Any]:
        """建立 stdio 传输连接。

        Returns:
            tuple[Any, Any]: 读写流对象。
        """

        command = self.config.command.strip()
        if not command:
            raise ValueError(f"MCP 服务器 '{self._server_name}' 缺少 stdio command 配置")

        params = StdioServerParameters(
            command=command,
            args=[str(argument) for argument in self.config.args],
            env={str(key): str(value) for key, value in self.config.env.items()},
        )
        # 容错包装：丢弃违规 server 写到 stdout 的非 JSON 噪声以防 initialize 失败；详见 stdio_filter.py。
        return await self._exit_stack.enter_async_context(tolerant_stdio_client(params))

    async def _connect_streamable_http(self) -> tuple[Any, Any]:
        """建立 Streamable HTTP 传输连接。

        Returns:
            tuple[Any, Any]: 读写流对象。
        """

        url = self.config.url.strip()
        if not url:
            raise ValueError(f"MCP 服务器 '{self._server_name}' 缺少 Streamable HTTP url 配置")

        self._http_client = await self._exit_stack.enter_async_context(self._build_http_client())
        read_stream, write_stream, session_id_getter = await self._exit_stack.enter_async_context(
            streamable_http_client(
                url=url,
                http_client=self._http_client,
                terminate_on_close=True,
            )
        )
        self._session_id_getter = session_id_getter
        return read_stream, write_stream

    async def _connect_sse(self) -> tuple[Any, Any]:
        """建立 SSE 传输连接。

        Returns:
            tuple[Any, Any]: 读写流对象。
        """

        url = self.config.url.strip()
        if not url:
            raise ValueError(f"MCP 服务器 '{self._server_name}' 缺少 SSE url 配置")

        read_stream, write_stream = await self._exit_stack.enter_async_context(
            sse_client(
                url=url,
                headers=build_mcp_http_headers(self.config),
                timeout=float(self.config.http_timeout_seconds),
                sse_read_timeout=float(self.config.read_timeout_seconds),
                httpx_client_factory=self._build_http_client,
            )
        )
        return read_stream, write_stream

    def _build_http_client(
        self,
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        """构建 httpx 客户端。

        Args:
            headers: 合并到配置请求头的额外请求头。
            timeout: 覆盖的 httpx 超时配置。
            auth: 附加认证。

        Returns:
            httpx.AsyncClient: 预配置的异步 HTTP 客户端。
        """

        del auth
        merged_headers = build_mcp_http_headers(self.config)
        if headers:
            merged_headers.update(headers)
        http_timeout = float(self.config.http_timeout_seconds)
        read_timeout = float(self.config.read_timeout_seconds)
        return httpx.AsyncClient(
            verify=get_shared_ssl_context(),
            headers=merged_headers,
            timeout=timeout
            or httpx.Timeout(
                connect=http_timeout,
                read=read_timeout,
                write=http_timeout,
                pool=http_timeout,
            ),
        )

    async def _create_client_session(self, read_stream: Any, write_stream: Any) -> ClientSession:
        """创建并返回 MCP `ClientSession`。

        Args:
            read_stream: 底层读取流。
            write_stream: 底层写入流。

        Returns:
            ClientSession: 已初始化的 MCP `ClientSession` 实例。
        """

        list_roots_callback = self._build_list_roots_callback()
        sampling_callback = (
            self.host_callbacks.sampling_callback
            if self.client_config.sampling.enable and self.host_callbacks.sampling_callback is not None
            else None
        )

        if self.client_config.sampling.enable and sampling_callback is None:
            console.print(
                f"[warning]⚠️ MCP 服务器 '{self._server_name}' 已启用 sampling 配置，但宿主未提供 sampling 回调，当前不会声明该能力[/warning]"
            )

        return await self._exit_stack.enter_async_context(
            ClientSession(
                read_stream,
                write_stream,
                read_timeout_seconds=timedelta(seconds=float(self.config.read_timeout_seconds)),
                sampling_callback=cast(Optional["SamplingFnT"], sampling_callback),
                list_roots_callback=cast(Optional["ListRootsFnT"], list_roots_callback),
                client_info=self._build_client_info(),
                sampling_capabilities=self._build_sampling_capabilities(sampling_callback),
            )
        )

    def _build_client_info(self) -> mcp_types.Implementation:
        """构建 MCP 客户端实现信息。"""

        return mcp_types.Implementation(
            name=self.client_config.client_name.strip() or "MaiBot",
            version=self.client_config.client_version.strip() or "1.0.0",
        )

    def _build_sampling_capabilities(self, sampling_callback: Any) -> mcp_types.SamplingCapability | None:
        """构建 Sampling 能力声明。"""

        if sampling_callback is None:
            return None

        tools_capability = (
            mcp_types.SamplingToolsCapability()
            if self.client_config.sampling.tool_support
            else None
        )
        return mcp_types.SamplingCapability(
            # 宿主尚未实现 includeContext 的上下文收集，不声明该能力。
            context=None,
            tools=tools_capability,
        )

    def _build_list_roots_callback(self) -> Any | None:
        """构建 Roots 列表回调。"""

        if not self.client_config.roots.enable:
            return None
        enabled_roots = [
            (root.uri.strip(), root.name.strip())
            for root in self.client_config.roots.items
            if root.enabled and root.uri.strip()
        ]
        if not enabled_roots:
            return None

        async def _list_roots(context: Any) -> mcp_types.ListRootsResult:
            """返回当前客户端声明的 Roots 列表。"""

            del context
            roots = [
                mcp_types.Root(uri=cast(Any, uri), name=name or None)
                for uri, name in enabled_roots
            ]
            return mcp_types.ListRootsResult(roots=roots)

        return _list_roots

    def supports_tools(self) -> bool:
        """判断服务端是否声明支持 Tools。"""

        return bool(self.server_capabilities is not None and self.server_capabilities.tools is not None)

    async def _list_tools(self) -> list[Any]:
        """分页加载服务端暴露的全部工具。"""

        session = self.session
        if session is None:
            return []

        async def fetch(cursor: Optional[str]) -> Any:
            return await session.list_tools(cursor=cursor)

        return await self._collect_pages(fetch, lambda result: list(result.tools or []))

    async def _collect_pages(self, fetch: Callable[[Optional[str]], Any], extract: Callable[[Any], list[Any]]) -> list[Any]:
        """分页拉取，重复游标或超过页数上限时立刻失败，避免坏服务端死循环。"""

        collected: list[Any] = []
        cursor: Optional[str] = None
        seen_cursors: Set[str] = set()
        for page in range(MAX_MCP_PAGES):
            cursor = note_mcp_cursor(cursor, seen_cursors, page, self._server_name)
            result = await fetch(cursor)
            collected.extend(extract(result))
            next_cursor = result.nextCursor
            if not next_cursor:
                return collected
            cursor = str(next_cursor)
        note_mcp_cursor(cursor, seen_cursors, MAX_MCP_PAGES, self._server_name)
        return collected

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> ToolExecutionResult:
        """调用 MCP 工具并返回统一执行结果。

        Args:
            tool_name: 工具名称。
            arguments: 工具参数字典。

        Returns:
            ToolExecutionResult: 统一执行结果。
        """

        if self.session is None:
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error_message=f"MCP 服务器 '{self._server_name}' 未连接",
                metadata={"server_name": self._server_name},
            )

        try:
            result = await self.session.call_tool(
                tool_name,
                arguments=arguments,
                read_timeout_seconds=timedelta(seconds=float(self.config.read_timeout_seconds)),
            )
        except (anyio.ClosedResourceError, anyio.BrokenResourceError, anyio.EndOfStream) as exc:
            detail = self._transport_error or str(exc).strip() or exc.__class__.__name__
            self._mark_transport_disconnected(detail)
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error_message=f"MCP 工具 '{tool_name}' 执行失败: {detail}",
                metadata={"server_name": self._server_name},
            )
        except Exception as exc:
            detail = str(exc).strip() or exc.__class__.__name__
            if self._transport_closed.is_set() and self._transport_error:
                detail = self._transport_error
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error_message=f"MCP 工具 '{tool_name}' 执行失败: {detail}",
                metadata={"server_name": self._server_name},
            )

        content_items = build_tool_content_items(list(result.content or []))
        text_parts = [item.text.strip() for item in content_items if item.content_type == "text" and item.text.strip()]
        structured_content = result.structuredContent
        is_error = bool(result.isError)
        history_content = "\n".join(text_parts).strip()
        error_message = history_content if is_error else ""

        return ToolExecutionResult(
            tool_name=tool_name,
            success=not is_error,
            content=history_content if not is_error else "",
            error_message=error_message,
            structured_content=structured_content,
            content_items=content_items,
            metadata={
                "server_name": self._server_name,
                "protocol_version": self.protocol_version,
                "session_id": self.session_id,
            },
        )

    async def close(self) -> None:
        """关闭连接并释放资源。"""

        task = self._lifecycle_task
        if task is None:
            return
        ready = self._ready
        close_already_requested = self._close_requested.is_set()
        self._close_requested.set()
        self.session = None
        # 建连尚未完成时终止等待；已连接时让持有任务正常退出并清理资源。
        # 重复关闭不能再次取消正在退出 anyio 作用域的任务。
        if not close_already_requested and ready is not None and not ready.done():
            task.cancel()
        # 调用者超时或取消时，持有任务仍须完成同任务资源清理。
        await asyncio.shield(asyncio.gather(task, return_exceptions=True))
        if ready is not None and not ready.done():
            ready.set_result(False)
