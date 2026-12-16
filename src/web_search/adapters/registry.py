"""联网服务适配器注册表与声明式规格。"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Callable, Mapping, Optional

import re

import httpx

if TYPE_CHECKING:
    from src.web_search.config import WebServiceConfig

PLUGIN_ADAPTER_PATTERN = re.compile(r"^plugin:[^/\s]+/\S(?:.*\S)?$")
"""插件联网适配器命名格式：`plugin:<plugin_id>/<client_type>`。"""


def is_plugin_adapter(adapter: str) -> bool:
    """判断适配器标识是否为插件托管联网适配器。"""
    return PLUGIN_ADAPTER_PATTERN.fullmatch(adapter) is not None


@dataclass(frozen=True)
class WebAdapterBuildContext:
    """构造联网适配器实例所需的上下文。"""

    service_name: str
    config: WebServiceConfig
    transport: Optional[httpx.AsyncBaseTransport] = None
    mcp: Any = None
    invocation: Any = None
    tool_context: Any = None


@dataclass(frozen=True)
class WebAdapterSpec:
    """单个联网适配器的能力声明、配置校验规则与构造工厂。"""

    name: str
    factory: Callable[[WebAdapterBuildContext], Any]
    max_query_chars: int = 1000
    max_results: int = 20
    search_options_schema: Mapping[str, Any] = field(default_factory=dict)
    fetch_options_schema: Mapping[str, Any] = field(default_factory=dict)
    supports_extra_search_options: bool = False
    supports_extra_fetch_options: bool = False
    validate_service_config: Callable[[Any], None] | None = None
    validate_runtime_credentials: Callable[[str, Any], None] | None = None
    oversized_fetch_hint: str | None = None


def _require_api_key(service_name: str, config: Any) -> None:
    if not str(config.api_key).strip():
        from src.web_search.config import WebSearchConfigError

        raise WebSearchConfigError(f"联网服务 {service_name} 缺少 api_key")


def _require_server_ref(service_name: str, config: Any) -> None:
    if not str(config.server_ref).strip():
        from src.web_search.config import WebSearchConfigError

        raise WebSearchConfigError(f"联网服务 {service_name} 缺少 server_ref")


def _validate_stepsearch_config(config: Any) -> None:
    if config.api_key or config.base_url:
        raise ValueError("StepSearch MCP 请使用 server_ref，地址和密钥在 MCP 连接中配置")


def _build_plugin_web_adapter(ctx: WebAdapterBuildContext) -> Any:
    # 懒加载插件适配器，避免配置模块初始化早期反向引入 llm_models。
    from .plugin import PluginWebAdapter

    return PluginWebAdapter(ctx.service_name, ctx.config)


_PLUGIN_ADAPTER_SPEC = WebAdapterSpec(
    name="plugin",
    factory=_build_plugin_web_adapter,
    validate_runtime_credentials=None,
)


@lru_cache(maxsize=1)
def _builtin_web_adapters() -> Mapping[str, WebAdapterSpec]:
    """返回主程序内置联网适配器的静态只读映射；在 `config.py` 完成定义后才导入各适配器。"""
    from .anysearch import AnySearchAdapter
    from .deepseek import DeepSeekAdapter
    from .exa import ExaAdapter
    from .firecrawl import FirecrawlAdapter
    from .stepsearch import StepSearchAdapter
    from .tavily import FETCH_OPTIONS, SEARCH_OPTIONS, TavilyAdapter

    return MappingProxyType(
        {
            "deepseek": WebAdapterSpec(
                name="deepseek",
                factory=lambda ctx: DeepSeekAdapter(ctx.config, ctx.transport),
                max_query_chars=128,
                validate_runtime_credentials=_require_api_key,
            ),
            "tavily": WebAdapterSpec(
                name="tavily",
                factory=lambda ctx: TavilyAdapter(ctx.config, ctx.transport),
                search_options_schema=SEARCH_OPTIONS,
                fetch_options_schema=FETCH_OPTIONS,
                supports_extra_search_options=True,
                supports_extra_fetch_options=True,
                validate_runtime_credentials=_require_api_key,
                oversized_fetch_hint="网页正文超过 500000 字符，请在 web_fetch 中使用 query 提取相关段落",
            ),
            "anysearch": WebAdapterSpec(
                name="anysearch",
                factory=lambda ctx: AnySearchAdapter(ctx.config, ctx.transport),
                max_results=10,
                validate_runtime_credentials=_require_api_key,
            ),
            "exa": WebAdapterSpec(
                name="exa",
                factory=lambda ctx: ExaAdapter(ctx.config, ctx.transport),
                validate_runtime_credentials=_require_api_key,
            ),
            "firecrawl": WebAdapterSpec(
                name="firecrawl",
                factory=lambda ctx: FirecrawlAdapter(ctx.config, ctx.transport),
                max_query_chars=500,
                validate_runtime_credentials=_require_api_key,
            ),
            "stepsearch_mcp": WebAdapterSpec(
                name="stepsearch_mcp",
                factory=lambda ctx: StepSearchAdapter(ctx.config, ctx.mcp, ctx.invocation, ctx.tool_context),
                validate_service_config=_validate_stepsearch_config,
                validate_runtime_credentials=_require_server_ref,
            ),
        }
    )


def get_web_adapter_spec(adapter: str) -> WebAdapterSpec | None:
    """按适配器名查找内置适配器规格；未找到返回 None。"""
    if not isinstance(adapter, str) or adapter != adapter.strip() or not adapter:
        return None
    return _builtin_web_adapters().get(adapter)


def resolve_web_adapter_spec(adapter: str) -> WebAdapterSpec:
    """解析联网适配器规格（支持内置及 `plugin:` 适配器）；未知时抛出配置异常。"""
    if is_plugin_adapter(adapter):
        return _PLUGIN_ADAPTER_SPEC
    spec = get_web_adapter_spec(adapter)
    if spec is None:
        from src.web_search.config import WebSearchConfigError

        raise WebSearchConfigError(f"未知的联网适配器：{adapter}")
    return spec
