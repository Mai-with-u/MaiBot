from dataclasses import dataclass, field
from ipaddress import ip_address
from typing import Any, Mapping
from urllib.parse import urlsplit

import asyncio

from src.common import network_security
from src.config.model_configs import APIProvider, OpenAICompatibleAuthType


@dataclass(slots=True)
class OpenAICompatibleClientConfig:
    """OpenAI 兼容客户端的基础配置。"""

    api_key: str
    base_url: str
    default_headers: dict[str, str] = field(default_factory=dict)
    default_query: dict[str, object] = field(default_factory=dict)


@dataclass(slots=True)
class OpenAICompatibleRequestOverrides:
    """单次请求级别的附加配置。"""

    extra_headers: dict[str, str] = field(default_factory=dict)
    extra_query: dict[str, object] = field(default_factory=dict)
    extra_body: dict[str, Any] = field(default_factory=dict)


def normalize_openai_base_url(base_url: str) -> str:
    """规范化 OpenAI 兼容接口的基础地址。

    去掉尾部斜杠和完整聊天接口的 /chat/completions 后缀，缺少协议前缀时自动补全 http://。

    Args:
        base_url: 原始基础地址。

    Returns:
        str: 规范化后的地址。
    """
    base_url = base_url.strip()
    if base_url and "://" not in base_url:
        base_url = "http://" + base_url
    parsed_url = urlsplit(base_url)
    path = parsed_url.path.rstrip("/")
    if path.endswith("/chat/completions"):
        # SDK 会追加接口路径，填写完整聊天接口地址时先还原为基础地址。
        return parsed_url._replace(path=path.removesuffix("/chat/completions")).geturl()
    return base_url.rstrip("/")


def normalize_openai_relative_endpoint(raw_path: Any, *, param_name: str) -> str:
    """校验并规范化 OpenAI 兼容客户端使用的相对接口路径。"""
    if not isinstance(raw_path, str):
        raise ValueError(f"{param_name} 必须是非空相对路径字符串")
    path = raw_path.strip()
    if not path:
        raise ValueError(f"{param_name} 必须是非空相对路径字符串")
    if "://" in path or path.startswith("//"):
        raise ValueError(f"{param_name} 只能填写相对路径，不能包含协议或主机地址")
    if "?" in path or "#" in path or "\\" in path or any(ch.isspace() or ord(ch) < 32 for ch in path):
        raise ValueError(f"{param_name} 不能包含查询参数、片段或空白字符")
    stripped = path.lstrip("/")
    if not stripped:
        raise ValueError(f"{param_name} 必须是非空相对路径字符串")
    normalized = f"/{stripped}"
    if any(segment == ".." for segment in normalized.split("/")):
        raise ValueError(f"{param_name} 不能包含 .. 路径片段")
    return normalized


def _is_always_allowed_http_target(host: str) -> bool:
    """判断 HTTP 目标是否为无需读盘或 DNS 解析即可放行的本机/内网字面量地址。"""
    if host.lower() == "localhost":
        return True
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_private or address.is_link_local


def validate_image_embedding_transport(base_url: str) -> None:
    """图片二进制只通过 HTTPS，或本机与内网私网 HTTP 地址发送。

    关闭公网出站限制时允许任意 HTTP。开启时放行 localhost、回环、私网和链路本地地址；
    非 IP 主机名必须解析出非空地址，且每个地址都属于上述范围。
    """
    parsed = urlsplit(normalize_openai_base_url(base_url))
    if parsed.scheme == "https" and parsed.hostname:
        return
    host = parsed.hostname or ""
    if parsed.scheme == "http" and host:
        if _is_always_allowed_http_target(host):
            return
        if not network_security._should_enforce_public_network(None):
            return
        try:
            address = ip_address(host)
        except ValueError:
            address = None
        if address is None:
            resolved_addresses = network_security._resolve_ip_addresses(host, parsed.port or 80)
            if resolved_addresses and all(
                resolved.is_loopback or resolved.is_private or resolved.is_link_local for resolved in resolved_addresses
            ):
                return
    raise ValueError("公网图片嵌入服务必须使用 HTTPS；仅本机或内网私网地址允许 HTTP，请修改 Provider 地址")


async def validate_image_embedding_transport_async(base_url: str) -> None:
    """异步校验图片嵌入传输安全性，避免配置读盘与 DNS 解析阻塞事件循环。"""
    parsed = urlsplit(normalize_openai_base_url(base_url))
    if parsed.scheme == "https" and parsed.hostname:
        return
    host = parsed.hostname or ""
    if parsed.scheme == "http" and host and _is_always_allowed_http_target(host):
        return
    await asyncio.to_thread(validate_image_embedding_transport, base_url)


def _build_auth_header_value(prefix: str, api_key: str) -> str:
    """构造鉴权请求头的值。

    Args:
        prefix: 请求头前缀。
        api_key: 实际密钥。

    Returns:
        str: 拼接完成的请求头值。
    """
    normalized_prefix = prefix.strip()
    if not normalized_prefix:
        return api_key
    return f"{normalized_prefix} {api_key}"


def build_openai_compatible_client_config(api_provider: APIProvider) -> OpenAICompatibleClientConfig:
    """构建 OpenAI 兼容客户端配置。

    Args:
        api_provider: API 提供商配置。

    Returns:
        OpenAICompatibleClientConfig: 可直接用于初始化 SDK 客户端的配置。
    """
    default_headers = dict(api_provider.default_headers)
    default_query: dict[str, object] = dict(api_provider.default_query)
    client_api_key = api_provider.api_key

    if not api_provider.api_key.strip():
        client_api_key = ""
    elif api_provider.auth_type == OpenAICompatibleAuthType.BEARER:
        if (
            api_provider.auth_header_name != "Authorization"
            or api_provider.auth_header_prefix.strip() != "Bearer"
        ):
            client_api_key = ""
            default_headers[api_provider.auth_header_name] = _build_auth_header_value(
                prefix=api_provider.auth_header_prefix,
                api_key=api_provider.api_key,
            )
    elif api_provider.auth_type == OpenAICompatibleAuthType.HEADER:
        client_api_key = ""
        default_headers[api_provider.auth_header_name] = _build_auth_header_value(
            prefix=api_provider.auth_header_prefix,
            api_key=api_provider.api_key,
        )
    elif api_provider.auth_type == OpenAICompatibleAuthType.QUERY:
        client_api_key = ""
        default_query[api_provider.auth_query_name] = api_provider.api_key
    elif api_provider.auth_type == OpenAICompatibleAuthType.NONE:
        client_api_key = ""

    return OpenAICompatibleClientConfig(
        api_key=client_api_key,
        base_url=normalize_openai_base_url(api_provider.base_url),
        default_headers=default_headers,
        default_query=default_query,
    )


def _extract_mapping(value: Any) -> dict[str, Any]:
    """将任意映射值规范化为普通字典。

    Args:
        value: 原始输入值。

    Returns:
        dict[str, Any]: 规范化后的字典。非映射值时返回空字典。
    """
    if isinstance(value, Mapping):
        return {str(key): item for key, item in value.items()}
    return {}


def split_openai_request_overrides(
    extra_params: Mapping[str, Any] | None,
    *,
    reserved_body_keys: set[str] | None = None,
) -> OpenAICompatibleRequestOverrides:
    """拆分单次请求中的头、查询参数和请求体扩展字段。

    Args:
        extra_params: 模型级别或请求级别的附加参数。
        reserved_body_keys: 由 SDK 原生参数承载、因此不应再进入 `extra_body` 的字段集合。

    Returns:
        OpenAICompatibleRequestOverrides: 拆分后的请求覆盖配置。
    """
    raw_params = dict(extra_params or {})
    extra_headers = _extract_mapping(raw_params.pop("headers", None))
    extra_query = _extract_mapping(raw_params.pop("query", None))
    extra_body = _extract_mapping(raw_params.pop("body", None))
    blocked_body_keys = reserved_body_keys or set()

    for key, value in raw_params.items():
        if key in blocked_body_keys:
            continue
        extra_body[key] = value

    return OpenAICompatibleRequestOverrides(
        extra_headers={key: str(value) for key, value in extra_headers.items()},
        extra_query=extra_query,
        extra_body=extra_body,
    )
