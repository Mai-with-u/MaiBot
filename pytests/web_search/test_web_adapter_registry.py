from typing import Any, cast
from unittest.mock import AsyncMock

from pydantic import ValidationError
import pytest

from src.core.tooling import ToolInvocation
from src.maisaka.tool_result_store import ToolResultStore
from src.web_search.adapters.registry import (
    _WEB_ADAPTER_REGISTRY,
    WebAdapterBuildContext,
    WebAdapterSpec,
    ensure_builtin_web_adapters_registered,
    get_web_adapter_spec,
    list_builtin_web_adapters,
    register_web_adapter,
    resolve_web_adapter_spec,
)
from src.web_search.adapters.stepsearch import MCPCaller
from src.web_search.config import WebConfig, WebRuntimeConfig, WebSearchConfigError, WebServiceConfig, require_web_service
from src.web_search.models import PageResult, SearchHit, SearchResult, WebSearchError
from src.web_search.provider import WebSearchToolProvider
from src.web_search.service import WebSearchService


def test_builtin_web_adapters_registered_with_expected_capabilities() -> None:
    ensure_builtin_web_adapters_registered()
    assert set(list_builtin_web_adapters()) >= {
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
async def test_custom_registered_web_adapter_works_across_config_service_and_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ensure_builtin_web_adapters_registered()
    monkeypatch.setattr(
        "src.web_search.adapters.registry._WEB_ADAPTER_REGISTRY",
        dict(_WEB_ADAPTER_REGISTRY),
    )

    seen_calls: list[tuple[str, Any]] = []

    class CustomAdapter:
        def __init__(self, ctx: WebAdapterBuildContext) -> None:
            self.ctx = ctx

        async def search(self, query: str, count: int, **options: Any) -> SearchResult:
            seen_calls.append(("search", (query, count, options)))
            return SearchResult(
                query=query,
                results=[SearchHit(title="结果", url="https://example.org/a", snippet="摘要")],
            )

        async def fetch(self, url: str) -> PageResult:
            seen_calls.append(("fetch", url))
            return PageResult(url=url, title="大网页", content="X" * 500_001)

    def _require_custom_key(name: str, config: WebServiceConfig) -> None:
        if not config.api_key.strip():
            raise WebSearchConfigError(f"{name} 缺少密钥")

    register_web_adapter(
        WebAdapterSpec(
            name="acme_search",
            factory=CustomAdapter,
            max_query_chars=64,
            max_results=7,
            search_options_schema={"region": {"type": "string"}},
            supports_extra_search_options=True,
            supports_extra_fetch_options=False,
            validate_runtime_credentials=_require_custom_key,
            oversized_fetch_hint="自定义超长提示：请缩短页面",
        )
    )

    service_cfg = WebServiceConfig(adapter="acme_search", api_key="acme-key")
    runtime_cfg = WebRuntimeConfig(
        enabled=True,
        search="acme",
        fetch="acme",
        services={"acme": service_cfg},
    )
    assert require_web_service(runtime_cfg, "acme") is service_cfg

    service = WebSearchService(cast(MCPCaller, AsyncMock()))
    provider = WebSearchToolProvider(service, lambda: runtime_cfg, store=ToolResultStore())

    specs = {spec.name: spec for spec in await provider.list_tools()}
    search_schema = specs["web_search"].parameters_schema
    assert search_schema is not None
    search_props = search_schema["properties"]
    assert search_props["query"]["maxLength"] == 64
    assert search_props["max_results"]["maximum"] == 7
    assert "region" in search_props

    # 自定义适配器支持扩展 search 参数
    res = await service.execute(
        runtime_cfg,
        ToolInvocation("web_search", {"query": "hello", "max_results": 3, "region": "cn"}),
    )
    assert isinstance(res, SearchResult) and len(res.results) == 1
    assert seen_calls[-1] == ("search", ("hello", 3, {"region": "cn"}))

    # 不支持扩展 fetch 参数时应直接拒绝
    with pytest.raises(WebSearchError, match="web_fetch 仅支持必填参数 url"):
        await service.execute(
            runtime_cfg,
            ToolInvocation("web_fetch", {"url": "https://example.org", "extra": True}),
        )

    # 超过 500000 字符时透传 spec 自定义提示语
    exec_result = await provider.invoke(
        ToolInvocation("web_fetch", {"url": "https://example.org"}, session_id="chat-1"),
    )
    assert exec_result.success is False
    assert exec_result.error_message == "自定义超长提示：请缩短页面"
