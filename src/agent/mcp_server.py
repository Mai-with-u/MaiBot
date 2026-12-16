"""向外部 Agent 提供麦麦工具；临时 HTTP 端口仅监听本机并使用独立令牌。"""

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence

from mcp import types
from mcp.server.fastmcp.server import StreamableHTTPASGIApp
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

import asyncio
import os
import secrets
import socket
import uvicorn

from src.core.tooling import ToolAvailabilityContext, ToolExecutionContext, ToolInvocation, ToolProvider, ToolRegistry


class ToolMCPServer:
    def __init__(
        self,
        providers: Sequence[ToolProvider],
        session_id: str,
        timeout: float,
        *,
        port: int = 0,
    ) -> None:
        self.registry = ToolRegistry()
        for provider in providers:
            self.registry.register_provider(provider)
        self.session_id = session_id
        self.timeout = timeout
        self.token = secrets.token_urlsafe(32)
        self.url = ""
        self.port: Optional[int] = None
        self._bind_port = port
        self.server: Optional[uvicorn.Server] = None
        self.task: Optional[asyncio.Task[None]] = None
        self._sock: Optional[socket.socket] = None

    async def start(self) -> Dict[str, Any]:
        provider = self.registry
        server = Server("maibot-agent")

        @server.list_tools()
        async def list_tools() -> List[types.Tool]:
            specs = await provider.list_tools(ToolAvailabilityContext(session_id=self.session_id))
            tools: List[types.Tool] = []
            for spec in specs:
                schema = spec.parameters_schema
                if schema is None:
                    raise ValueError(f"工具 {spec.name} 缺少参数 schema")
                tools.append(types.Tool(name=spec.name, description=spec.description, inputSchema=schema))
            return tools

        @server.call_tool()
        async def call_tool(name: str, arguments: Dict[str, Any]) -> types.CallToolResult:
            result = await provider.invoke(
                ToolInvocation(name, arguments),
                ToolExecutionContext(session_id=self.session_id),
            )
            content: List[types.ContentBlock] = [types.TextContent(type="text", text=result.get_history_content())]
            content.extend(
                types.ImageContent(type="image", data=item.data, mimeType=item.mime_type)
                for item in result.content_items
                if item.content_type == "image"
            )
            return types.CallToolResult(content=content, isError=not result.success)

        sock = socket.socket()
        self._sock = sock
        try:
            if os.name != "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", self._bind_port))
        except BaseException:
            await self.close()
            raise
        port = sock.getsockname()[1]
        self.port = port
        self.url = f"http://127.0.0.1:{port}/mcp"
        manager = StreamableHTTPSessionManager(
            server,
            json_response=True,
            stateless=True,
            security_settings=TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=[f"127.0.0.1:{port}"],
                allowed_origins=[],
            ),
        )
        endpoint = StreamableHTTPASGIApp(manager)
        token = self.token

        class AuthorizedEndpoint:
            async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
                headers = dict(scope["headers"])
                if not secrets.compare_digest(headers.get(b"authorization", b""), ("Bearer " + token).encode()):
                    await Response(status_code=401)(scope, receive, send)
                    return
                if scope["method"] == "GET":
                    # 无状态工具入口只做请求/响应，不建立额外的服务器 SSE 通知流。
                    await Response(status_code=405, headers={"Allow": "POST"})(scope, receive, send)
                    return
                await endpoint(scope, receive, send)

        @asynccontextmanager
        async def lifespan(_app: Starlette) -> AsyncIterator[None]:
            async with manager.run():
                yield

        app = Starlette(
            routes=[Route("/mcp", AuthorizedEndpoint(), methods=["GET", "POST", "DELETE"])], lifespan=lifespan
        )
        server = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False, log_level="warning", ws="none"))
        task = asyncio.create_task(server.serve(sockets=[sock]), name="agent.mcp")
        self.server = server
        self.task = task
        try:

            async def ready() -> None:
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("外接 Agent MCP 服务未能启动")
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(ready(), self.timeout)
        except BaseException:
            await self.close()
            raise
        return {
            "type": "http",
            "name": "maibot-agent",
            "url": self.url,
            "headers": [{"name": "Authorization", "value": "Bearer " + self.token}],
        }

    async def close(self) -> None:
        task = self.task
        try:
            if self.server is not None:
                self.server.should_exit = True
            if task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(task), min(self.timeout, 1))
                except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
                    if self.server is not None:
                        self.server.force_exit = True
                    task.cancel()
                    current = asyncio.current_task()
                    cancelling_before = current.cancelling() if current is not None else 0
                    outer_cancelled = isinstance(exc, asyncio.CancelledError)
                    while not task.done():
                        try:
                            await asyncio.shield(task)
                        except asyncio.CancelledError:
                            if current is not None and current.cancelling() > cancelling_before:
                                outer_cancelled = True
                        except Exception:
                            break
                    if current is not None and current.cancelling() > cancelling_before:
                        outer_cancelled = True
                    if task.done() and not task.cancelled():
                        _ = task.exception()
                    if outer_cancelled:
                        if isinstance(exc, asyncio.CancelledError):
                            raise
                        raise asyncio.CancelledError() from exc
                finally:
                    if self.task is task:
                        self.task = None
        finally:
            sock = self._sock
            self._sock = None
            if sock is not None:
                sock.close()
