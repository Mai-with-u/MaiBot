"""联网服务调用入口：选择服务、校验参数、规范化结果和限制调用时限。"""

from typing import Optional, Union
from urllib.parse import urlsplit

import asyncio
import httpx

from src.common.logger import get_logger
from src.core.tooling import ToolExecutionContext, ToolInvocation

from .adapters.registry import WebAdapterBuildContext, resolve_web_adapter_spec
from .adapters.stepsearch import MCPCaller
from .config import WebRuntimeConfig, require_web_service
from .models import PageResult, SearchResult, WebSearchError

logger = get_logger("web_search")


def validate_url(url: str) -> str:
    """只接受无嵌入凭据的 HTTP(S) URL；本模块不直接请求目标网页。"""
    if not isinstance(url, str) or not url.strip() or len(url) > 8192:
        raise WebSearchError("url 必须是非空字符串且不超过 8192 个字符")
    url = url.strip()
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        raise WebSearchError("url 必须是无用户名和密码的 HTTP(S) 地址")
    return url


class WebSearchService:
    def __init__(self, mcp: MCPCaller, transport: Optional[httpx.AsyncBaseTransport] = None) -> None:
        self.mcp = mcp
        self.transport = transport

    async def execute(
        self,
        config: WebRuntimeConfig,
        invocation: ToolInvocation,
        context: Optional[ToolExecutionContext] = None,
    ) -> Union[SearchResult, PageResult]:
        if not config.enabled:
            raise WebSearchError("统一联网功能未启用")
        if invocation.tool_name not in {"web_search", "web_fetch"}:
            raise WebSearchError("未知联网工具")
        search = invocation.tool_name == "web_search"
        name = config.search if search else config.fetch
        if not name:
            raise WebSearchError("当前操作未配置联网服务")
        settings = require_web_service(config, name)
        spec = resolve_web_adapter_spec(settings.adapter)
        adapter = spec.factory(
            WebAdapterBuildContext(
                service_name=name,
                config=settings,
                transport=self.transport,
                mcp=self.mcp,
                invocation=invocation,
                tool_context=context,
            )
        )
        arguments = invocation.arguments
        if search:
            options = {key: value for key, value in arguments.items() if key not in {"query", "max_results"}}
            if options and not spec.supports_extra_search_options:
                raise WebSearchError("web_search 仅支持 query 和 max_results")
            query = arguments.get("query")
            count = arguments.get("max_results", 5)
            if not isinstance(query, str) or not query.strip() or len(query) > spec.max_query_chars:
                raise WebSearchError(f"query 必须是非空字符串且不超过 {spec.max_query_chars} 个字符")
            if type(count) is not int or not 1 <= count <= spec.max_results:
                raise WebSearchError(f"max_results 必须是 1 到 {spec.max_results} 的整数")
            normalized_query = query.strip()
            try:
                async with asyncio.timeout(settings.timeout):
                    result = await adapter.search(normalized_query, count, **options)
            except TimeoutError:
                raise WebSearchError(f"联网服务调用超过 {settings.timeout:g} 秒") from None
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                # 协议错误必须报告，不能冒充零搜索结果，也不能回显含凭据的响应。
                logger.warning(
                    "联网搜索适配器协议解析或参数错误: adapter=%s, error=%s",
                    settings.adapter,
                    type(exc).__name__,
                )
                raise WebSearchError(f"{settings.adapter} 返回数据不符合接口协议，或请求参数格式错误") from None
            for item in result.results:
                validate_url(item.url)
                if not all(isinstance(value, str) for value in (item.title, item.snippet, item.summary)):
                    raise WebSearchError("搜索服务返回了无效文本字段")
                if item.published_at is not None and not isinstance(item.published_at, str):
                    raise WebSearchError("搜索服务返回了无效日期字段")
            return result

        options = {key: value for key, value in arguments.items() if key != "url"}
        if "url" not in arguments and spec.supports_extra_fetch_options:
            raise WebSearchError("web_fetch 缺少必填参数 url")
        if "url" not in arguments or (options and not spec.supports_extra_fetch_options):
            raise WebSearchError("web_fetch 仅支持必填参数 url")
        target_url = validate_url(arguments["url"])
        try:
            async with asyncio.timeout(settings.timeout):
                page = await adapter.fetch(target_url, **options)
        except TimeoutError:
            raise WebSearchError(f"联网服务调用超过 {settings.timeout:g} 秒") from None
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            logger.warning(
                "联网抓取适配器协议解析或参数错误: adapter=%s, error=%s",
                settings.adapter,
                type(exc).__name__,
            )
            raise WebSearchError(f"{settings.adapter} 返回数据不符合接口协议，或请求参数格式错误") from None
        validate_url(page.url)
        if not isinstance(page.title, str) or not isinstance(page.content, str) or not page.content.strip():
            raise WebSearchError("网页读取服务没有返回有效正文")
        return page
