from types import MappingProxyType
from typing import cast
from unittest.mock import AsyncMock

from pydantic import ValidationError
import httpx
import pytest

from src.core.tooling import ToolInvocation
from src.maisaka.tool_result_store import ToolResultStore
from src.web_search.adapters import http as web_http
from src.web_search.adapters.registry import (
    _builtin_web_adapters,
    get_web_adapter_spec,
    resolve_web_adapter_spec,
)
from src.web_search.adapters.stepsearch import MCPCaller
from src.web_search.config import WebConfig, WebRuntimeConfig, WebSearchConfigError, WebServiceConfig, require_web_service
from src.web_search.models import SearchResult, WebSearchError
from src.web_search.provider import WebSearchToolProvider
from src.web_search.service import WebSearchService


def test_builtin_web_adapters_are_static_read_only_with_expected_capabilities() -> None:
    adapters = _builtin_web_adapters()
    assert isinstance(adapters, MappingProxyType)
    assert set(adapters) == {
        "anysearch",
        "deepseek",
        "exa",
        "firecrawl",
        "stepsearch_mcp",
        "tavily",
    }

    deepseek = get_web_adapter_spec("deepseek")
    assert deepseek is not None and deepseek.max_query_chars == 128 and deepseek.max_results == 20

    firecrawl = get_web_adapter_spec("firecrawl")
    assert firecrawl is not None and firecrawl.max_query_chars == 500

    anysearch = get_web_adapter_spec("anysearch")
    assert anysearch is not None and anysearch.max_results == 10

    tavily = get_web_adapter_spec("tavily")
    assert tavily is not None
    assert tavily.supports_extra_search_options is True
    assert tavily.supports_extra_fetch_options is True
    assert "time_range" in tavily.search_options_schema
    assert "chunks_per_source" in tavily.fetch_options_schema
    assert tavily.oversized_fetch_hint is not None

    with pytest.raises(ValidationError):
        WebServiceConfig(adapter="nonexistent_adapter")
    with pytest.raises(ValidationError):
        WebServiceConfig(adapter="plugin:bad_plugin")
    with pytest.raises(ValidationError):
        WebServiceConfig(adapter="stepsearch_mcp", api_key="unexpected-key")

    cfg = WebConfig(services={"ds": WebServiceConfig(adapter="deepseek", api_key="")})
    with pytest.raises(WebSearchConfigError, match="api_key"):
        require_web_service(cfg, "ds")

    mcp_cfg = WebConfig(services={"step": WebServiceConfig(adapter="stepsearch_mcp", server_ref="")})
    with pytest.raises(WebSearchConfigError, match="server_ref"):
        require_web_service(mcp_cfg, "step")

    with pytest.raises(WebSearchConfigError, match="未知的联网适配器"):
        resolve_web_adapter_spec("unknown_adapter")


@pytest.mark.asyncio
async def test_service_enforces_spec_limits_and_custom_transport_skips_shared_pool() -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(
            200,
            json={
                "results": [
                    {"title": "结果", "url": "https://example.org/a", "snippet": "摘要"},
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    service = WebSearchService(cast(MCPCaller, AsyncMock()), transport=transport)

    ds_cfg = WebRuntimeConfig(
        enabled=True,
        search="ds",
        fetch="ds",
        services={"ds": WebServiceConfig(adapter="deepseek", api_key="ds-key")},
    )
    with pytest.raises(WebSearchError, match="128"):
        await service.execute(ds_cfg, ToolInvocation("web_search", {"query": "a" * 129, "max_results": 3}))
    assert called is False

    any_cfg = WebRuntimeConfig(
        enabled=True,
        search="any",
        fetch="any",
        services={"any": WebServiceConfig(adapter="anysearch", api_key="any-key")},
    )
    with pytest.raises(WebSearchError, match="1 到 10"):
        await service.execute(any_cfg, ToolInvocation("web_search", {"query": "hello", "max_results": 11}))
    assert called is False

    fc_cfg = WebRuntimeConfig(
        enabled=True,
        search="fc",
        fetch="fc",
        services={"fc": WebServiceConfig(adapter="firecrawl", api_key="fc-key")},
    )
    with pytest.raises(WebSearchError, match="500"):
        await service.execute(fc_cfg, ToolInvocation("web_search", {"query": "b" * 501, "max_results": 3}))
    assert called is False

    res = await service.execute(ds_cfg, ToolInvocation("web_search", {"query": "hello", "max_results": 2}))
    assert isinstance(res, SearchResult) and len(res.results) == 1
    assert called is True
    assert not web_http._clients

    provider = WebSearchToolProvider(service, lambda: ds_cfg, store=ToolResultStore())
    specs = {spec.name: spec for spec in await provider.list_tools()}
    search_schema = specs["web_search"].parameters_schema
    assert search_schema is not None
    assert search_schema["properties"]["query"]["maxLength"] == 128
    assert search_schema["properties"]["max_results"]["maximum"] == 20
    await provider.close()
