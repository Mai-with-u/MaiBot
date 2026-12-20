"""MCP 配置辅助接口。"""

from typing import Any

import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, ValidationError

from src.config.official_configs import MCPClientConfig, MCPServerItemConfig
from src.mcp_module.service import get_mcp_service

# 保留模块级占位，既不提前加载 MCP SDK，又兼容单测对连接的替换。
MCPConnection: Any = None

router = APIRouter(prefix="/mcp", tags=["mcp"])


class MCPToolPreview(BaseModel):
    """测试连接发现的工具摘要。"""

    name: str
    title: str = ""
    description: str = ""
    read_only: bool | None = None
    destructive: bool | None = None


class MCPConnectionTestResponse(BaseModel):
    """MCP 一次性连接测试结果。"""

    success: bool
    error: str = ""
    protocol_version: str = ""
    tools: list[MCPToolPreview] = Field(default_factory=list)


@router.get("/status")
def get_mcp_status() -> dict[str, Any]:
    """读取主事件循环维护的 MCP 共享服务状态快照。"""

    return get_mcp_service().get_status_snapshot()


@router.post("/test", response_model=MCPConnectionTestResponse)
async def test_mcp_connection(server: MCPServerItemConfig) -> MCPConnectionTestResponse:
    """使用草稿配置建立一次性连接，发现工具后立即释放资源。"""

    payload = server.model_dump(mode="python")
    payload["enabled"] = True
    try:
        validated_server = MCPServerItemConfig.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=f"MCP 服务配置无效: {exc}") from exc

    from src.mcp_module.manager import resolve_mcp_connect_timeout_seconds
    from src.mcp_module.models import build_tool_annotation

    connection_cls = MCPConnection
    if connection_cls is None:
        from src.mcp_module.connection import MCPConnection as _MCPConnection

        connection_cls = _MCPConnection

    connection = connection_cls(
        validated_server,
        MCPClientConfig(),
    )
    timeout_seconds = resolve_mcp_connect_timeout_seconds(
        validated_server.transport,
        http_timeout_seconds=validated_server.http_timeout_seconds,
        read_timeout_seconds=validated_server.read_timeout_seconds,
    )
    try:
        try:
            connected = await asyncio.wait_for(connection.connect(), timeout=timeout_seconds)
        except TimeoutError:
            return MCPConnectionTestResponse(
                success=False,
                error=f"连接测试超过 {timeout_seconds:g} 秒，已终止",
            )

        if not connected:
            return MCPConnectionTestResponse(
                success=False,
                error=connection.last_error or "连接失败",
            )

        tools: list[MCPToolPreview] = []
        for tool in connection.tools:
            annotation = build_tool_annotation(getattr(tool, "annotations", None))
            tools.append(
                MCPToolPreview(
                    name=str(tool.name),
                    title=str(getattr(tool, "title", "") or (annotation.title if annotation else "")),
                    description=str(getattr(tool, "description", "") or ""),
                    read_only=annotation.read_only if annotation else None,
                    destructive=annotation.destructive if annotation else None,
                )
            )
        return MCPConnectionTestResponse(
            success=True,
            protocol_version=connection.protocol_version,
            tools=tools,
        )
    finally:
        await connection.close()
