"""OpenAI 兼容（OpenAI / OpenAI Responses）客户端家族的线协议方言与预设注册表。

本模块仅承载 OpenAI-compatible 传输层面的方言能力（声明式能力 Spec + 可被
`extra_params` 覆盖 + 薄官方预设表），避免在 `openai_client.py` 与 WebUI
路由中散落按域名或模型名编写的 `if/elif` 特判。
"""

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Literal, Mapping, Tuple
from urllib.parse import urlsplit

from src.llm_models.openai_compat import (
    normalize_openai_base_url,
    normalize_openai_relative_endpoint,
    split_openai_request_overrides,
)

from .asr_audio import prepare_chat_completions_audio, prepare_deepseek_audio
from .image_embedding_protocols import (
    ARK_PROTOCOL,
    DASHSCOPE_PROTOCOL,
    CompatibleImageEmbeddingPreset,
    NativeEmbeddingProtocolSpec,
    NativeEmbeddingRequest,
    NativeEmbeddingResult,
    build_compatible_image_embedding_fingerprint,
    build_native_image_embedding_diagnostic_payload,
    build_native_image_embedding_fingerprint,
    build_native_image_embedding_request,
    build_native_text_embedding_request,
    extract_embedding_from_mapping,
    extract_mapping_embedding_usage,
    get_native_embedding_protocol,
    parse_native_embedding_response,
    parse_native_image_embedding_response,
    register_compatible_image_embedding_preset,
    register_native_embedding_protocol,
    resolve_compatible_image_embedding_input,
    resolve_native_embedding_protocol,
)

__all__ = [
    "ARK_PROTOCOL",
    "ASR_ONLY_EXTRA_KEYS",
    "CHAT_COMPLETIONS_ASR_PROTOCOL",
    "CHAT_DIALECT_EXTRA_KEYS",
    "CompatibleImageEmbeddingPreset",
    "DASHSCOPE_PROTOCOL",
    "DEEPSEEK_ASR_PROTOCOL",
    "DEEPSEEK_TTS_PROTOCOL",
    "DEFAULT_OPENAI_CHAT_DIALECT",
    "EMBEDDING_PROTOCOL_EXTRA_KEYS",
    "IMAGE_EMBEDDING_ONLY_EXTRA_KEYS",
    "NativeEmbeddingProtocolSpec",
    "NativeEmbeddingRequest",
    "NativeEmbeddingResult",
    "OPENAI_ASR_PROTOCOL",
    "OPENAI_TTS_PROTOCOL",
    "OpenAIAsrProtocolSpec",
    "OpenAIChatDialectSpec",
    "OpenAITtsProtocolSpec",
    "REPLYER_METADATA_EXTRA_KEYS",
    "ResolvedAsrRequestSpec",
    "ResolvedChatDialectOptions",
    "ResolvedTtsRequest",
    "STEPFUN_TTS_PROTOCOL",
    "STEP_TTS_DEFAULT_VOICES",
    "TEXT_EMBEDDING_ONLY_EXTRA_KEYS",
    "TTS_MEDIA_TYPES_BY_FORMAT",
    "TTS_ONLY_EXTRA_KEYS",
    "build_compatible_image_embedding_fingerprint",
    "build_native_image_embedding_diagnostic_payload",
    "build_native_image_embedding_fingerprint",
    "build_native_image_embedding_request",
    "build_native_text_embedding_request",
    "build_openai_tts_request",
    "ensure_v1_endpoint_prefix",
    "extract_embedding_from_mapping",
    "extract_mapping_embedding_usage",
    "get_native_embedding_protocol",
    "get_openai_asr_protocol",
    "get_openai_tts_protocol",
    "merge_chat_extra_tools",
    "normalize_protocol_name",
    "parse_native_embedding_response",
    "parse_native_image_embedding_response",
    "register_compatible_image_embedding_preset",
    "register_native_embedding_protocol",
    "register_openai_asr_protocol",
    "register_openai_chat_dialect",
    "register_openai_tts_protocol",
    "render_payload_template",
    "resolve_chat_dialect_options",
    "resolve_compatible_image_embedding_input",
    "resolve_native_embedding_protocol",
    "resolve_openai_asr_request",
    "resolve_openai_chat_dialect",
    "resolve_tts_official_base_url",
    "validate_tts_audio_response",
]

CHAT_DIALECT_EXTRA_KEYS = frozenset({"replay_reasoning_content", "merge_extra_tools", "reasoning_field"})
"""Chat Completions 方言控制参数；仅本地消费，禁止泄露到请求体 extra_body。"""

IMAGE_EMBEDDING_ONLY_EXTRA_KEYS = frozenset({"image_embedding_input", "image_embedding_body"})
"""仅图片嵌入路径使用的声明式模板键。"""

TEXT_EMBEDDING_ONLY_EXTRA_KEYS = frozenset(
    {"embedding_path", "embedding_input", "embedding_body", "embedding_response_path"}
)
"""仅文本嵌入路径使用的声明式模板键。"""

EMBEDDING_PROTOCOL_EXTRA_KEYS = frozenset({"embedding_protocol"})
"""嵌入协议选择键。"""

ASR_ONLY_EXTRA_KEYS = frozenset({"audio_transcription_path", "asr_protocol"})
"""仅 ASR 转写路径使用的声明式键。"""

TTS_ONLY_EXTRA_KEYS = frozenset({"voice_id", "tts_protocol", "tts_path", "tts_body"})
"""仅 TTS 语音合成路径使用的声明式键。"""

REPLYER_METADATA_EXTRA_KEYS = frozenset({"prompt_profile"})
"""仅回复器模板档位路由消费的元数据键，禁止泄露到上游请求体。"""

OPENAI_ASR_PROTOCOL = "openai"
DEEPSEEK_ASR_PROTOCOL = "deepseek"
CHAT_COMPLETIONS_ASR_PROTOCOL = "chat_completions"

OPENAI_TTS_PROTOCOL = "openai"
DEEPSEEK_TTS_PROTOCOL = "deepseek"
STEPFUN_TTS_PROTOCOL = "stepfun"

TTS_MEDIA_TYPES_BY_FORMAT: Dict[str, str] = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "opus": "audio/ogg",
    "ogg": "audio/ogg",
    "flac": "audio/flac",
    "aac": "audio/aac",
    "pcm": "audio/pcm",
}
"""TTS 输出格式到 HTTP MIME 类型的标准映射。"""

STEP_TTS_DEFAULT_VOICES: Dict[str, str] = {
    "stepaudio-3-tts": "zixinnansheng",
    "stepaudio-2.5-tts": "zixinnansheng",
    "step-tts-2": "zixinnansheng",
    "step-tts-mini": "cixingnansheng",
}
"""阶跃星辰官方 TTS 模型的默认音色表。"""


def render_payload_template(value: Any, replacements: Mapping[str, str]) -> Any:
    """递归替换请求体模板中的受控 `{placeholder}` 占位符。"""

    if isinstance(value, str):
        rendered = value
        for name, replacement in replacements.items():
            rendered = rendered.replace("{" + name + "}", replacement)
        return rendered
    if isinstance(value, list):
        return [render_payload_template(item, replacements) for item in value]
    if isinstance(value, Mapping):
        return {str(key): render_payload_template(item, replacements) for key, item in value.items()}
    return deepcopy(value)


def normalize_protocol_name(raw_protocol: Any, *, param_name: str) -> str | None:
    """校验并规范化显式声明的协议名称。"""

    if raw_protocol is None:
        return None
    if not isinstance(raw_protocol, str) or not raw_protocol.strip():
        raise ValueError(f"{param_name} 必须是非空字符串")
    return raw_protocol.strip().lower()


def ensure_v1_endpoint_prefix(base_url_path: str, relative_path: str) -> str:
    """按基础地址路径是否已以 `/v1` 结尾规范化内置子路径。"""

    normalized_relative = relative_path if relative_path.startswith("/") else f"/{relative_path}"
    if base_url_path.rstrip("/").endswith("/v1"):
        return normalized_relative
    return f"/v1{normalized_relative}"


def _parse_base_url_host_path(base_url: str) -> Tuple[str, str] | None:
    """解析规范化后的小写主机名与基础路径。"""

    normalized = normalize_openai_base_url(str(base_url or ""))
    if not normalized:
        return None
    parsed = urlsplit(normalized)
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        return None
    return parsed.hostname.lower(), parsed.path.rstrip("/")


# ============================================================================
# Chat Completions 方言
# ============================================================================


@dataclass(frozen=True)
class OpenAIChatDialectSpec:
    """单个 OpenAI Chat Completions 兼容端点的默认方言规格。"""

    name: str
    matches_base_url: Callable[[str, str], bool]
    reasoning_keys: Tuple[str, ...] = ("reasoning_content", "reasoning")
    replay_reasoning_content: bool = False
    server_tool_types: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ResolvedChatDialectOptions:
    """单次 Chat Completions 请求经 `extra_params` 覆盖后的最终方言选项。"""

    replay_reasoning_content: bool
    merge_extra_tools: bool | None
    reasoning_keys: Tuple[str, ...]


DEFAULT_OPENAI_CHAT_DIALECT = OpenAIChatDialectSpec(
    name="openai",
    matches_base_url=lambda _host, _path: False,
)
"""标准 OpenAI Chat Completions 默认方言。"""

_CHAT_DIALECTS: Dict[str, OpenAIChatDialectSpec] = {}


def register_openai_chat_dialect(spec: OpenAIChatDialectSpec) -> None:
    """注册一个 Chat Completions 方言预设。"""

    normalized_name = spec.name.strip().lower()
    if not normalized_name:
        raise ValueError("Chat 方言名称不能为空")
    _CHAT_DIALECTS[normalized_name] = spec


def resolve_openai_chat_dialect(base_url: str) -> OpenAIChatDialectSpec:
    """按 `base_url` 解析匹配的 Chat Completions 官方方言；未命中时返回标准方言。"""

    host_path = _parse_base_url_host_path(base_url)
    if host_path is None:
        return DEFAULT_OPENAI_CHAT_DIALECT
    hostname, path = host_path
    for spec in _CHAT_DIALECTS.values():
        if spec.matches_base_url(hostname, path):
            return spec
    return DEFAULT_OPENAI_CHAT_DIALECT


def resolve_chat_dialect_options(
    dialect: OpenAIChatDialectSpec,
    extra_params: Mapping[str, Any] | None,
) -> Tuple[ResolvedChatDialectOptions, Dict[str, Any]]:
    """结合方言预设与单次请求 `extra_params` 产出最终选项与清理后的参数副本。"""

    sanitized = dict(extra_params or {})
    for key in REPLYER_METADATA_EXTRA_KEYS:
        sanitized.pop(key, None)
    raw_replay = sanitized.pop("replay_reasoning_content", None)
    raw_merge_tools = sanitized.pop("merge_extra_tools", None)
    raw_reasoning_field = sanitized.pop("reasoning_field", None)

    if raw_replay is not None and not isinstance(raw_replay, bool):
        raise ValueError("replay_reasoning_content 必须是布尔值")
    if raw_merge_tools is not None and not isinstance(raw_merge_tools, bool):
        raise ValueError("merge_extra_tools 必须是布尔值")

    custom_reasoning_field: str | None = None
    if raw_reasoning_field is not None:
        if not isinstance(raw_reasoning_field, str) or not raw_reasoning_field.strip():
            raise ValueError("reasoning_field 必须是非空字符串")
        custom_reasoning_field = raw_reasoning_field.strip()

    base_keys = dialect.reasoning_keys or ("reasoning_content", "reasoning")
    if custom_reasoning_field is not None:
        reasoning_keys = (custom_reasoning_field, *(key for key in base_keys if key != custom_reasoning_field))
    else:
        reasoning_keys = base_keys

    options = ResolvedChatDialectOptions(
        replay_reasoning_content=dialect.replay_reasoning_content if raw_replay is None else raw_replay,
        merge_extra_tools=raw_merge_tools,
        reasoning_keys=reasoning_keys,
    )
    return options, sanitized


def merge_chat_extra_tools(
    dialect: OpenAIChatDialectSpec,
    options: ResolvedChatDialectOptions,
    *,
    raw_extra_params: Mapping[str, Any],
    extra_body: Dict[str, Any],
    tools_payload: List[Any] | None,
) -> List[Any] | None:
    """按方言能力决定是否把 `extra_params.tools` 与函数工具一并发送。"""

    if options.merge_extra_tools is False:
        return tools_payload

    configured_tools = raw_extra_params.get("tools", extra_body.get("tools"))
    if configured_tools is None:
        return tools_payload

    if options.merge_extra_tools is True:
        if not isinstance(configured_tools, list) or not all(isinstance(tool, dict) for tool in configured_tools):
            raise ValueError("merge_extra_tools 开启时 extra_params.tools 必须是工具对象列表")
        if not configured_tools:
            return tools_payload
        extra_body.pop("tools", None)
        return [*(tools_payload or []), *configured_tools]

    if dialect.server_tool_types and isinstance(configured_tools, list) and any(
        isinstance(tool, dict) and tool.get("type") in dialect.server_tool_types for tool in configured_tools
    ):
        extra_body.pop("tools", None)
        return [*(tools_payload or []), *configured_tools]

    return tools_payload


register_openai_chat_dialect(
    OpenAIChatDialectSpec(
        name="deepseek",
        matches_base_url=lambda host, _path: host == "api.deepseek.com",
        reasoning_keys=("reasoning_content", "reasoning"),
        replay_reasoning_content=True,
        server_tool_types=("deepseek_web_search",),
    )
)
register_openai_chat_dialect(
    OpenAIChatDialectSpec(
        name="groq",
        matches_base_url=lambda host, _path: host == "api.groq.com",
        reasoning_keys=("reasoning", "reasoning_content"),
    )
)
register_openai_chat_dialect(
    OpenAIChatDialectSpec(
        name="openrouter",
        matches_base_url=lambda host, _path: host == "openrouter.ai",
        reasoning_keys=("reasoning", "reasoning_content"),
    )
)


# ============================================================================
# ASR 协议方言
# ============================================================================


@dataclass(frozen=True)
class OpenAIAsrProtocolSpec:
    """单个 OpenAI 兼容 ASR 协议规格。"""

    name: str
    endpoint_path: str
    operation: str
    send_model: bool = True
    ensure_v1_prefix: bool = False
    use_sdk_transcriptions: bool = False
    request_format: Literal["multipart", "chat_completions_input_audio"] = "multipart"
    matches_model: Callable[[str, str, str], bool] | None = None
    prepare_audio: Callable[[bytes, str], Tuple[str, bytes] | Tuple[str, bytes, str]] | None = None


@dataclass(frozen=True)
class ResolvedAsrRequestSpec:
    """解析完成的单次 ASR 请求规格与待透传的额外参数。"""

    protocol: str
    endpoint: str
    operation: str
    send_model: bool
    use_sdk_transcriptions: bool
    request_format: Literal["multipart", "chat_completions_input_audio"]
    prepare_audio: Callable[[bytes, str], Tuple[str, bytes] | Tuple[str, bytes, str]] | None
    remaining_extra_params: Dict[str, Any]


_DEFAULT_OPENAI_ASR_SPEC = OpenAIAsrProtocolSpec(
    name=OPENAI_ASR_PROTOCOL,
    endpoint_path="/audio/transcriptions",
    operation="audio.transcriptions.create",
    send_model=True,
    ensure_v1_prefix=False,
    use_sdk_transcriptions=True,
)

_ASR_PROTOCOLS: Dict[str, OpenAIAsrProtocolSpec] = {}


def register_openai_asr_protocol(spec: OpenAIAsrProtocolSpec) -> None:
    """注册一个 ASR 协议规格。"""

    normalized_name = spec.name.strip().lower()
    if not normalized_name:
        raise ValueError("ASR 协议名称不能为空")
    _ASR_PROTOCOLS[normalized_name] = spec


def get_openai_asr_protocol(name: str) -> OpenAIAsrProtocolSpec:
    """按协议名获取 ASR 协议规格。"""

    normalized = name.strip().lower()
    if normalized == OPENAI_ASR_PROTOCOL:
        return _DEFAULT_OPENAI_ASR_SPEC
    spec = _ASR_PROTOCOLS.get(normalized)
    if spec is None:
        supported = ", ".join(sorted([OPENAI_ASR_PROTOCOL, *_ASR_PROTOCOLS]))
        raise ValueError(f"未知的 ASR 协议: {name}（支持: {supported}）")
    return spec


def resolve_openai_asr_request(
    *,
    base_url: str,
    model_type: str,
    model_identifier: str,
    extra_params: Mapping[str, Any] | None,
) -> ResolvedAsrRequestSpec:
    """解析单次 ASR 请求的协议、端点、音频预处理策略与剩余参数。"""

    extra: Dict[str, Any] = {
        key: value
        for key, value in dict(extra_params or {}).items()
        if key not in IMAGE_EMBEDDING_ONLY_EXTRA_KEYS
        and key not in TEXT_EMBEDDING_ONLY_EXTRA_KEYS
        and key not in EMBEDDING_PROTOCOL_EXTRA_KEYS
        and key not in TTS_ONLY_EXTRA_KEYS
        and key not in CHAT_DIALECT_EXTRA_KEYS
        and key not in REPLYER_METADATA_EXTRA_KEYS
    }
    raw_protocol = extra.pop("asr_protocol", None)
    raw_custom_path = extra.pop("audio_transcription_path", None)

    protocol_name = normalize_protocol_name(raw_protocol, param_name="asr_protocol")
    custom_path = (
        normalize_openai_relative_endpoint(raw_custom_path, param_name="audio_transcription_path")
        if raw_custom_path is not None
        else None
    )

    if protocol_name is not None:
        spec = get_openai_asr_protocol(protocol_name)
    elif custom_path is not None:
        spec = _DEFAULT_OPENAI_ASR_SPEC
    else:
        matched: OpenAIAsrProtocolSpec | None = None
        for candidate in _ASR_PROTOCOLS.values():
            if candidate.matches_model is not None and candidate.matches_model(base_url, model_type, model_identifier):
                matched = candidate
                break
        spec = matched or _DEFAULT_OPENAI_ASR_SPEC

    base_path = urlsplit(normalize_openai_base_url(str(base_url or ""))).path
    if custom_path is not None:
        endpoint = custom_path
        use_sdk_transcriptions = False
    else:
        endpoint = (
            ensure_v1_endpoint_prefix(base_path, spec.endpoint_path)
            if spec.ensure_v1_prefix
            else spec.endpoint_path
        )
        use_sdk_transcriptions = spec.use_sdk_transcriptions

    return ResolvedAsrRequestSpec(
        protocol=spec.name,
        endpoint=endpoint,
        operation=spec.operation,
        send_model=spec.send_model,
        use_sdk_transcriptions=use_sdk_transcriptions,
        request_format=spec.request_format,
        prepare_audio=spec.prepare_audio,
        remaining_extra_params=extra,
    )


def _matches_mimo_asr_model(base_url: str, model_type: str, model_identifier: str) -> bool:
    """匹配小米 MiMo 官方或 `mimo-*-asr` 命名模型的语音识别协议。"""

    if model_type != "asr":
        return False
    normalized_model = model_identifier.strip().lower()
    if "asr" not in normalized_model:
        return False
    if normalized_model.startswith("mimo-"):
        return True
    parsed = _parse_base_url_host_path(base_url)
    return parsed is not None and parsed[0] == "api.xiaomimimo.com"


register_openai_asr_protocol(
    OpenAIAsrProtocolSpec(
        name=DEEPSEEK_ASR_PROTOCOL,
        endpoint_path="/tools/asr",
        operation="deepseek.tools.asr",
        send_model=False,
        ensure_v1_prefix=True,
        use_sdk_transcriptions=False,
        matches_model=lambda _base, model_type, model_id: model_type == "asr" and model_id == "deepseek-asr",
        prepare_audio=lambda data, _model_type: prepare_deepseek_audio(data),
    )
)

register_openai_asr_protocol(
    OpenAIAsrProtocolSpec(
        name=CHAT_COMPLETIONS_ASR_PROTOCOL,
        endpoint_path="/chat/completions",
        operation="chat.completions.audio_transcription",
        send_model=True,
        ensure_v1_prefix=False,
        use_sdk_transcriptions=False,
        request_format="chat_completions_input_audio",
        matches_model=_matches_mimo_asr_model,
        prepare_audio=lambda data, _model_type: prepare_chat_completions_audio(data),
    )
)


# ============================================================================
# TTS 协议方言
# ============================================================================


@dataclass(frozen=True)
class OpenAITtsProtocolSpec:
    """单个 OpenAI 兼容 TTS 协议规格。"""

    name: str
    endpoint_path: str
    build_body: Callable[[str, str, str, Mapping[str, Any]], Dict[str, Any]]
    ensure_v1_prefix: bool = False
    default_voices: Mapping[str, str] = field(default_factory=dict)
    allowed_voices: Tuple[str, ...] | None = None
    invalid_voice_error: Callable[[str], str] | None = None
    empty_voice_error: str | None = None
    max_text_length: int | None = None
    max_text_error: str | None = None
    official_base_url: str | None = None
    matches_model: Callable[[str, str], bool] | None = None


@dataclass(frozen=True)
class ResolvedTtsRequest:
    """构建完成的单次 OpenAI 兼容 TTS HTTP 请求描述。"""

    protocol: str
    endpoint: str
    body: Dict[str, Any]
    extra_headers: Dict[str, str]
    extra_query: Dict[str, Any]
    media_type: str


def _build_standard_openai_tts_body(
    model: str,
    text: str,
    voice: str,
    extra_body: Mapping[str, Any],
) -> Dict[str, Any]:
    body: Dict[str, Any] = dict(extra_body)
    body["model"] = model
    body["input"] = text
    body["voice"] = voice
    body.setdefault("response_format", "wav")
    return body


def _build_deepseek_tts_body(
    _model: str,
    text: str,
    voice: str,
    extra_body: Mapping[str, Any],
) -> Dict[str, Any]:
    body: Dict[str, Any] = dict(extra_body)
    body["text"] = text
    body["voice_id"] = voice
    body.setdefault("format", "wav")
    return body


_DEFAULT_OPENAI_TTS_SPEC = OpenAITtsProtocolSpec(
    name=OPENAI_TTS_PROTOCOL,
    endpoint_path="/audio/speech",
    build_body=_build_standard_openai_tts_body,
    ensure_v1_prefix=False,
    empty_voice_error="请为语音合成模型指定音色（voice_id）",
)

_TTS_PROTOCOLS: Dict[str, OpenAITtsProtocolSpec] = {}


def register_openai_tts_protocol(spec: OpenAITtsProtocolSpec) -> None:
    """注册一个 TTS 协议规格。"""

    normalized_name = spec.name.strip().lower()
    if not normalized_name:
        raise ValueError("TTS 协议名称不能为空")
    _TTS_PROTOCOLS[normalized_name] = spec


def get_openai_tts_protocol(name: str) -> OpenAITtsProtocolSpec:
    """按协议名获取 TTS 协议规格。"""

    normalized = name.strip().lower()
    if normalized == OPENAI_TTS_PROTOCOL:
        return _DEFAULT_OPENAI_TTS_SPEC
    spec = _TTS_PROTOCOLS.get(normalized)
    if spec is None:
        supported = ", ".join(sorted([OPENAI_TTS_PROTOCOL, *_TTS_PROTOCOLS]))
        raise ValueError(f"未知的 TTS 协议: {name}（支持: {supported}）")
    return spec


def resolve_tts_official_base_url(model_identifier: str) -> str | None:
    """按注册的 TTS 预设查找已知官方试听地址；未知模型或插件模板返回 None。"""

    for spec in _TTS_PROTOCOLS.values():
        if (
            spec.official_base_url
            and spec.matches_model is not None
            and spec.matches_model("", model_identifier)
        ):
            return spec.official_base_url
    return None


def build_openai_tts_request(
    *,
    base_url: str,
    model: str,
    text: str,
    voice_id: str | None,
    extra_params: Mapping[str, Any] | None = None,
) -> ResolvedTtsRequest:
    """按预设或声明式 `extra_params` 构造一次 TTS HTTP 请求。"""

    extra: Dict[str, Any] = {
        key: value
        for key, value in dict(extra_params or {}).items()
        if key not in IMAGE_EMBEDDING_ONLY_EXTRA_KEYS
        and key not in TEXT_EMBEDDING_ONLY_EXTRA_KEYS
        and key not in EMBEDDING_PROTOCOL_EXTRA_KEYS
        and key not in ASR_ONLY_EXTRA_KEYS
        and key not in CHAT_DIALECT_EXTRA_KEYS
        and key not in REPLYER_METADATA_EXTRA_KEYS
    }
    extra_voice_id = extra.pop("voice_id", None)
    effective_voice_input = voice_id if voice_id is not None else extra_voice_id
    raw_protocol = extra.pop("tts_protocol", None)
    raw_path = extra.pop("tts_path", None)
    raw_body = extra.pop("tts_body", None)

    protocol_name = normalize_protocol_name(raw_protocol, param_name="tts_protocol")
    custom_path = (
        normalize_openai_relative_endpoint(raw_path, param_name="tts_path")
        if raw_path is not None
        else None
    )
    if raw_body is not None and not isinstance(raw_body, Mapping):
        raise ValueError("tts_body 必须是对象")

    if protocol_name is not None:
        spec = get_openai_tts_protocol(protocol_name)
    elif custom_path is not None or raw_body is not None:
        spec = _DEFAULT_OPENAI_TTS_SPEC
    else:
        matched: OpenAITtsProtocolSpec | None = None
        for candidate in _TTS_PROTOCOLS.values():
            if candidate.matches_model is not None and candidate.matches_model(base_url, model):
                matched = candidate
                break
        spec = matched or _DEFAULT_OPENAI_TTS_SPEC

    request_overrides = split_openai_request_overrides(extra)

    if effective_voice_input is None:
        resolved_voice = spec.default_voices.get(model, "")
    elif isinstance(effective_voice_input, str):
        resolved_voice = effective_voice_input
    else:
        raise ValueError("voice_id 必须是字符串")

    if spec.max_text_length is not None and not (1 <= len(text) <= spec.max_text_length):
        raise ValueError(spec.max_text_error or f"单次合成文本长度不能超过 {spec.max_text_length} 个字符")

    if raw_body is not None:
        if effective_voice_input is not None and spec.allowed_voices is not None and resolved_voice not in spec.allowed_voices:
            message = spec.invalid_voice_error(resolved_voice) if spec.invalid_voice_error else f"不支持的音色：{resolved_voice}"
            raise ValueError(message)
        rendered_body = render_payload_template(
            raw_body,
            {"text": text, "voice_id": resolved_voice, "model": model},
        )
        if not isinstance(rendered_body, dict):
            raise ValueError("tts_body 必须是对象")
        body = {**request_overrides.extra_body, **rendered_body}
    else:
        if spec.allowed_voices is not None and resolved_voice not in spec.allowed_voices:
            message = spec.invalid_voice_error(resolved_voice) if spec.invalid_voice_error else f"不支持的音色：{resolved_voice}"
            raise ValueError(message)
        if not resolved_voice.strip():
            raise ValueError(spec.empty_voice_error or "请为语音合成模型指定音色（voice_id）")
        body = spec.build_body(model, text, resolved_voice, request_overrides.extra_body)

    base_path = urlsplit(normalize_openai_base_url(str(base_url or ""))).path
    if custom_path is not None:
        endpoint = custom_path
    else:
        endpoint = (
            ensure_v1_endpoint_prefix(base_path, spec.endpoint_path)
            if spec.ensure_v1_prefix
            else spec.endpoint_path
        )

    raw_format = body.get("response_format", body.get("format", "wav"))
    normalized_format = str(raw_format).strip().lower() if raw_format is not None else "wav"
    media_type = TTS_MEDIA_TYPES_BY_FORMAT.get(normalized_format)
    if media_type is None:
        supported_formats = ", ".join(sorted(TTS_MEDIA_TYPES_BY_FORMAT))
        raise ValueError(f"不支持的语音合成格式: {raw_format}（支持: {supported_formats}）")

    extra_headers = dict(request_overrides.extra_headers)
    if not any(key.lower() == "accept" for key in extra_headers):
        extra_headers["Accept"] = media_type

    return ResolvedTtsRequest(
        protocol=spec.name,
        endpoint=endpoint,
        body=body,
        extra_headers=extra_headers,
        extra_query=dict(request_overrides.extra_query),
        media_type=media_type,
    )


def validate_tts_audio_response(model: str, audio: bytes, media_type: str) -> None:
    """校验 TTS 返回音频完整性；WAV 格式严格校验 RIFF/WAVE 头与长度。"""

    if media_type == "audio/wav":
        if len(audio) <= 44 or audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
            raise ValueError(f"{model} 未返回有效的 WAV 音频")
        # 流式 WAV 可用全 1 占位；有确定长度时拒绝发送被截断的音频。
        declared_size = int.from_bytes(audio[4:8], "little")
        if declared_size != 0xFFFFFFFF and declared_size + 8 > len(audio):
            raise ValueError(f"{model} 返回的 WAV 音频不完整")
        return

    if not audio:
        raise ValueError(f"{model} 未返回有效的音频数据")


register_openai_tts_protocol(
    OpenAITtsProtocolSpec(
        name=DEEPSEEK_TTS_PROTOCOL,
        endpoint_path="/tools/tts",
        build_body=_build_deepseek_tts_body,
        ensure_v1_prefix=True,
        default_voices={"deepseek-tts": "stella"},
        allowed_voices=("stella", "tide"),
        invalid_voice_error=lambda voice: f"未知的 DeepSeek TTS 音色：{voice}",
        official_base_url="https://api.deepseek.com",
        matches_model=lambda _base_url, model: model == "deepseek-tts",
    )
)
register_openai_tts_protocol(
    OpenAITtsProtocolSpec(
        name=STEPFUN_TTS_PROTOCOL,
        endpoint_path="/audio/speech",
        build_body=_build_standard_openai_tts_body,
        ensure_v1_prefix=True,
        default_voices=STEP_TTS_DEFAULT_VOICES,
        empty_voice_error="请选择 Step 音色",
        max_text_length=1000,
        max_text_error="Step 单次合成支持 1 至 1000 个字符",
        official_base_url="https://api.stepfun.com/v1",
        matches_model=lambda _base_url, model: model in STEP_TTS_DEFAULT_VOICES,
    )
)
