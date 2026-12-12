"""有大小限制的异步 JSON 请求，不重试、不切换供应商。"""

from typing import Any, Dict, Optional
from weakref import WeakKeyDictionary

import asyncio
import httpx
import importlib.util
import json
import threading

from src.common.http_client import get_shared_ssl_context_async

from ..config import WebServiceConfig
from ..models import WebSearchError

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
# httpx 只有安装了 h2 才能协商 HTTP/2；连接池在没有 h2 时仍按事件循环复用。
_HTTP2_AVAILABLE = importlib.util.find_spec("h2") is not None
_clients: WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[int, httpx.AsyncClient]] = WeakKeyDictionary()
_clients_guard = threading.Lock()


async def aclose_shared_clients() -> None:
    current = asyncio.get_running_loop()
    with _clients_guard:
        snapshot = [(loop, dict(pools)) for loop, pools in list(_clients.items())]
        _clients.clear()

    def close_later(client: httpx.AsyncClient) -> None:
        asyncio.get_running_loop().create_task(client.aclose())

    for loop, pools in snapshot:
        for client in pools.values():
            if client.is_closed:
                continue
            if loop is current:
                await client.aclose()
            elif loop.is_running() and not loop.is_closed():
                loop.call_soon_threadsafe(close_later, client)


class HTTPAdapter:
    def __init__(self, config: WebServiceConfig, transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self.config = config
        self.transport = transport

    def auth_headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.config.api_key}"}

    async def aclose(self) -> None:
        await aclose_shared_clients()

    async def _client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        transport_id = id(self.transport)
        ssl_context = await get_shared_ssl_context_async()
        with _clients_guard:
            pools = _clients.get(loop)
            if pools is None:
                pools = {}
                _clients[loop] = pools
            client = pools.get(transport_id)
            if client is not None and not client.is_closed:
                return client
            client = httpx.AsyncClient(
                verify=ssl_context,
                timeout=self.config.timeout,
                transport=self.transport,
                follow_redirects=False,
                http2=_HTTP2_AVAILABLE,
            )
            pools[transport_id] = client
            return client

    async def post(self, endpoint: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not self.config.api_key.strip():
            raise WebSearchError("联网服务缺少 API Key")
        client = await self._client()
        try:
            async with client.stream(
                "POST",
                endpoint,
                json=payload,
                headers=self.auth_headers(),
                timeout=self.config.timeout,
            ) as response:
                if not response.is_success:
                    raise WebSearchError(f"联网服务返回 HTTP {response.status_code}")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > MAX_RESPONSE_BYTES:
                        raise WebSearchError("联网服务响应超过 8 MiB 限制")
        except httpx.TimeoutException:
            raise WebSearchError("联网服务请求超时") from None
        except httpx.HTTPError as exc:
            # 异常字符串可能带有完整 URL 或代理凭据，只向调用方暴露错误类型。
            raise WebSearchError(f"联网服务连接失败：{type(exc).__name__}") from None
        try:
            result = await asyncio.to_thread(json.loads, data)
        except (ValueError, UnicodeError):
            raise WebSearchError("联网服务返回了无效 JSON") from None
        if not isinstance(result, dict):
            raise WebSearchError("联网服务响应必须是 JSON 对象")
        if "error" in result:
            raise WebSearchError("联网服务返回业务错误")
        return result
