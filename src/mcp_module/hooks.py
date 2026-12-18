"""MCP 宿主回调声明。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable


@dataclass(slots=True)
class MCPHostCallbacks:
    """MCP 宿主回调集合。

    该对象用于向 `MCPConnection` 注入宿主侧可选能力（如 Sampling）。
    """

    sampling_callback: Callable[..., Awaitable[Any]] | None = None
