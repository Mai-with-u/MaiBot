"""百炼、豆包与硅基流动等多模态嵌入协议的统一注册与编解码。

百炼和豆包的多模态嵌入接口不是 OpenAI 兼容协议：端点路径、请求体结构
和向量返回位置都与 `/embeddings` 不同。当 `client_type = "openai"` 的
Provider 地址指向官方域名，或显式通过 `embedding_protocol` 指定协议时，
图片嵌入与文本嵌入请求均可通过统一协议注册表构造请求体并解析响应；
硅基流动图片嵌入沿用 `/embeddings`，但图片输入需要 `{"image": ...}`，
官方地址会自动填入该模板。其他地址走声明式自定义模板或标准 `/embeddings`。

协议来源：
- 百炼: https://help.aliyun.com/zh/model-studio/multimodal-embedding-api-reference
- 豆包: https://docs.volcengine.com/docs/ark/vectorization?lang=zh
- 硅基流动: https://docs.siliconflow.cn/docs/api/embeddings-post
"""

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Tuple
from urllib.parse import urlsplit

import base64
import hashlib
import json
import math
import re

from src.llm_models.openai_compat import normalize_openai_base_url

from .base_client import UsageTuple

DASHSCOPE_PROTOCOL = "dashscope"
"""阿里云百炼（DashScope）原生多模态嵌入协议标识。"""

ARK_PROTOCOL = "ark"
"""火山引擎方舟（Ark）原生多模态嵌入协议标识。"""

_DASHSCOPE_NATIVE_PATH = "/api/v1/services/embeddings/multimodal-embedding/multimodal-embedding"
"""百炼原生多模态向量接口路径；兼容层(/compatible-mode/v1)与原生(/api/v1)地址统一挂到该路径。"""

_ARK_NATIVE_SUFFIX = "/embeddings/multimodal"
"""豆包原生多模态向量接口后缀；套餐、Coding Plan 与普通网关都在各自基路径下提供该端点。"""

_DASHSCOPE_HOSTNAME = "dashscope.aliyuncs.com"
"""百炼共享 DashScope 域名。"""

_DASHSCOPE_WORKSPACE_HOSTNAME_PATTERN = re.compile(r"[a-z0-9-]+\.[a-z0-9-]+\.maas\.aliyuncs\.com")
"""百炼业务空间专属域名 `{WorkspaceId}.{region}.maas.aliyuncs.com`，对小写 hostname 整体匹配。"""

_DASHSCOPE_BASE_PATHS = {"/compatible-mode/v1", "/api/v1"}
"""百炼 Provider 地址允许的基路径（规范化后精确匹配）。"""

_ARK_BASE_PATHS = {"/api/v3", "/api/plan/v3", "/api/coding/v3"}
"""豆包 Provider 地址允许的基路径（规范化后精确匹配）。"""

_DASHSCOPE_RESERVED_BODY_KEYS = {"model", "input"}
"""由本次输入独占的百炼请求字段，禁止通过 extra_params 覆盖。"""

_ARK_RESERVED_BODY_KEYS = {"model", "input", "encoding_format"}
"""由本次输入独占的豆包请求字段；encoding_format 固定为 float。"""


@dataclass(frozen=True)
class NativeEmbeddingRequest:
    """一次原生多模态嵌入请求的完整描述。"""

    protocol: str
    """命中的原生协议标识（如 `dashscope` / `ark`）。"""

    endpoint_url: str
    """原生接口完整 URL；SDK 侧会按绝对地址直接发送。"""

    payload: Dict[str, Any]
    """已编码输入（图片或文本）的 JSON 请求体。"""

    semantic_params: Dict[str, Any]
    """影响向量空间的有效业务参数，用于计算协议指纹。"""

    extra_headers: Dict[str, str] = field(default_factory=dict)
    """extra_params.headers 透传的请求头。"""

    extra_query: Dict[str, Any] = field(default_factory=dict)
    """extra_params.query 透传的查询参数。"""


NativeImageEmbeddingRequest = NativeEmbeddingRequest


@dataclass(frozen=True)
class NativeEmbeddingResult:
    """原生多模态嵌入响应的统一解析结果。"""

    embedding: List[float]
    """校验后的嵌入向量。"""

    usage: UsageTuple | None
    """统一使用量元组；响应未提供 usage 时为 None。嵌入调用不含缓存字段，末位恒为未上报。"""


NativeImageEmbeddingResult = NativeEmbeddingResult


@dataclass(frozen=True)
class NativeEmbeddingProtocolSpec:
    """单个原生多模态嵌入协议的声明式规格。"""

    name: str
    matches_base_url: Callable[[str, str], bool]
    build_endpoint_url: Callable[[str], str]
    build_image_payload: Callable[[Dict[str, Any], str, str], Tuple[Dict[str, Any], Dict[str, Any]]]
    build_text_payload: Callable[[Dict[str, Any], str, str], Tuple[Dict[str, Any], Dict[str, Any]]]
    extract_embedding: Callable[[Mapping[str, Any]], Any]
    extract_usage: Callable[[Any], UsageTuple | None]


@dataclass(frozen=True)
class CompatibleImageEmbeddingPreset:
    """沿用标准 `/embeddings` 端点但需要专用图片输入模板的兼容预设。"""

    name: str
    matches_base_url: Callable[[str, str], bool]
    input_template: Mapping[str, Any]


_NATIVE_EMBEDDING_PROTOCOLS: Dict[str, NativeEmbeddingProtocolSpec] = {}
_COMPATIBLE_IMAGE_EMBEDDING_PRESETS: Dict[str, CompatibleImageEmbeddingPreset] = {}


def register_compatible_image_embedding_preset(preset: CompatibleImageEmbeddingPreset) -> None:
    """注册标准 `/embeddings` 图片输入预设。"""
    normalized_name = preset.name.strip().lower()
    if not normalized_name:
        raise ValueError("兼容图片嵌入预设名称不能为空")
    _COMPATIBLE_IMAGE_EMBEDDING_PRESETS[normalized_name] = preset


def register_native_embedding_protocol(spec: NativeEmbeddingProtocolSpec) -> None:
    """注册原生多模态嵌入协议规格。"""
    normalized_name = spec.name.strip().lower()
    if not normalized_name:
        raise ValueError("原生嵌入协议名称不能为空")
    _NATIVE_EMBEDDING_PROTOCOLS[normalized_name] = spec


def get_native_embedding_protocol(protocol: str) -> NativeEmbeddingProtocolSpec:
    """根据协议标识获取已注册的原生嵌入协议规格。"""
    normalized = str(protocol or "").strip().lower()
    spec = _NATIVE_EMBEDDING_PROTOCOLS.get(normalized)
    if spec is None:
        supported = ", ".join(sorted(_NATIVE_EMBEDDING_PROTOCOLS))
        raise ValueError(f"未知的嵌入原生协议: {protocol}（已注册: {supported or '无'}）")
    return spec


def resolve_native_embedding_protocol(base_url: str) -> str | None:
    """识别已注册的官方多模态地址并返回对应原生协议；其他地址返回 None。"""
    parsed = urlsplit(normalize_openai_base_url(str(base_url or "")))
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        return None
    hostname = parsed.hostname.lower()
    path = parsed.path.rstrip("/")
    for spec in _NATIVE_EMBEDDING_PROTOCOLS.values():
        if spec.matches_base_url(hostname, path):
            return spec.name
    return None


def resolve_native_image_embedding_protocol(base_url: str) -> str | None:
    """向后兼容别名：识别官方多模态地址并返回对应原生协议。"""
    return resolve_native_embedding_protocol(base_url)


def _is_dashscope_hostname(hostname: str) -> bool:
    """判断小写 hostname 是否为百炼官方推理域名（共享 DashScope 域名或业务空间专属域名）。"""
    return hostname == _DASHSCOPE_HOSTNAME or _DASHSCOPE_WORKSPACE_HOSTNAME_PATTERN.fullmatch(hostname) is not None


def _matches_dashscope_base_url(hostname: str, path: str) -> bool:
    return _is_dashscope_hostname(hostname) and path in _DASHSCOPE_BASE_PATHS


def _matches_ark_base_url(hostname: str, path: str) -> bool:
    return hostname == "ark.cn-beijing.volces.com" and path in _ARK_BASE_PATHS


def _build_dashscope_endpoint_url(base_url: str) -> str:
    parsed = urlsplit(normalize_openai_base_url(str(base_url or "")))
    return f"{parsed.scheme}://{parsed.netloc}{_DASHSCOPE_NATIVE_PATH}"


def _build_ark_endpoint_url(base_url: str) -> str:
    """豆包的套餐/Coding Plan/普通网关都在各自基路径下提供 /embeddings/multimodal，必须保留原基路径。"""
    parsed = urlsplit(normalize_openai_base_url(str(base_url or "")))
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}{_ARK_NATIVE_SUFFIX}"


def _matches_siliconflow_base_url(hostname: str, path: str) -> bool:
    return hostname in {"api.siliconflow.cn", "api.siliconflow.com"} and path == "/v1"


def resolve_compatible_image_embedding_input(base_url: str) -> Dict[str, Any] | None:
    """识别已注册的 `/embeddings` 兼容官方地址，并返回图片输入模板副本。"""
    parsed = urlsplit(normalize_openai_base_url(str(base_url or "")))
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        return None
    hostname = parsed.hostname.lower()
    path = parsed.path.rstrip("/")
    for preset in _COMPATIBLE_IMAGE_EMBEDDING_PRESETS.values():
        if preset.matches_base_url(hostname, path):
            return deepcopy(dict(preset.input_template))
    return None


def build_compatible_image_embedding_fingerprint(
    input_template: Mapping[str, Any], extra_params: Mapping[str, Any]
) -> str:
    """按编排器现有模板指纹格式记录自动适配后的实际图片输入。"""
    fingerprint_payload = {
        "input": input_template,
        "body": None,
        "task": extra_params.get("task"),
        "dimensions": extra_params.get("dimensions"),
    }
    return hashlib.sha256(
        json.dumps(fingerprint_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _extract_native_overrides(extra_params: Mapping[str, Any] | None) -> Tuple[Dict[str, Any], Dict[str, str], Dict[str, Any]]:
    extra = _normalize_extra_params(extra_params)
    extra_headers = {str(key): str(value) for key, value in _pop_mapping(extra, "headers").items()}
    extra_query = dict(_pop_mapping(extra, "query"))
    # 与 OpenAI 兼容路径保持一致：body 子对象视为请求体参数，同名普通键优先级更高
    body_mapping = _pop_mapping(extra, "body")
    merged = {**body_mapping, **extra}
    return merged, extra_headers, extra_query


def build_native_image_embedding_request(
    protocol: str,
    *,
    base_url: str,
    model_identifier: str,
    image_bytes: bytes,
    mime_type: str,
    extra_params: Mapping[str, Any] | None = None,
) -> NativeEmbeddingRequest:
    """构造指定协议的原生图片嵌入请求。"""
    spec = get_native_embedding_protocol(protocol)
    extra, extra_headers, extra_query = _extract_native_overrides(extra_params)
    encoded = base64.b64encode(image_bytes).decode("ascii")
    data_uri = f"data:{mime_type};base64,{encoded}"
    endpoint_url = spec.build_endpoint_url(base_url)
    payload, semantic_params = spec.build_image_payload(extra, model_identifier, data_uri)
    return NativeEmbeddingRequest(
        protocol=spec.name,
        endpoint_url=endpoint_url,
        payload=payload,
        semantic_params=semantic_params,
        extra_headers=extra_headers,
        extra_query=extra_query,
    )


def build_native_text_embedding_request(
    protocol: str,
    *,
    base_url: str,
    model_identifier: str,
    text: str,
    extra_params: Mapping[str, Any] | None = None,
) -> NativeEmbeddingRequest:
    """构造指定协议的原生文本嵌入请求。"""
    spec = get_native_embedding_protocol(protocol)
    extra, extra_headers, extra_query = _extract_native_overrides(extra_params)
    endpoint_url = spec.build_endpoint_url(base_url)
    payload, semantic_params = spec.build_text_payload(extra, model_identifier, text)
    return NativeEmbeddingRequest(
        protocol=spec.name,
        endpoint_url=endpoint_url,
        payload=payload,
        semantic_params=semantic_params,
        extra_headers=extra_headers,
        extra_query=extra_query,
    )


def parse_native_embedding_response(
    protocol: str,
    raw_response: Any,
    *,
    media_label: str = "图片",
) -> NativeEmbeddingResult:
    """按命中协议解析原生多模态嵌入响应（支持图片与文本响应）。"""
    if not isinstance(raw_response, Mapping):
        raise ValueError(f"{media_label}嵌入响应不是 JSON 对象")
    spec = get_native_embedding_protocol(protocol)
    embedding = spec.extract_embedding(raw_response)
    usage = spec.extract_usage(raw_response.get("usage"))
    return NativeEmbeddingResult(
        embedding=validate_embedding_vector(embedding, media_label=media_label),
        usage=usage,
    )


def parse_native_image_embedding_response(protocol: str, raw_response: Any) -> NativeEmbeddingResult:
    """向后兼容别名：按命中协议解析原生图片嵌入响应。"""
    return parse_native_embedding_response(protocol, raw_response, media_label="图片")


def extract_embedding_from_mapping(
    raw_response: Any,
    *,
    response_path: str | None = None,
    media_label: str = "文本",
) -> List[float]:
    """从通用 JSON 响应对象中按默认 `data[0].embedding` 或点分路径提取并校验向量。"""
    if not isinstance(raw_response, Mapping):
        raise ValueError(f"{media_label}嵌入响应不是 JSON 对象")

    if response_path is None:
        data = raw_response.get("data")
        if not isinstance(data, list) or not data or not isinstance(data[0], Mapping) or "embedding" not in data[0]:
            raise ValueError(f"{media_label}嵌入响应缺少 data[0].embedding")
        embedding = data[0]["embedding"]
    else:
        normalized_path = response_path.strip() if isinstance(response_path, str) else ""
        segments = normalized_path.split(".")
        if not normalized_path or any(not seg for seg in segments):
            raise ValueError("embedding_response_path 必须是非空点分路径")
        current: Any = raw_response
        for segment in segments:
            if isinstance(current, Mapping):
                if segment not in current:
                    raise ValueError(f"{media_label}嵌入响应路径 {normalized_path} 缺少字段 {segment}")
                current = current[segment]
            elif isinstance(current, list):
                if not segment.isdigit():
                    raise ValueError(f"{media_label}嵌入响应路径 {normalized_path} 的列表索引 {segment!r} 无效")
                index = int(segment)
                if index >= len(current):
                    raise ValueError(f"{media_label}嵌入响应路径 {normalized_path} 的索引 {index} 越界")
                current = current[index]
            else:
                raise ValueError(f"{media_label}嵌入响应路径 {normalized_path} 无法继续索引 {segment}")
        embedding = current

    return validate_embedding_vector(embedding, media_label=media_label)


def extract_mapping_embedding_usage(usage: Any) -> UsageTuple | None:
    """从通用 JSON 响应的 `usage` 字段提取嵌入用量元组。"""
    if not isinstance(usage, Mapping):
        return None
    prompt_tokens = _as_non_negative_int(usage.get("prompt_tokens"))
    completion_tokens = _as_non_negative_int(usage.get("completion_tokens"))
    total_tokens = _as_non_negative_int(usage.get("total_tokens"))
    if total_tokens == 0:
        total_tokens = prompt_tokens + completion_tokens
    if prompt_tokens == 0 and total_tokens > 0:
        prompt_tokens = total_tokens
    return (prompt_tokens, completion_tokens, total_tokens, 0, 0, False)


def build_native_image_embedding_fingerprint(request: NativeEmbeddingRequest, model_identifier: str) -> str:
    """计算原生图片嵌入的向量空间指纹。

    指纹覆盖协议版本、实际端点、模型标识与影响向量空间的有效参数，
    不包含图片内容或任何凭据；图片字节与密钥变化不会改变向量空间归属。
    """
    fingerprint_payload = {
        "endpoint": urlsplit(request.endpoint_url).path,
        "model": model_identifier,
        "protocol_version": f"{request.protocol}_image_embedding_v1",
        "semantic_params": request.semantic_params,
    }
    return hashlib.sha256(
        json.dumps(fingerprint_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def build_native_image_embedding_diagnostic_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """构造可写入失败快照的请求体副本，图片 Data URI 以占位符代替。"""
    return _redact_data_uris(payload)


def _build_dashscope_multimodal_payload(
    extra: Dict[str, Any],
    model_identifier: str,
    content_item: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """构造百炼原生多模态请求体，返回 `(payload, 指纹语义参数)`。"""
    for key in _DASHSCOPE_RESERVED_BODY_KEYS:
        if key in extra:
            _reject_reserved_conflict(DASHSCOPE_PROTOCOL, key)
    raw_parameters = extra.pop("parameters", None)
    if raw_parameters is None:
        parameters: Dict[str, Any] = {}
    elif isinstance(raw_parameters, Mapping):
        parameters = dict(raw_parameters)
    else:
        raise ValueError("extra_params.parameters 必须是对象")
    # 百炼的维度字段是 parameters.dimension；兼容通用的顶层 dimensions 写法
    dimensions = extra.pop("dimensions", None)
    if dimensions is not None:
        if "dimension" in parameters and parameters["dimension"] != dimensions:
            raise ValueError("extra_params.parameters.dimension 与 extra_params.dimensions 冲突")
        parameters["dimension"] = dimensions
    payload: Dict[str, Any] = {
        "model": model_identifier,
        "input": {"contents": [content_item]},
    }
    if parameters:
        payload["parameters"] = parameters
    # 其余键按原生协议原样并入顶层，交由服务端校验
    payload.update(extra)
    semantic_params = dict(parameters)
    semantic_params.update(extra)
    return payload, semantic_params


def _build_dashscope_image_payload(
    extra: Dict[str, Any],
    model_identifier: str,
    data_uri: str,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    return _build_dashscope_multimodal_payload(extra, model_identifier, {"image": data_uri})


def _build_dashscope_text_payload(
    extra: Dict[str, Any],
    model_identifier: str,
    text: str,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    return _build_dashscope_multimodal_payload(extra, model_identifier, {"text": text})


def _build_ark_multimodal_payload(
    extra: Dict[str, Any],
    model_identifier: str,
    input_item: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """构造豆包原生多模态请求体，返回 `(payload, 指纹语义参数)`。"""
    for key in _ARK_RESERVED_BODY_KEYS:
        if key in extra:
            _reject_reserved_conflict(ARK_PROTOCOL, key)
    payload: Dict[str, Any] = {
        "model": model_identifier,
        "input": [input_item],
        "encoding_format": "float",
    }
    # 其余键（如 dimensions、instructions）按原生协议并入顶层
    payload.update(extra)
    return payload, dict(extra)


def _build_ark_image_payload(
    extra: Dict[str, Any],
    model_identifier: str,
    data_uri: str,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    return _build_ark_multimodal_payload(
        extra,
        model_identifier,
        {"type": "image_url", "image_url": {"url": data_uri}},
    )


def _build_ark_text_payload(
    extra: Dict[str, Any],
    model_identifier: str,
    text: str,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    return _build_ark_multimodal_payload(
        extra,
        model_identifier,
        {"type": "text", "text": text},
    )


def _extract_dashscope_embedding(raw_response: Mapping[str, Any]) -> Any:
    output = raw_response.get("output")
    if not isinstance(output, Mapping):
        raise ValueError("百炼多模态嵌入响应缺少 output 对象")
    embeddings = output.get("embeddings")
    if not isinstance(embeddings, list) or not embeddings:
        raise ValueError("百炼多模态嵌入响应缺少 output.embeddings")
    first = embeddings[0]
    if not isinstance(first, Mapping) or "embedding" not in first:
        raise ValueError("百炼多模态嵌入响应的 output.embeddings[0] 缺少 embedding")
    return first["embedding"]


def _extract_ark_embedding(raw_response: Mapping[str, Any]) -> Any:
    # 豆包多模态嵌入的 data 是单个结果对象，与 OpenAI 的 data 列表不同
    data = raw_response.get("data")
    if not isinstance(data, Mapping):
        raise ValueError("豆包多模态嵌入响应缺少 data 对象")
    if "embedding" not in data:
        raise ValueError("豆包多模态嵌入响应的 data 缺少 embedding")
    return data["embedding"]


def _extract_total_tokens_usage(usage: Any) -> UsageTuple | None:
    if not isinstance(usage, Mapping):
        return None
    total_tokens = _as_non_negative_int(usage.get("total_tokens"))
    # 嵌入调用不参与 Prompt 缓存用量探测，末位恒为未上报
    return (total_tokens, 0, total_tokens, 0, 0, False)


def _as_non_negative_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def validate_embedding_vector(embedding: Any, *, media_label: str = "图片") -> List[float]:
    """校验向量非空且全部为有限数值，避免把异常响应写进索引。"""
    if not isinstance(embedding, list) or not embedding:
        raise ValueError(f"{media_label}嵌入响应的向量为空或不是列表")
    validated: List[float] = []
    for item in embedding:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(item):
            raise ValueError(f"{media_label}嵌入响应的向量包含非有限数值")
        validated.append(float(item))
    return validated


_validate_embedding_vector = validate_embedding_vector


def _redact_data_uris(value: Any) -> Any:
    if isinstance(value, str):
        if value.startswith("data:") and ";base64," in value:
            return f"<data URI 已省略，原始长度 {len(value)} 字符>"
        return value
    if isinstance(value, Mapping):
        return {str(key): _redact_data_uris(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_data_uris(item) for item in value]
    return value


def _normalize_extra_params(extra_params: Mapping[str, Any] | None) -> Dict[str, Any]:
    if extra_params is None:
        return {}
    if not isinstance(extra_params, Mapping):
        raise ValueError("extra_params 必须是对象")
    return dict(extra_params)


def _pop_mapping(extra: Dict[str, Any], key: str) -> Mapping[str, Any]:
    value = extra.pop(key, None)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"extra_params.{key} 必须是对象")
    return value


def _reject_reserved_conflict(protocol: str, key: str) -> None:
    raise ValueError(
        f"extra_params 不允许设置原生嵌入协议的保留字段 {key}（协议: {protocol}），"
        "该字段由本次请求的模型与输入独占"
    )


register_native_embedding_protocol(
    NativeEmbeddingProtocolSpec(
        name=DASHSCOPE_PROTOCOL,
        matches_base_url=_matches_dashscope_base_url,
        build_endpoint_url=_build_dashscope_endpoint_url,
        build_image_payload=_build_dashscope_image_payload,
        build_text_payload=_build_dashscope_text_payload,
        extract_embedding=_extract_dashscope_embedding,
        extract_usage=_extract_total_tokens_usage,
    )
)

register_native_embedding_protocol(
    NativeEmbeddingProtocolSpec(
        name=ARK_PROTOCOL,
        matches_base_url=_matches_ark_base_url,
        build_endpoint_url=_build_ark_endpoint_url,
        build_image_payload=_build_ark_image_payload,
        build_text_payload=_build_ark_text_payload,
        extract_embedding=_extract_ark_embedding,
        extract_usage=_extract_total_tokens_usage,
    )
)

register_compatible_image_embedding_preset(
    CompatibleImageEmbeddingPreset(
        name="siliconflow",
        matches_base_url=_matches_siliconflow_base_url,
        input_template={"image": "{data_uri}"},
    )
)
