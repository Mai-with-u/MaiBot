from dataclasses import dataclass, field, replace
from typing import Any, Callable, Coroutine, Dict, List, Mapping, Set, Tuple, cast
from urllib.parse import urlparse
from uuid import uuid4

from httpx import Response

import asyncio
import base64
import io
import json
import re

from openai import APIConnectionError, APIStatusError, AsyncOpenAI, AsyncStream, DefaultAsyncHttpxClient
from openai._types import Omit, RequestOptions, omit
from openai.types.chat import (
    ChatCompletion,
    ChatCompletionAssistantMessageParam,
    ChatCompletionChunk,
    ChatCompletionContentPartImageParam,
    ChatCompletionContentPartParam,
    ChatCompletionContentPartTextParam,
    ChatCompletionMessageFunctionToolCallParam,
    ChatCompletionMessageParam,
    ChatCompletionSystemMessageParam,
    ChatCompletionToolMessageParam,
    ChatCompletionToolParam,
    ChatCompletionUserMessageParam,
)
from openai.types.shared_params.function_definition import FunctionDefinition
from openai.types.chat.chat_completion_chunk import ChoiceDelta

from src.common.llm_json import parse_llm_json
from src.common.logger import get_logger
from src.common.http_client import get_shared_ssl_context
from src.config.model_configs import APIProvider, ReasoningParseMode, ToolArgumentParseMode
from src.llm_models.exceptions import (
    EmptyResponseException,
    InterruptedStreamOutput,
    NetworkConnectionError,
    ReqAbortException,
    RespNotOkException,
    RespParseException,
)
from src.llm_models.openai_compat import (
    build_openai_compatible_client_config,
    normalize_openai_relative_endpoint,
    split_openai_request_overrides,
    validate_image_embedding_transport,
)
from src.llm_models.payload_content.context_item import (
    PROVIDER_REPLAY_SCHEMA_VERSION,
    AssistantMessageItem,
    ContextImagePart,
    ContextItem,
    ContextItemMeta,
    ContextRefusalPart,
    ContextTextPart,
    ContextToolCall,
    FunctionCallItem,
    FunctionCallOutputItem,
    ProviderActivityItem,
    ProviderOpaqueItem,
    ProviderReplayFragment,
    ProviderScope,
    ReasoningItem,
    SystemMessageItem,
    UserMessageItem,
    build_portable_output_items,
    build_provider_endpoint_fingerprint,
)
from src.llm_models.payload_content.resp_format import RespFormat, RespFormatType
from src.llm_models.payload_content.tool_option import (
    TOOL_CALL_SOURCE_EXTRA_KEY,
    TOOL_CALL_SOURCE_REASONING,
    TOOL_CALL_SOURCE_RESPONSE,
    ToolCall,
    ToolOption,
)

from .adapter_base import (
    AdapterClient,
    ProviderResponseParser,
    ProviderStreamResponseHandler,
    await_task_with_interrupt,
)
from .asr_audio import transcription_filename
from .base_client import (
    APIResponse,
    AudioTranscriptionRequest,
    EmbeddingRequest,
    ImageEmbeddingRequest,
    RequestTraceContext,
    ResponseRequest,
    SpeechAudio,
    UsageRecord,
    UsageTuple,
    client_registry,
)
from .openai_dialects import (
    ASR_ONLY_EXTRA_KEYS,
    CHAT_DIALECT_EXTRA_KEYS,
    EMBEDDING_PROTOCOL_EXTRA_KEYS,
    IMAGE_EMBEDDING_ONLY_EXTRA_KEYS,
    OpenAIChatDialectSpec,
    REPLYER_METADATA_EXTRA_KEYS,
    TEXT_EMBEDDING_ONLY_EXTRA_KEYS,
    TTS_ONLY_EXTRA_KEYS,
    build_compatible_image_embedding_fingerprint,
    build_native_image_embedding_diagnostic_payload,
    build_native_image_embedding_fingerprint,
    build_native_image_embedding_request,
    build_native_text_embedding_request,
    build_openai_tts_request,
    extract_embedding_from_mapping,
    extract_mapping_embedding_usage,
    get_native_embedding_protocol,
    merge_chat_extra_tools,
    normalize_protocol_name,
    parse_native_embedding_response,
    parse_native_image_embedding_response,
    render_payload_template,
    resolve_chat_dialect_options,
    resolve_compatible_image_embedding_input,
    resolve_native_embedding_protocol,
    resolve_openai_asr_request,
    resolve_openai_chat_dialect,
    validate_tts_audio_response,
)
from ..request_snapshot import (
    attach_request_snapshot,
    has_request_snapshot,
    save_failed_request_snapshot,
    serialize_audio_request_snapshot,
    serialize_embedding_request_snapshot,
    serialize_image_embedding_request_snapshot,
    serialize_response_request_snapshot,
)

logger = get_logger("llm_models")

SUPPORTED_OPENAI_IMAGE_FORMATS = {"jpeg", "png", "webp"}
"""OpenAI 兼容图片输入稳定支持的格式集合。"""

THINK_CONTENT_PATTERN = re.compile(
    r"<think>(?P<think>.*?)</think>(?P<content>.*)|<think>(?P<think_unclosed>.*)|(?P<content_only>.+)",
    re.DOTALL,
)
"""用于解析 `<think>` 推理块的正则表达式。"""

CHAT_COMPLETIONS_RESERVED_EXTRA_BODY_KEYS = {
    "max_tokens",
    "messages",
    "model",
    "response_format",
    "stream",
    "temperature",
    "tools",
}
"""由当前客户端显式承载、不应再落入 `extra_body` 的字段集合。"""

_SDK_AUTH_PLACEHOLDER_API_KEY = "maibot-sdk-auth-disabled"
"""鉴权不交给 SDK 时传给 `AsyncOpenAI` 的占位密钥。

OpenAI SDK 2.34+ 构造时拒绝空 `api_key`，且每次请求要么带 `Authorization` 头、要么显式省略它；
占位密钥只用于通过构造校验，它生成的 `Authorization` 头会被自定义鉴权头覆盖或在请求时被省略。"""

_AUTHORIZATION_HEADER = "Authorization"


def _canonicalize_authorization_header(headers: Dict[str, str]) -> Dict[str, str]:
    """把任意大小写的 Authorization 请求头统一为标准写法。

    SDK 按精确键名合并请求头：大小写不同的同名头会与占位密钥生成的 `Authorization` 头同时发出，
    或被请求级的省略标记误删，所以先统一键名。
    """

    return {
        (_AUTHORIZATION_HEADER if key.lower() == _AUTHORIZATION_HEADER.lower() else key): value
        for key, value in headers.items()
    }


_MODELS_REQUIRING_MAX_COMPLETION_TOKENS: Set[Tuple[str, str]] = set()
"""记录本进程内已确认「仅支持 max_completion_tokens」的模型，键为 (base_url, model_identifier)。
命中后直接使用 max_completion_tokens，避免重复触发首次失败重试。"""

OpenAIStreamResponseHandler = Callable[
    [AsyncStream[ChatCompletionChunk], asyncio.Event | None],
    Coroutine[Any, Any, Tuple[APIResponse, UsageTuple | None]],
]
"""OpenAI 流式响应处理函数类型。"""

OpenAIResponseParser = Callable[[ChatCompletion], Tuple[APIResponse, UsageTuple | None]]
"""OpenAI 非流式响应解析函数类型。"""


def _build_fallback_tool_call_id(prefix: str) -> str:
    """为缺失原始调用 ID 的工具调用生成唯一兜底标识。"""

    normalized_prefix = str(prefix).strip() or "tool_call"
    return f"{normalized_prefix}_{uuid4().hex}"


def _build_tool_call_extra_content(source: str) -> Dict[str, Any]:
    """构造工具调用来源元信息。"""

    return {TOOL_CALL_SOURCE_EXTRA_KEY: source}


def _set_tool_call_source(tool_call: ToolCall, source: str) -> ToolCall:
    """给工具调用补充来源标记，保留已有 provider metadata。"""

    extra_content = dict(tool_call.extra_content or {})
    extra_content[TOOL_CALL_SOURCE_EXTRA_KEY] = source
    tool_call.extra_content = extra_content
    return tool_call


def _extract_reasoning_content(message_part: Any, reasoning_key: str | Tuple[str, ...]) -> str | None:
    """从 OpenAI 兼容响应对象中按优先级读取原生推理内容。"""
    if isinstance(reasoning_key, str):
        candidate_keys: Tuple[str, ...] = (
            (reasoning_key,) if reasoning_key == "reasoning" else (reasoning_key, "reasoning")
        )
    else:
        candidate_keys = reasoning_key

    for key in candidate_keys:
        native_reasoning = getattr(message_part, key, None)
        if isinstance(native_reasoning, str) and native_reasoning:
            return native_reasoning
    return None


def _normalize_reasoning_parse_mode(parse_mode: str | ReasoningParseMode) -> ReasoningParseMode:
    """将配置中的推理解析模式收敛为枚举值。

    Args:
        parse_mode: 原始解析模式配置。

    Returns:
        ReasoningParseMode: 规范化后的解析模式；未知值会回退为 `AUTO`。
    """
    if isinstance(parse_mode, ReasoningParseMode):
        return parse_mode
    try:
        return ReasoningParseMode(parse_mode)
    except ValueError:
        logger.warning(f"未识别的推理解析模式 {parse_mode}，已回退为 auto")
        return ReasoningParseMode.AUTO


def _normalize_tool_argument_parse_mode(parse_mode: str | ToolArgumentParseMode) -> ToolArgumentParseMode:
    """将配置中的工具参数解析模式收敛为枚举值。

    Args:
        parse_mode: 原始解析模式配置。

    Returns:
        ToolArgumentParseMode: 规范化后的解析模式；未知值会回退为 `AUTO`。
    """
    if isinstance(parse_mode, ToolArgumentParseMode):
        return parse_mode
    try:
        return ToolArgumentParseMode(parse_mode)
    except ValueError:
        logger.warning(f"未识别的工具参数解析模式 {parse_mode}，已回退为 auto")
        return ToolArgumentParseMode.AUTO


def _build_text_content_part(text: str) -> ChatCompletionContentPartTextParam:
    """构建文本内容片段。

    Args:
        text: 文本内容。

    Returns:
        ChatCompletionContentPartTextParam: OpenAI 兼容的文本片段。
    """
    return {
        "type": "text",
        "text": text,
    }


def _build_image_content_part(part: ContextImagePart) -> ChatCompletionContentPartImageParam:
    """构建图片内容片段。

    Args:
        part: 内部图片片段。

    Returns:
        ChatCompletionContentPartImageParam: OpenAI 兼容的图片片段。
    """
    normalized_image = _normalize_image_part_for_openai(part)
    if normalized_image is None:
        raise ValueError("图片数据无效，无法构建图片消息片段")

    image_format, image_base64 = normalized_image
    return {
        "type": "image_url",
        "image_url": {
            "url": f"data:image/{image_format};base64,{image_base64}",
        },
    }


def _normalize_image_part_for_openai(part: ContextImagePart) -> Tuple[str, str] | None:
    """返回已经在线程中归一化过的 OpenAI 图片，不再在事件循环上解码。

    Args:
        part: 内部图片片段。

    Returns:
        Tuple[str, str] | None: `(image_format, image_base64)`；格式不受支持时返回 `None`。
    """
    image_format = part.normalized_image_format
    if image_format in SUPPORTED_OPENAI_IMAGE_FORMATS and part.image_base64:
        return image_format, part.image_base64
    logger.warning(f"图片格式 {image_format} 未转换为 OpenAI 支持的格式，已跳过该图片片段")
    return None


def _convert_response_format(response_format: RespFormat | None) -> Any:
    """将内部响应格式转换为 OpenAI 兼容结构。

    Args:
        response_format: 内部响应格式定义。

    Returns:
        Any: OpenAI SDK 可接受的响应格式参数；未指定时返回 `omit`。
    """
    if response_format is None or response_format.format_type == RespFormatType.TEXT:
        return omit
    if response_format.format_type == RespFormatType.JSON_OBJ:
        return {"type": "json_object"}
    if response_format.format_type == RespFormatType.JSON_SCHEMA:
        return {
            "type": "json_schema",
            "json_schema": response_format.schema,
        }
    return omit


def _get_portable_text_part(part: Any) -> str | None:
    """返回文本或拒答片段的跨端点可见文本。"""

    if isinstance(part, ContextTextPart):
        return part.text
    if isinstance(part, ContextRefusalPart):
        return part.refusal
    return None


def _convert_text_only_message_content(message: SystemMessageItem | AssistantMessageItem) -> str:
    """将仅允许文本的消息转换为 OpenAI 兼容内容。

    部分 OpenAI 兼容服务（如阿里云百炼）只接受字符串形式的 system content，
    因此无论消息由几个文本片段组成，都按顺序直接拼接为一个字符串发送。

    Args:
        message: 内部统一消息对象。

    Returns:
        str: 拼接后的文本内容。

    Raises:
        ValueError: 当消息中包含非文本片段时抛出。
    """
    text_parts: List[str] = []
    for part in message.parts:
        part_text = _get_portable_text_part(part)
        if part_text is None:
            raise ValueError(f"{message.role.value} 消息仅支持文本片段")
        text_parts.append(part_text)
    return "".join(text_parts)


def _convert_user_message_content(message: UserMessageItem) -> str | List[ChatCompletionContentPartParam]:
    """将用户消息转换为 OpenAI 兼容内容。

    Args:
        message: 内部统一消息对象。

    Returns:
        str | List[ChatCompletionContentPartParam]: 用户消息内容结构。
    """
    # 纯文本消息统一发送字符串：部分 OpenAI 兼容服务（如阿里云百炼）只接受字符串 content，
    # 收到多段 text 数组会返回 400 "Input should be a valid string"。
    # 文本片段是同一条消息按组件顺序切分出的连续内容，片段自身已带有所需的空白与换行，
    # 因此与 get_item_text 一致地直接拼接，不额外插入分隔符；含图片时仍需使用数组。
    text_parts = [part.text for part in message.parts if isinstance(part, ContextTextPart)]
    if len(text_parts) == len(message.parts):
        return "".join(text_parts)

    content: List[ChatCompletionContentPartParam] = []
    for part in message.parts:
        if isinstance(part, ContextTextPart):
            if part.text.strip():
                content.append(_build_text_content_part(part.text))
            continue
        if not isinstance(part, ContextImagePart):
            raise ValueError("用户消息仅支持文本和图片片段")

        normalized_image = _normalize_image_part_for_openai(part)
        if normalized_image is None:
            content.append(_build_text_content_part("[图片内容不可用]"))
            continue

        image_format, image_base64 = normalized_image
        content.append(
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:image/{image_format};base64,{image_base64}",
                },
            }
        )
    if not content:
        return ""
    return content


def _convert_assistant_tool_calls(
    tool_calls: List[ContextToolCall],
) -> List[ChatCompletionMessageFunctionToolCallParam]:
    """将内部工具调用转换为 OpenAI assistant tool_calls 结构。

    Args:
        tool_calls: 内部工具调用列表。

    Returns:
        List[ChatCompletionMessageFunctionToolCallParam]: OpenAI 兼容工具调用结构。
    """
    converted_tool_calls: List[ChatCompletionMessageFunctionToolCallParam] = []
    for tool_call in tool_calls:
        converted_tool_calls.append(
            {
                "id": tool_call.call_id,
                "type": "function",
                "function": {
                    "name": tool_call.func_name,
                    "arguments": json.dumps(tool_call.materialize_args(), ensure_ascii=False),
                },
            }
        )
    return converted_tool_calls


def _sanitize_messages_for_toolless_request(items: List[ContextItem]) -> List[ContextItem]:
    """在无工具请求时清洗历史工具调用链，避免兼容接口拒收消息。"""
    return [item for item in items if not isinstance(item, (FunctionCallItem, FunctionCallOutputItem))]


def _convert_assistant_item_group(
    items: List[ContextItem],
    reasoning_scope: ProviderScope | None,
) -> ChatCompletionAssistantMessageParam | None:
    """把相邻的模型输出 Items 折叠为 Chat assistant message。"""

    text_parts: List[str] = []
    reasoning_parts: List[str] = []
    tool_calls: List[ContextToolCall] = []
    for item in items:
        if isinstance(item, AssistantMessageItem):
            for part in item.parts:
                part_text = _get_portable_text_part(part)
                if part_text is None:
                    raise ValueError("Chat assistant message 仅支持文本片段")
                text_parts.append(part_text)
        elif isinstance(item, FunctionCallItem):
            tool_calls.append(item.tool_call)
        elif isinstance(item, ReasoningItem) and reasoning_scope is not None:
            if item.replay is not None and item.replay.scope == reasoning_scope:
                reasoning_parts.append(item.replay.materialize()["reasoning_content"])

    content = "".join(text_parts)
    if not content and not tool_calls:
        return None
    payload: ChatCompletionAssistantMessageParam = {
        "role": "assistant",
        "content": content or None,
    }
    if tool_calls:
        payload["tool_calls"] = _convert_assistant_tool_calls(tool_calls)
    if reasoning_parts:
        # DeepSeek 在带工具的请求中要求回传先前 assistant 消息的原生推理字段。
        return cast(ChatCompletionAssistantMessageParam, {**payload, "reasoning_content": "".join(reasoning_parts)})
    return payload


def _convert_messages(
    items: List[ContextItem], reasoning_scope: ProviderScope | None = None
) -> List[ChatCompletionMessageParam]:
    """将内部消息列表转换为 OpenAI 兼容消息列表。

    Args:
        items: 内部 Context Items。
        reasoning_scope: 允许回放原生推理的 Provider 范围。

    Returns:
        List[ChatCompletionMessageParam]: OpenAI SDK 所需的消息结构列表。
    """
    converted_messages: List[ChatCompletionMessageParam] = []
    index = 0
    while index < len(items):
        item = items[index]
        if isinstance(item, SystemMessageItem):
            system_payload: ChatCompletionSystemMessageParam = {
                "role": "system",
                "content": _convert_text_only_message_content(item),
            }
            converted_messages.append(system_payload)
            index += 1
            continue

        if isinstance(item, UserMessageItem):
            user_payload: ChatCompletionUserMessageParam = {
                "role": "user",
                "content": _convert_user_message_content(item),
            }
            converted_messages.append(user_payload)
            index += 1
            continue

        if isinstance(item, FunctionCallOutputItem):
            tool_payload: ChatCompletionToolMessageParam = {
                "role": "tool",
                "content": item.output,
                "tool_call_id": item.call_id,
            }
            converted_messages.append(tool_payload)
            index += 1
            continue

        if isinstance(
            item,
            (ReasoningItem, AssistantMessageItem, FunctionCallItem, ProviderActivityItem, ProviderOpaqueItem),
        ):
            group_items: List[ContextItem] = [item]
            index += 1
            while index < len(items):
                next_item = items[index]
                if not isinstance(
                    next_item,
                    (ReasoningItem, AssistantMessageItem, FunctionCallItem, ProviderActivityItem, ProviderOpaqueItem),
                ):
                    break
                if reasoning_scope is not None and next_item.meta.logical_turn_id != item.meta.logical_turn_id:
                    break
                group_items.append(next_item)
                index += 1
            assistant_payload = _convert_assistant_item_group(group_items, reasoning_scope)
            if assistant_payload is not None:
                converted_messages.append(assistant_payload)
            continue

        # ProviderActivityItem 和 ProviderOpaqueItem 没有可移植 Chat 投影。
        index += 1

    return converted_messages


def _convert_tool_options(tool_options: List[ToolOption]) -> List[ChatCompletionToolParam]:
    """将工具定义转换为 OpenAI 兼容的工具列表。

    Args:
        tool_options: 内部统一工具定义列表。

    Returns:
        List[ChatCompletionToolParam]: OpenAI SDK 所需的工具定义列表。
    """
    converted_tools: List[ChatCompletionToolParam] = []
    for tool_option in tool_options:
        parameters_schema = cast(
            Dict[str, object],
            tool_option.parameters_schema or {"type": "object", "properties": {}, "required": []},
        )
        function_schema: FunctionDefinition = {
            "name": tool_option.name,
            "description": tool_option.description,
            "parameters": parameters_schema,
        }
        converted_tools.append(
            {
                "type": "function",
                "function": function_schema,
            }
        )
    return converted_tools


def _extract_usage_record(usage: Any) -> UsageTuple | None:
    """从响应对象中提取 usage 元组，并判断供应商是否上报了 Prompt 缓存用量。

    Args:
        usage: OpenAI SDK 返回的 usage 对象。

    Returns:
        UsageTuple | None: `(prompt_tokens, completion_tokens, total_tokens,
        prompt_cache_hit_tokens, prompt_cache_miss_tokens, prompt_cache_reported)`。
    """
    if usage is None:
        return None
    if isinstance(usage, Mapping):
        prompt_tokens = usage.get("prompt_tokens", 0) or 0
        reported_hit_tokens = usage.get("prompt_cache_hit_tokens")
        reported_miss_tokens = usage.get("prompt_cache_miss_tokens")
        prompt_tokens_details = usage.get("prompt_tokens_details")
        reported_cached_tokens = (
            prompt_tokens_details.get("cached_tokens")
            if isinstance(prompt_tokens_details, Mapping)
            else None
        )
        completion_tokens = usage.get("completion_tokens", 0) or 0
        total_tokens = usage.get("total_tokens", 0) or 0
    else:
        prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
        # 用 None 哨兵区分「字段缺失」与「字段为 0」：StepFun 等供应商只在命中时返回缓存字段
        reported_hit_tokens = getattr(usage, "prompt_cache_hit_tokens", None)
        reported_miss_tokens = getattr(usage, "prompt_cache_miss_tokens", None)
        prompt_tokens_details = getattr(usage, "prompt_tokens_details", None)
        reported_cached_tokens = (
            getattr(prompt_tokens_details, "cached_tokens", None) if prompt_tokens_details is not None else None
        )
        completion_tokens = getattr(usage, "completion_tokens", 0) or 0
        total_tokens = getattr(usage, "total_tokens", 0) or 0
    prompt_cache_reported = (
        reported_hit_tokens is not None or reported_miss_tokens is not None or reported_cached_tokens is not None
    )
    prompt_cache_hit_tokens = reported_hit_tokens or reported_cached_tokens or 0
    prompt_cache_miss_tokens = reported_miss_tokens or 0
    if reported_miss_tokens is None and prompt_cache_reported:
        prompt_cache_miss_tokens = max(prompt_tokens - prompt_cache_hit_tokens, 0)
    return (
        prompt_tokens,
        completion_tokens,
        total_tokens,
        prompt_cache_hit_tokens,
        prompt_cache_miss_tokens,
        prompt_cache_reported,
    )


def _extract_transcription_usage(raw_response: Any) -> UsageTuple | None:
    """读取转写接口或 Chat Completions 的 token 用量，按时长计费的响应没有 token 数。"""
    usage = raw_response.get("usage") if isinstance(raw_response, Mapping) else getattr(raw_response, "usage", None)
    if usage is None:
        return None
    if isinstance(usage, Mapping):
        if "prompt_tokens" in usage or "completion_tokens" in usage:
            return _extract_usage_record(usage)
        if "input_tokens" not in usage or "output_tokens" not in usage:
            return None
        inputs, outputs = usage["input_tokens"], usage["output_tokens"]
        return inputs, outputs, usage.get("total_tokens", inputs + outputs)
    if usage.type == "duration":
        return None
    return usage.input_tokens, usage.output_tokens, usage.total_tokens


def _extract_chat_completion_transcription_text(raw_response: Any) -> str | None:
    """从 Chat Completions 音频转写响应中提取文本结果。"""

    if not isinstance(raw_response, Mapping):
        return None
    choices = raw_response.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first_choice = choices[0]
    if not isinstance(first_choice, Mapping):
        return None
    message = first_choice.get("message")
    if not isinstance(message, Mapping):
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        text_parts: List[str] = []
        for part in content:
            if isinstance(part, Mapping):
                text = part.get("text")
                if isinstance(text, str):
                    text_parts.append(text)
        if text_parts:
            return "".join(text_parts)
    return None


def _parse_tool_arguments(
    raw_arguments: str,
    parse_mode: ToolArgumentParseMode,
    response: Any,
) -> Dict[str, Any]:
    """解析工具调用参数字符串。

    Args:
        raw_arguments: 工具调用参数原始字符串。
        parse_mode: 参数解析模式。
        response: 原始响应对象，用于异常上下文。

    Returns:
        Dict[str, Any]: 解析后的参数字典。

    Raises:
        RespParseException: 当参数无法解析为字典时抛出。
    """
    if not raw_arguments.strip():
        return {}

    try:
        if parse_mode == ToolArgumentParseMode.STRICT:
            arguments: Any = parse_llm_json(raw_arguments, allow_code_fence=False)
        elif parse_mode == ToolArgumentParseMode.REPAIR:
            arguments = parse_llm_json(raw_arguments, repair=True)
        else:
            arguments = parse_llm_json(raw_arguments, repair=True)
            if isinstance(arguments, str) and parse_mode in {
                ToolArgumentParseMode.AUTO,
                ToolArgumentParseMode.DOUBLE_DECODE,
            }:
                arguments = parse_llm_json(arguments, repair=True)
    except json.JSONDecodeError as exc:
        raise RespParseException(response, f"响应解析失败，无法解析工具调用参数。原始参数：{raw_arguments}") from exc

    if not isinstance(arguments, dict):
        raise RespParseException(
            response,
            f"响应解析失败，工具调用参数必须解析为字典，实际类型为 {type(arguments).__name__}。",
        )
    return arguments


def _extract_reasoning_and_content(
    content: str,
    parse_mode: ReasoningParseMode,
) -> Tuple[str | None, str | None]:
    """从文本内容中提取推理内容与正式输出。

    Args:
        content: 模型返回的文本内容。
        parse_mode: 推理解析模式。

    Returns:
        Tuple[str | None, str | None]: `(reasoning_content, content)`。
    """
    if parse_mode in {ReasoningParseMode.NATIVE, ReasoningParseMode.NONE}:
        return None, content

    match = THINK_CONTENT_PATTERN.match(content)
    if not match:
        return None, content
    if match.group("think") is not None:
        reasoning_content = match.group("think").strip() or None
        final_content = match.group("content").strip() or None
        return reasoning_content, final_content
    if match.group("think_unclosed") is not None:
        return match.group("think_unclosed").strip() or None, None
    return None, match.group("content_only").strip() or None


def _get_content_block_value(content_block: Any, key: str) -> Any:
    """读取 OpenAI 兼容 content block 的字段，兼容 dict 与 SDK 对象。"""

    if isinstance(content_block, dict):
        return content_block.get(key)
    return getattr(content_block, key, None)


def _extract_content_block_text(content_block: Any, depth: int = 8) -> str:
    """从 content block 中提取文本字段。

    优先返回 text、content、reasoning、summary、thinking 中的非空字符串。
    字段值是 list 或 dict 时递归拼接，深度不超过 8 层。
    """

    if isinstance(content_block, str):
        return content_block if content_block.strip() else ""
    if isinstance(content_block, bytes) or depth <= 0:
        return ""
    if isinstance(content_block, list):
        return "".join(_extract_content_block_text(item, depth - 1) for item in content_block)

    for key in ("text", "content", "reasoning", "summary", "thinking"):
        value = _get_content_block_value(content_block, key)
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, (list, dict)):
            nested_text = _extract_content_block_text(value, depth - 1)
            if nested_text.strip():
                return nested_text
    return ""


def _normalize_content_block_arguments(
    raw_arguments: Any, parse_mode: ToolArgumentParseMode, response: Any
) -> Dict[str, Any]:
    """将 content block 内的工具参数规范化为字典。"""

    if raw_arguments is None:
        return {}
    if isinstance(raw_arguments, dict):
        return raw_arguments
    if isinstance(raw_arguments, str):
        normalized_arguments = raw_arguments.strip()
        if not normalized_arguments:
            return {}
        return _parse_tool_arguments(normalized_arguments, parse_mode, response)
    return {"value": raw_arguments}


def _extract_content_block_tool_call(
    content_block: Any,
    parse_mode: ToolArgumentParseMode,
    response: Any,
    *,
    source: str,
) -> ToolCall:
    """从 content block 中提取工具调用。"""

    function_info = _get_content_block_value(content_block, "function")
    if function_info is not None:
        call_name = _get_content_block_value(function_info, "name")
        raw_arguments = _get_content_block_value(function_info, "arguments")
    else:
        call_name = _get_content_block_value(content_block, "name") or _get_content_block_value(
            content_block, "func_name"
        )
        raw_arguments = (
            _get_content_block_value(content_block, "input")
            or _get_content_block_value(content_block, "arguments")
            or _get_content_block_value(content_block, "args")
        )

    if not isinstance(call_name, str) or not call_name.strip():
        raise RespParseException(response, "响应解析失败，content block 工具调用缺少 name 字段。")

    call_id = (
        _get_content_block_value(content_block, "id")
        or _get_content_block_value(content_block, "tool_call_id")
        or _get_content_block_value(content_block, "call_id")
        or _build_fallback_tool_call_id("content_block_tool_call")
    )
    return ToolCall(
        call_id=str(call_id),
        func_name=call_name.strip(),
        args=_normalize_content_block_arguments(raw_arguments, parse_mode, response),
        extra_content=_build_tool_call_extra_content(source),
    )


def _extract_content_blocks(
    message_content: Any,
    parse_mode: ToolArgumentParseMode,
    response: Any,
    truncation_reason: str | None = None,
) -> tuple[str | None, str | None, List[ToolCall] | None]:
    """解析同时包含 reasoning/text/tool_use 的 content block 响应。"""

    if not isinstance(message_content, list):
        return None, None, None

    reasoning_parts: List[str] = []
    content_parts: List[str] = []
    tool_calls: List[ToolCall] = []
    for content_block in message_content:
        block_type = str(_get_content_block_value(content_block, "type") or "").strip().lower()
        if block_type in {"reasoning", "reasoning_content", "thinking", "thought"}:
            block_text = _extract_content_block_text(content_block)
            if block_text.strip():
                reasoning_parts.append(block_text)
            continue

        if block_type in {"tool_use", "tool_call", "function_call"}:
            if truncation_reason:
                raise RespParseException(response, truncation_reason)
            tool_calls.append(
                _extract_content_block_tool_call(content_block, parse_mode, response, source=TOOL_CALL_SOURCE_RESPONSE)
            )
            continue

        if block_type in {"text", "output_text", "message"}:
            block_text = _extract_content_block_text(content_block)
            if block_text.strip():
                content_parts.append(block_text)

    tool_call_source = (
        TOOL_CALL_SOURCE_REASONING if reasoning_parts and not content_parts else TOOL_CALL_SOURCE_RESPONSE
    )
    tool_calls = [_set_tool_call_source(tool_call, tool_call_source) for tool_call in tool_calls]
    reasoning_content = "".join(reasoning_parts).strip() or None
    content = "".join(content_parts).strip() or None
    return reasoning_content, content, tool_calls or None


def _tool_truncation_reason(finish_reason: str | None) -> str | None:
    """只有明确正常结束的响应可以产生工具调用，缺失结束帧时保留诊断原因。"""
    if finish_reason in {"stop", "tool_calls", "function_call"}:
        return None
    return f"工具调用未完整结束，finish_reason={finish_reason!r}"


def _log_length_truncation(
    finish_reason: str | None,
    model_name: str | None,
    max_tokens: int | None,
    trace_context: RequestTraceContext | None,
) -> None:
    """记录因长度截断导致的告警日志。"""
    if finish_reason == "length":
        task_name = trace_context.task_name if trace_context else "未知"
        request_type = trace_context.request_type if trace_context else "未知"
        limit = str(max_tokens) if max_tokens is not None else "未指定（由服务商决定）"
        logger.info(
            f"模型{model_name or ''}因为达到最大输出 token 限制（max_tokens={limit}，"
            f"任务={task_name}，请求类型={request_type}），可能仅输出部分内容，可视情况调整"
        )


def _build_portable_api_response(
    *,
    content: str | None,
    reasoning_content: str | None,
    tool_calls: List[ToolCall] | None,
    logical_turn_id: str,
    raw_data: Any,
    reasoning_replay: ProviderReplayFragment | None = None,
    truncation_reason: str | None = None,
) -> APIResponse:
    """将 Chat Completions 的复合输出冻结为通用 Context Items。"""

    context_tool_calls = [
        ContextToolCall.create(
            call_id=tool_call.call_id,
            func_name=tool_call.func_name,
            args=tool_call.args,
            extra_content=tool_call.extra_content,
        )
        for tool_call in (tool_calls or [])
    ]
    output_items = build_portable_output_items(
        content=content,
        reasoning=reasoning_content,
        tool_calls=context_tool_calls,
        logical_turn_id=logical_turn_id,
    )
    if reasoning_replay is not None:
        if output_items and isinstance(output_items[0], ReasoningItem):
            output_items = (replace(output_items[0], replay=reasoning_replay), *output_items[1:])
        else:
            # 禁止展示推理时，仍为同一 Provider 保留仅用于协议回放的内容。
            opaque_reasoning = ReasoningItem(
                meta=ContextItemMeta.create(logical_turn_id=logical_turn_id),
                replay=reasoning_replay,
            )
            output_items = (opaque_reasoning, *output_items)
    return APIResponse(output_items=output_items, raw_data=raw_data, truncation_reason=truncation_reason)


def _build_reasoning_replay(scope: ProviderScope | None, native_reasoning: str | None) -> ProviderReplayFragment | None:
    """记录原样的 Provider 推理字段，供同一范围内后续请求回放。"""

    if scope is None or native_reasoning is None:
        return None
    return ProviderReplayFragment.from_payload(scope, {"reasoning_content": native_reasoning})


def _coerce_openai_argument(value: Any) -> Any | Omit:
    """将可选参数转换为 OpenAI SDK 期望的值。

    Args:
        value: 原始参数值。

    Returns:
        Any | Omit: `None` 会被转换为 `omit`，其余值原样返回。
    """
    if value is None:
        return omit
    return value


def _snapshot_openai_argument(value: Any | Omit) -> Any | None:
    """将 OpenAI SDK 参数转换为适合写入快照的普通值。"""
    if value is omit:
        return None
    return value


def _prepare_embedding_extra_body(extra_body: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """准备嵌入请求的 extra_body，不把 encoding_format 作为 SDK 顶层参数。

    未配置时默认发送 float。显式要求省略时，SDK 侧使用 omit 让该字段离开 HTTP body，
    快照侧删除该字段，避免失败快照无法 JSON 序列化。
    """

    snapshot_extra_body = dict(extra_body)
    sdk_extra_body = dict(extra_body)
    if "encoding_format" not in sdk_extra_body:
        sdk_extra_body["encoding_format"] = "float"
        snapshot_extra_body["encoding_format"] = "float"
        return sdk_extra_body, snapshot_extra_body

    raw_format = sdk_extra_body.get("encoding_format")
    if raw_format in {None, "", "omit"}:
        sdk_extra_body["encoding_format"] = omit
        snapshot_extra_body.pop("encoding_format", None)
    return sdk_extra_body, snapshot_extra_body


def _build_api_status_message(error: APIStatusError) -> str:
    """构建更适合记录和展示的状态错误信息。

    Args:
        error: OpenAI SDK 抛出的状态错误。

    Returns:
        str: 拼装后的错误信息。
    """
    message_parts: List[str] = []
    if getattr(error, "message", None):
        message_parts.append(str(error.message))
    response_text = getattr(getattr(error, "response", None), "text", None)
    if response_text:
        message_parts.append(str(response_text))
    if message_parts:
        return " | ".join(message_parts)
    return f"上游接口返回状态码 {error.status_code}"


def _is_max_tokens_unsupported_error(error: APIStatusError) -> bool:
    """判断该 400 错误是否为「max_tokens 不被支持、应改用 max_completion_tokens」。

    以错误原文匹配为主判据（OpenAI 的报错即 "Use 'max_completion_tokens' instead."）。
    错误正文可能落在 error.message，也可能仅落在 response.text（如经代理/网关，或 SDK
    未解析到标准 error 结构时），故复用 _build_api_status_message 同时覆盖两者。

    Args:
        error: OpenAI SDK 抛出的状态错误。

    Returns:
        bool: 命中该特征返回 True。
    """
    if error.status_code != 400:
        return False
    return "max_completion_tokens" in _build_api_status_message(error).lower()


@dataclass(slots=True)
class _StreamedToolCallState:
    """流式工具调用累积状态。"""

    index: int
    call_id: str = ""
    function_name: str = ""
    arguments_buffer: io.StringIO = field(default_factory=io.StringIO)

    def append_arguments(self, arguments_chunk: str) -> None:
        """追加一段工具调用参数字符串。

        Args:
            arguments_chunk: 参数增量片段。
        """
        self.arguments_buffer.write(arguments_chunk)

    def close(self) -> None:
        """关闭内部缓存。"""
        if not self.arguments_buffer.closed:
            self.arguments_buffer.close()


class _OpenAIStreamAccumulator:
    """OpenAI 兼容流式响应累积器。"""

    def __init__(
        self,
        reasoning_parse_mode: ReasoningParseMode,
        tool_argument_parse_mode: ToolArgumentParseMode,
        reasoning_key: str | Tuple[str, ...],
        logical_turn_id: str,
        reasoning_scope: ProviderScope | None = None,
    ) -> None:
        """初始化累积器。

        Args:
            reasoning_parse_mode: 推理内容解析模式。
            tool_argument_parse_mode: 工具参数解析模式。
            reasoning_key: 允许读取的原生推理字段名或候选元组。
            reasoning_scope: 允许回放原生推理的 Provider 范围。
        """
        self.reasoning_parse_mode = reasoning_parse_mode
        self.tool_argument_parse_mode = tool_argument_parse_mode
        self.reasoning_key = reasoning_key
        self.logical_turn_id = logical_turn_id
        self.reasoning_scope = reasoning_scope
        self.reasoning_buffer = io.StringIO()
        self.content_buffer = io.StringIO()
        self.tool_call_states: Dict[int, _StreamedToolCallState] = {}
        self.finish_reason: str | None = None
        self.model_name: str | None = None
        self._using_native_reasoning = False

    def capture_event_metadata(self, event: ChatCompletionChunk) -> None:
        """捕获事件中的完成原因和模型名。

        Args:
            event: 当前流式事件。
        """
        if getattr(event, "model", None) and not self.model_name:
            self.model_name = event.model
        if getattr(event, "choices", None):
            finish_reason = getattr(event.choices[0], "finish_reason", None)
            if finish_reason:
                self.finish_reason = finish_reason

    def process_delta(self, delta: ChoiceDelta) -> None:
        """处理一个增量块。

        Args:
            delta: 当前增量对象。
        """
        self._process_reasoning_delta(delta)
        self._process_tool_call_delta(delta)

    def _process_reasoning_delta(self, delta: ChoiceDelta) -> None:
        """处理推理内容与正式内容。

        Args:
            delta: 当前增量对象。
        """
        native_reasoning = _extract_reasoning_content(delta, self.reasoning_key)
        if native_reasoning is not None:
            self._using_native_reasoning = True
            if self.reasoning_parse_mode != ReasoningParseMode.NONE or self.reasoning_scope is not None:
                self.reasoning_buffer.write(native_reasoning)

        content_chunk = getattr(delta, "content", None)
        if isinstance(content_chunk, list):
            for block in content_chunk:
                block_type = str(_get_content_block_value(block, "type") or "").strip().lower()
                if block_type in {"reasoning", "reasoning_content", "thinking", "thought"}:
                    block_text = _extract_content_block_text(block)
                    if block_text.strip():
                        self._using_native_reasoning = True
                        if self.reasoning_parse_mode != ReasoningParseMode.NONE or self.reasoning_scope is not None:
                            self.reasoning_buffer.write(block_text)
                    continue
                if block_type in {"text", "output_text", "message"} or (
                    not block_type and _get_content_block_value(block, "text") is not None
                ):
                    block_text = _extract_content_block_text(block)
                    if block_text.strip():
                        self.content_buffer.write(block_text)
            return

        if not isinstance(content_chunk, str) or content_chunk == "":
            return

        if self.reasoning_parse_mode == ReasoningParseMode.NONE:
            self.content_buffer.write(content_chunk)
            return

        if self.reasoning_parse_mode == ReasoningParseMode.NATIVE:
            self.content_buffer.write(content_chunk)
            return

        self.content_buffer.write(content_chunk)

    def _process_tool_call_delta(self, delta: ChoiceDelta) -> None:
        """处理工具调用增量。

        Args:
            delta: 当前增量对象。
        """
        tool_call_deltas = getattr(delta, "tool_calls", None) or []
        for tool_call_delta in tool_call_deltas:
            state = self.tool_call_states.setdefault(
                tool_call_delta.index, _StreamedToolCallState(index=tool_call_delta.index)
            )
            if tool_call_delta.id:
                state.call_id = tool_call_delta.id
            function = tool_call_delta.function
            if function is not None and function.name:
                state.function_name = function.name
            if function is not None and function.arguments:
                state.append_arguments(function.arguments)

    def build_response(self) -> APIResponse:
        """构建最终 APIResponse 对象。

        Returns:
            APIResponse: 累积完成的响应对象。

        Raises:
            EmptyResponseException: 当响应中既无正文、推理内容也无工具调用时抛出。
            RespParseException: 当工具调用结构不完整时抛出。
        """
        content = self.content_buffer.getvalue().strip()
        native_reasoning = self.reasoning_buffer.getvalue()
        reasoning_content = native_reasoning.strip() if self.reasoning_parse_mode != ReasoningParseMode.NONE else ""
        if not self._using_native_reasoning and self.reasoning_parse_mode != ReasoningParseMode.NONE and content:
            parsed_reasoning_content, parsed_content = _extract_reasoning_and_content(
                content=content,
                parse_mode=self.reasoning_parse_mode,
            )
            if parsed_reasoning_content:
                reasoning_content = parsed_reasoning_content
            content = parsed_content or ""
        tool_calls: List[ToolCall] = []
        truncation_reason = _tool_truncation_reason(self.finish_reason)
        if self.tool_call_states:
            if truncation_reason:
                raise RespParseException(self.snapshot_interrupted_output(), truncation_reason)
            for index in sorted(self.tool_call_states):
                state = self.tool_call_states[index]
                if not state.function_name:
                    raise RespParseException(None, f"响应解析失败，工具调用 {index} 缺少函数名。")
                raw_arguments = state.arguments_buffer.getvalue().strip()
                arguments = (
                    _parse_tool_arguments(raw_arguments, self.tool_argument_parse_mode, None) if raw_arguments else None
                )
                call_id = state.call_id or _build_fallback_tool_call_id(f"tool_call_{index}")
                source = TOOL_CALL_SOURCE_REASONING if reasoning_content else TOOL_CALL_SOURCE_RESPONSE
                tool_calls.append(
                    ToolCall(
                        call_id=call_id,
                        func_name=state.function_name,
                        args=arguments,
                        extra_content=_build_tool_call_extra_content(source),
                    )
                )

        raw_data = {"model": self.model_name} if self.model_name else None
        if not content and not reasoning_content and not tool_calls:
            raise EmptyResponseException(raw_data)
        return _build_portable_api_response(
            content=content,
            reasoning_content=reasoning_content,
            tool_calls=tool_calls or None,
            logical_turn_id=self.logical_turn_id,
            raw_data=raw_data,
            truncation_reason=truncation_reason,
            reasoning_replay=_build_reasoning_replay(
                self.reasoning_scope, native_reasoning if self._using_native_reasoning else None
            ),
        )

    def close(self) -> None:
        """关闭内部缓冲区。"""
        if not self.reasoning_buffer.closed:
            self.reasoning_buffer.close()
        if not self.content_buffer.closed:
            self.content_buffer.close()
        for state in self.tool_call_states.values():
            state.close()

    def snapshot_interrupted_output(self) -> InterruptedStreamOutput:
        """提取原始片段，避免用完整响应解析器解析半截工具参数。"""

        return InterruptedStreamOutput(
            reasoning=self.reasoning_buffer.getvalue() if self.reasoning_parse_mode != ReasoningParseMode.NONE else "",
            content=self.content_buffer.getvalue(),
            tool_calls=[
                {"name": state.function_name or "尚未收到名称", "arguments": state.arguments_buffer.getvalue()}
                for _, state in sorted(self.tool_call_states.items())
            ],
            model_name=self.model_name or "",
        )


async def _default_stream_response_handler(
    resp_stream: AsyncStream[ChatCompletionChunk],
    interrupt_flag: asyncio.Event | None,
    *,
    reasoning_parse_mode: ReasoningParseMode,
    tool_argument_parse_mode: ToolArgumentParseMode,
    reasoning_key: str | Tuple[str, ...],
    logical_turn_id: str,
    max_tokens: int | None,
    trace_context: RequestTraceContext | None,
    reasoning_scope: ProviderScope | None = None,
) -> Tuple[APIResponse, UsageTuple | None]:
    """处理 OpenAI 兼容流式响应。

    Args:
        resp_stream: OpenAI SDK 返回的流式响应对象。
        interrupt_flag: 外部中断标记。
        reasoning_parse_mode: 推理内容解析模式。
        tool_argument_parse_mode: 工具参数解析模式。
        reasoning_key: 允许读取的原生推理字段名。
        reasoning_scope: 允许回放原生推理的 Provider 范围。

    Returns:
        Tuple[APIResponse, UsageTuple | None]: 解析后的响应与 usage 统计。
    """
    accumulator = _OpenAIStreamAccumulator(
        reasoning_parse_mode=reasoning_parse_mode,
        tool_argument_parse_mode=tool_argument_parse_mode,
        reasoning_key=reasoning_key,
        logical_turn_id=logical_turn_id,
        reasoning_scope=reasoning_scope,
    )
    usage_record: UsageTuple | None = None

    try:
        async for event in resp_stream:
            if interrupt_flag and interrupt_flag.is_set():
                raise ReqAbortException("请求被外部信号中断")

            accumulator.capture_event_metadata(event)
            event_usage = _extract_usage_record(getattr(event, "usage", None))
            if event_usage is not None:
                usage_record = event_usage
                if trace_context is not None:
                    trace_context.record_attempt_usage(usage_record)

            if not getattr(event, "choices", None):
                continue

            accumulator.process_delta(event.choices[0].delta)

        response = accumulator.build_response()
        model_name = None
        if isinstance(response.raw_data, dict):
            model_name = response.raw_data.get("model")
        _log_length_truncation(accumulator.finish_reason, model_name, max_tokens, trace_context)
        return response, usage_record
    except (asyncio.CancelledError, ReqAbortException) as exc:
        if interrupt_flag is not None and interrupt_flag.is_set():
            raise ReqAbortException(
                "请求被外部信号中断", partial_output=accumulator.snapshot_interrupted_output()
            ) from exc
        raise
    finally:
        accumulator.close()


def _default_normal_response_parser(
    resp: ChatCompletion,
    *,
    reasoning_parse_mode: ReasoningParseMode,
    tool_argument_parse_mode: ToolArgumentParseMode,
    reasoning_key: str | Tuple[str, ...],
    logical_turn_id: str,
    max_tokens: int | None,
    trace_context: RequestTraceContext | None,
    reasoning_scope: ProviderScope | None = None,
) -> Tuple[APIResponse, UsageTuple | None]:
    """解析 OpenAI 兼容的非流式响应。

    Args:
        resp: OpenAI SDK 返回的聊天补全响应。
        reasoning_parse_mode: 推理内容解析模式。
        tool_argument_parse_mode: 工具参数解析模式。
        reasoning_key: 允许读取的原生推理字段名。
        reasoning_scope: 允许回放原生推理的 Provider 范围。

    Returns:
        Tuple[APIResponse, UsageTuple | None]: 解析后的响应与 usage 统计。

    Raises:
        EmptyResponseException: 当 choices 为空，或响应中既无正文、推理内容也无工具调用时抛出。
    """
    usage_record = _extract_usage_record(getattr(resp, "usage", None))
    if trace_context is not None and usage_record is not None:
        trace_context.record_attempt_usage(usage_record)
    choices = getattr(resp, "choices", None)
    if not choices:
        raise EmptyResponseException(resp, "响应解析失败，choices 为空或缺失")

    message_part = choices[0].message
    native_reasoning = _extract_reasoning_content(message_part, reasoning_key)
    raw_message_content = message_part.content
    finish_reason = getattr(choices[0], "finish_reason", None)
    truncation_reason = _tool_truncation_reason(finish_reason)
    tool_calls = getattr(message_part, "tool_calls", None) or []
    if truncation_reason and tool_calls:
        raise RespParseException(resp, truncation_reason)
    message_content = raw_message_content if isinstance(raw_message_content, str) else None
    content_block_reasoning, content_block_content, content_block_tool_calls = _extract_content_blocks(
        raw_message_content,
        tool_argument_parse_mode,
        resp,
        truncation_reason,
    )

    if native_reasoning is not None and reasoning_parse_mode != ReasoningParseMode.NONE:
        reasoning_content = native_reasoning
        content = message_content or content_block_content
    elif isinstance(message_content, str) and message_content:
        reasoning_content, content = _extract_reasoning_and_content(
            content=message_content,
            parse_mode=reasoning_parse_mode,
        )
    else:
        reasoning_content = None if reasoning_parse_mode == ReasoningParseMode.NONE else content_block_reasoning
        content = content_block_content

    parsed_tool_calls: List[ToolCall] = []
    if tool_calls:
        for tool_call in tool_calls:
            if tool_call.type != "function":
                raise RespParseException(resp, f"响应解析失败，暂不支持工具调用类型 {tool_call.type}。")
            raw_arguments = tool_call.function.arguments or ""
            arguments = _parse_tool_arguments(raw_arguments, tool_argument_parse_mode, resp)
            parsed_tool_calls.append(
                ToolCall(
                    call_id=tool_call.id,
                    func_name=tool_call.function.name,
                    args=arguments,
                    extra_content=_build_tool_call_extra_content(
                        TOOL_CALL_SOURCE_REASONING if reasoning_content else TOOL_CALL_SOURCE_RESPONSE
                    ),
                )
            )
    elif content_block_tool_calls:
        parsed_tool_calls = content_block_tool_calls

    _log_length_truncation(finish_reason, getattr(resp, "model", None), max_tokens, trace_context)
    if not content and not reasoning_content and not parsed_tool_calls:
        raise EmptyResponseException(resp)
    return (
        _build_portable_api_response(
            content=content,
            reasoning_content=reasoning_content,
            tool_calls=parsed_tool_calls or None,
            logical_turn_id=logical_turn_id,
            raw_data=resp,
            truncation_reason=truncation_reason,
            reasoning_replay=_build_reasoning_replay(reasoning_scope, native_reasoning),
        ),
        usage_record,
    )


class OpenaiClient(AdapterClient[AsyncStream[ChatCompletionChunk], ChatCompletion]):
    """OpenAI 兼容客户端。"""

    client: AsyncOpenAI
    reasoning_parse_mode: ReasoningParseMode
    chat_dialect: OpenAIChatDialectSpec
    reasoning_keys: Tuple[str, ...]
    reasoning_key: str
    tool_argument_parse_mode: ToolArgumentParseMode

    def __init__(self, api_provider: APIProvider) -> None:
        """初始化 OpenAI 兼容客户端。

        Args:
            api_provider: API 提供商配置。
        """
        super().__init__(api_provider)
        client_config = build_openai_compatible_client_config(api_provider)
        self.reasoning_parse_mode = _normalize_reasoning_parse_mode(api_provider.reasoning_parse_mode)
        self.chat_dialect = resolve_openai_chat_dialect(client_config.base_url)
        self.reasoning_keys = self.chat_dialect.reasoning_keys
        self.reasoning_key = self.reasoning_keys[0]
        self.tool_argument_parse_mode = _normalize_tool_argument_parse_mode(api_provider.tool_argument_parse_mode)
        default_headers = _canonicalize_authorization_header(client_config.default_headers)
        # api_key 为空表示鉴权不交给 SDK（none/header/query 或自定义 Bearer 前缀）；
        # 此时若没有自定义 Authorization 头覆盖占位密钥，每次请求都要显式省略它
        self._omit_sdk_authorization = not client_config.api_key and _AUTHORIZATION_HEADER not in default_headers
        self.client = AsyncOpenAI(
            http_client=DefaultAsyncHttpxClient(verify=get_shared_ssl_context()),
            api_key=client_config.api_key or _SDK_AUTH_PLACEHOLDER_API_KEY,
            organization=api_provider.organization,
            project=api_provider.project,
            base_url=client_config.base_url,
            timeout=api_provider.timeout,
            # 重试统一由 LLMOrchestrator 外层循环按 api_provider.max_retry 负责（计数、日志、retry_interval）；
            # SDK 内部再重试会与外层嵌套，使超时请求被重复发送并重复计费输出 token（#1769）
            max_retries=0,
            default_headers=default_headers or None,
            default_query=client_config.default_query or None,
        )

    def prepare_sync_resources(self) -> None:
        """在客户端初始化阶段加载 SDK 资源，避免首次请求在事件循环中同步导入。"""
        # SDK 将这些资源定义为 cached_property；这里只构造资源，不发起请求。
        _ = self.client.chat.completions, self.client.embeddings, self.client.audio.transcriptions, self.client.responses

    async def aclose(self) -> None:
        """关闭复用的 HTTP 客户端。"""
        await self.client.close()

    def _save_failed_response_snapshot(
        self,
        error: Exception,
        request: ResponseRequest,
        provider_request: Dict[str, Any],
    ) -> Any:
        """在工作线程内序列化失败快照，避免阻塞事件循环。"""
        return save_failed_request_snapshot(
            api_provider=self.api_provider,
            client_type="openai",
            error=error,
            internal_request=serialize_response_request_snapshot(request),
            model_info=request.model_info,
            operation="chat.completions.create",
            provider_request=provider_request,
            trace_context=request.trace_context,
        )

    def _build_request_headers(self, extra_headers: Dict[str, str]) -> Dict[str, str | Omit] | None:
        """构造单次请求的附加请求头。

        Args:
            extra_headers: 模型 `extra_params` 中声明的附加请求头。

        Returns:
            Dict[str, str | Omit] | None: 传给 SDK 的 `extra_headers`；鉴权不交给 SDK 时
            会显式省略占位密钥生成的 `Authorization` 头。
        """
        request_headers: Dict[str, str | Omit] = dict(_canonicalize_authorization_header(extra_headers))
        if self._omit_sdk_authorization:
            request_headers.setdefault(_AUTHORIZATION_HEADER, omit)
        return request_headers or None

    def _build_reasoning_scope(
        self,
        request: ResponseRequest,
        *,
        replay_enabled: bool | None = None,
    ) -> ProviderScope | None:
        """按方言预设或请求显式覆盖决定是否启用 Chat Completions 原生推理回放。"""

        if replay_enabled is None:
            chat_options, _ = resolve_chat_dialect_options(self.chat_dialect, request.extra_params)
            replay_enabled = chat_options.replay_reasoning_content
        if not replay_enabled:
            return None
        return ProviderScope(
            schema_version=PROVIDER_REPLAY_SCHEMA_VERSION,
            client_type="openai",
            provider_name=self.api_provider.name,
            endpoint_fingerprint=build_provider_endpoint_fingerprint("openai", str(self.client.base_url)),
            model_identifier=request.model_info.model_identifier,
        )

    def _build_default_stream_response_handler(
        self,
        request: ResponseRequest,
    ) -> ProviderStreamResponseHandler[AsyncStream[ChatCompletionChunk]]:
        """构建 OpenAI 默认流式响应处理器。

        Args:
            request: 统一响应请求对象。

        Returns:
            ProviderStreamResponseHandler[AsyncStream[ChatCompletionChunk]]: 默认流式处理器。
        """
        chat_options, _ = resolve_chat_dialect_options(self.chat_dialect, request.extra_params)
        reasoning_scope = self._build_reasoning_scope(
            request, replay_enabled=chat_options.replay_reasoning_content
        )

        async def default_stream_handler(
            resp_stream: AsyncStream[ChatCompletionChunk],
            flag: asyncio.Event | None,
        ) -> Tuple[APIResponse, UsageTuple | None]:
            """包装默认流式解析器。"""
            return await _default_stream_response_handler(
                resp_stream,
                flag,
                reasoning_parse_mode=self.reasoning_parse_mode,
                tool_argument_parse_mode=self.tool_argument_parse_mode,
                reasoning_key=chat_options.reasoning_keys,
                logical_turn_id=request.logical_turn_id,
                max_tokens=request.max_tokens,
                trace_context=request.trace_context,
                reasoning_scope=reasoning_scope,
            )

        return default_stream_handler

    def _build_default_response_parser(
        self,
        request: ResponseRequest,
    ) -> ProviderResponseParser[ChatCompletion]:
        """构建 OpenAI 默认非流式响应解析器。

        Args:
            request: 统一响应请求对象。

        Returns:
            ProviderResponseParser[ChatCompletion]: 默认非流式解析器。
        """
        chat_options, _ = resolve_chat_dialect_options(self.chat_dialect, request.extra_params)
        reasoning_scope = self._build_reasoning_scope(
            request, replay_enabled=chat_options.replay_reasoning_content
        )

        def default_response_parser(
            response: ChatCompletion,
        ) -> Tuple[APIResponse, UsageTuple | None]:
            """包装默认非流式解析器。"""
            return _default_normal_response_parser(
                response,
                reasoning_parse_mode=self.reasoning_parse_mode,
                tool_argument_parse_mode=self.tool_argument_parse_mode,
                reasoning_key=chat_options.reasoning_keys,
                logical_turn_id=request.logical_turn_id,
                max_tokens=request.max_tokens,
                trace_context=request.trace_context,
                reasoning_scope=reasoning_scope,
            )

        return default_response_parser

    async def _execute_response_request(
        self,
        request: ResponseRequest,
        stream_response_handler: ProviderStreamResponseHandler[AsyncStream[ChatCompletionChunk]],
        response_parser: ProviderResponseParser[ChatCompletion],
    ) -> Tuple[APIResponse, UsageTuple | None]:
        """执行 OpenAI 兼容的文本/多模态响应请求。

        Args:
            request: 统一响应请求对象。
            stream_response_handler: 流式响应处理器。
            response_parser: 非流式响应解析器。

        Returns:
            Tuple[APIResponse, UsageTuple | None]: 统一响应对象与可选使用量信息。
        """
        chat_options, sanitized_extra_params = resolve_chat_dialect_options(self.chat_dialect, request.extra_params)
        chat_extra_params = {
            key: value
            for key, value in sanitized_extra_params.items()
            if key not in IMAGE_EMBEDDING_ONLY_EXTRA_KEYS
            and key not in TEXT_EMBEDDING_ONLY_EXTRA_KEYS
            and key not in EMBEDDING_PROTOCOL_EXTRA_KEYS
            and key not in ASR_ONLY_EXTRA_KEYS
            and key not in TTS_ONLY_EXTRA_KEYS
        }
        snapshot_provider_request = {
            "base_url": self.api_provider.base_url,
            "endpoint": "/chat/completions",
            "method": "POST",
            "operation": "chat.completions.create",
            "organization": self.api_provider.organization,
            "project": self.api_provider.project,
            "request_kwargs": {},
        }
        model_info = request.model_info

        try:
            request_messages = (
                list(request.context_items)
                if request.tool_options
                else _sanitize_messages_for_toolless_request(request.context_items)
            )
            messages_payload = _convert_messages(
                request_messages,
                reasoning_scope=(
                    self._build_reasoning_scope(request, replay_enabled=chat_options.replay_reasoning_content)
                    if request.tool_options
                    else None
                ),
            )
            tools_payload: List[ChatCompletionToolParam] | None = (
                _convert_tool_options(request.tool_options) if request.tool_options else None
            )
            openai_response_format = _convert_response_format(request.response_format)
            request_overrides = split_openai_request_overrides(
                chat_extra_params,
                reserved_body_keys=CHAT_COMPLETIONS_RESERVED_EXTRA_BODY_KEYS,
            )
            tools_payload = cast(
                List[ChatCompletionToolParam] | None,
                merge_chat_extra_tools(
                    self.chat_dialect,
                    chat_options,
                    raw_extra_params=request.extra_params,
                    extra_body=request_overrides.extra_body,
                    tools_payload=tools_payload,
                ),
            )

            temperature_argument = (
                omit if "temperature" in request_overrides.extra_body else _coerce_openai_argument(request.temperature)
            )

            async def _dispatch(use_max_completion_tokens: bool) -> Tuple[APIResponse, UsageTuple | None]:
                """构造并发起一次 chat.completions 请求。

                Args:
                    use_max_completion_tokens: 为 True 时改用 max_completion_tokens 承载
                        最大输出 token 数，并省略原生 max_tokens（适配 gpt-5 系列等模型）。
                """
                # 每次用副本，避免重试两次之间相互污染 extra_body
                extra_body = dict(request_overrides.extra_body)
                if request.tool_choice is not None:
                    extra_body["tool_choice"] = request.tool_choice
                if use_max_completion_tokens:
                    # 清除经由 extra_params.body 嵌套传入、未被 reserved_body_keys 过滤的
                    # 遗留 max_tokens，否则重试仍会同时发送 max_tokens 导致再次 400。
                    extra_body.pop("max_tokens", None)
                    # 自动改用 max_completion_tokens：用户未显式给值时用任务级 max_tokens 填充
                    if "max_completion_tokens" not in extra_body and request.max_tokens is not None:
                        extra_body["max_completion_tokens"] = request.max_tokens
                    max_tokens_argument = omit
                else:
                    max_tokens_argument = (
                        omit
                        if "max_tokens" in extra_body or "max_completion_tokens" in extra_body
                        else _coerce_openai_argument(request.max_tokens)
                    )
                effective_max_tokens = extra_body.get(
                    "max_completion_tokens",
                    extra_body.get("max_tokens", None if max_tokens_argument is omit else max_tokens_argument),
                )
                snapshot_provider_request["request_kwargs"] = {
                    "extra_body": extra_body or None,
                    "extra_headers": request_overrides.extra_headers or None,
                    "extra_query": request_overrides.extra_query or None,
                    "max_tokens": _snapshot_openai_argument(max_tokens_argument),
                    "messages": messages_payload,
                    "model": model_info.model_identifier,
                    "response_format": _snapshot_openai_argument(openai_response_format),
                    "stream": bool(model_info.force_stream_mode),
                    "temperature": _snapshot_openai_argument(temperature_argument),
                    "tools": tools_payload,
                }

                if model_info.force_stream_mode:
                    active_stream_handler = (
                        stream_response_handler
                        if request.stream_response_handler is not None
                        else self._build_default_stream_response_handler(request.copy_with(max_tokens=effective_max_tokens))
                    )
                    stream_task: asyncio.Task[AsyncStream[ChatCompletionChunk]] = asyncio.create_task(
                        self.client.chat.completions.create(
                            model=model_info.model_identifier,
                            messages=messages_payload,
                            tools=tools_payload or omit,
                            temperature=temperature_argument,
                            max_tokens=max_tokens_argument,
                            stream=True,
                            response_format=openai_response_format,
                            extra_headers=self._build_request_headers(request_overrides.extra_headers),
                            extra_query=request_overrides.extra_query or None,
                            extra_body=extra_body or None,
                        )
                    )
                    raw_response = cast(
                        AsyncStream[ChatCompletionChunk],
                        await await_task_with_interrupt(stream_task, request.interrupt_flag),
                    )
                    try:
                        return await active_stream_handler(raw_response, request.interrupt_flag)
                    finally:
                        # 包括取消路径，及时关闭连接，不保留已失效的响应流。
                        await raw_response.close()

                active_response_parser = (
                    response_parser
                    if request.async_response_parser is not None
                    else self._build_default_response_parser(request.copy_with(max_tokens=effective_max_tokens))
                )
                completion_task: asyncio.Task[ChatCompletion] = asyncio.create_task(
                    self.client.chat.completions.create(
                        model=model_info.model_identifier,
                        messages=messages_payload,
                        tools=tools_payload or omit,
                        temperature=temperature_argument,
                        max_tokens=max_tokens_argument,
                        stream=False,
                        response_format=openai_response_format,
                        extra_headers=self._build_request_headers(request_overrides.extra_headers),
                        extra_query=request_overrides.extra_query or None,
                        extra_body=extra_body or None,
                    )
                )
                raw_response = cast(
                    ChatCompletion,
                    await await_task_with_interrupt(completion_task, request.interrupt_flag),
                )
                return active_response_parser(raw_response)

            # 已知仅支持 max_completion_tokens 的模型直接走对应分支；否则先按常规发送，
            # 命中「max_tokens 不被支持」的 400 错误时自动改用 max_completion_tokens 重试并记忆。
            cache_key = (self.api_provider.base_url or "", model_info.model_identifier)
            use_mct = cache_key in _MODELS_REQUIRING_MAX_COMPLETION_TOKENS
            # 仅当本次确实发送了原生 max_tokens（显式参数或 extra_body 嵌套传入）时，才把
            # 「max_tokens 不被支持」的 400 归因于该模型；否则可能把本就没发 max_tokens 的
            # 请求误记为「必须使用 max_completion_tokens」。
            sent_legacy_max_tokens = not use_mct and (
                "max_tokens" in request_overrides.extra_body
                or (request.max_tokens is not None and "max_completion_tokens" not in request_overrides.extra_body)
            )
            try:
                response_result = await _dispatch(use_mct)
            except APIStatusError as exc:
                if sent_legacy_max_tokens and _is_max_tokens_unsupported_error(exc):
                    _MODELS_REQUIRING_MAX_COMPLETION_TOKENS.add(cache_key)
                    logger.info(
                        f"模型 '{model_info.name}' 不支持 max_tokens，自动改用 max_completion_tokens 重试并记忆该模型。"
                    )
                    response_result = await _dispatch(True)
                else:
                    raise
            response, usage_record = response_result
            request_kwargs = snapshot_provider_request["request_kwargs"]
            response.wire_protocol = "chat_completions"
            response.request_wire_payload = {
                "extra_body": request_kwargs.get("extra_body"),
                "messages": request_kwargs.get("messages"),
                "response_format": request_kwargs.get("response_format"),
                "tools": request_kwargs.get("tools"),
            }
            return response, usage_record
        except (EmptyResponseException, RespParseException) as exc:
            snapshot_path = await asyncio.to_thread(
                self._save_failed_response_snapshot,
                exc,
                request,
                snapshot_provider_request,
            )
            attach_request_snapshot(exc, snapshot_path)
            raise
        except APIConnectionError as exc:
            snapshot_path = await asyncio.to_thread(
                self._save_failed_response_snapshot,
                exc,
                request,
                snapshot_provider_request,
            )
            wrapped_error = NetworkConnectionError(str(exc))
            attach_request_snapshot(wrapped_error, snapshot_path)
            raise wrapped_error from exc
        except APIStatusError as exc:
            snapshot_path = await asyncio.to_thread(
                self._save_failed_response_snapshot,
                exc,
                request,
                snapshot_provider_request,
            )
            wrapped_error = RespNotOkException(exc.status_code, _build_api_status_message(exc))
            attach_request_snapshot(wrapped_error, snapshot_path)
            raise wrapped_error from exc
        except ReqAbortException:
            raise
        except Exception as exc:
            if has_request_snapshot(exc):
                raise
            snapshot_path = await asyncio.to_thread(
                self._save_failed_response_snapshot,
                exc,
                request,
                snapshot_provider_request,
            )
            attach_request_snapshot(exc, snapshot_path)
            raise

    def _resolve_explicit_native_embedding_protocol(self, embedding_protocol: str) -> str:
        """把显式声明的 `embedding_protocol` 解析为已注册的原生协议名。"""

        if embedding_protocol in {"auto", "native"}:
            resolved = resolve_native_embedding_protocol(self.api_provider.base_url)
            if resolved is None:
                raise ValueError(
                    "当前 Provider 地址未匹配到内置原生多模态嵌入协议，请显式指定 embedding_protocol 或配置自定义模板"
                )
            return resolved
        return get_native_embedding_protocol(embedding_protocol).name

    async def get_image_embedding(self, request: ImageEmbeddingRequest) -> APIResponse:
        """调用图片嵌入协议。

        显式配置 `image_embedding_input` / `image_embedding_body` 时走 OpenAI 兼容模板协议；
        否则可按 `embedding_protocol` 或官方百炼/豆包/硅基流动地址自动匹配对应协议。
        """

        extra_params = {
            key: value
            for key, value in request.extra_params.items()
            if key not in TEXT_EMBEDDING_ONLY_EXTRA_KEYS
            and key not in ASR_ONLY_EXTRA_KEYS
            and key not in TTS_ONLY_EXTRA_KEYS
            and key not in CHAT_DIALECT_EXTRA_KEYS
            and key not in REPLYER_METADATA_EXTRA_KEYS
        }
        embedding_protocol = normalize_protocol_name(
            extra_params.pop("embedding_protocol", None),
            param_name="embedding_protocol",
        )
        if "image_embedding_input" in extra_params or "image_embedding_body" in extra_params:
            if embedding_protocol is not None and embedding_protocol != "openai":
                raise ValueError("image_embedding_input/image_embedding_body 不能与原生 embedding_protocol 同时配置")
            return await self._get_openai_compatible_image_embedding(request, extra_params)
        if embedding_protocol is not None and embedding_protocol != "openai":
            resolved_protocol = self._resolve_explicit_native_embedding_protocol(embedding_protocol)
            return await self._get_native_image_embedding(request, resolved_protocol, extra_params=extra_params)
        if embedding_protocol is None:
            native_protocol = resolve_native_embedding_protocol(self.api_provider.base_url)
            if native_protocol is not None:
                return await self._get_native_image_embedding(request, native_protocol, extra_params=extra_params)
        compatible_input = resolve_compatible_image_embedding_input(self.api_provider.base_url)
        if compatible_input is not None:
            extra_params["image_embedding_input"] = compatible_input
            response = await self._get_openai_compatible_image_embedding(request, extra_params)
            response.request_protocol_hash = build_compatible_image_embedding_fingerprint(
                compatible_input, request.extra_params
            )
            return response
        raise ValueError(
            "图片嵌入必须配置 Provider 对应的 embedding_protocol（如 dashscope、ark）"
            "或 image_embedding_input / image_embedding_body"
        )

    async def _get_openai_compatible_image_embedding(
        self,
        request: ImageEmbeddingRequest,
        extra_params: Dict[str, Any],
    ) -> APIResponse:
        """调用 OpenAI 兼容的图片嵌入扩展协议（模板由 extra_params 提供）。"""

        model_info = request.model_info
        validate_image_embedding_transport(self.api_provider.base_url)
        input_template = extra_params.pop("image_embedding_input", None)
        body_template = extra_params.pop("image_embedding_body", None)
        encoded = base64.b64encode(request.image_bytes).decode("ascii")
        replacements = {
            "base64": encoded,
            "data_uri": f"data:{request.mime_type};base64,{encoded}",
            "mime_type": request.mime_type,
        }
        image_input = render_payload_template(input_template, replacements)
        if body_template is not None:
            if not isinstance(body_template, dict):
                raise ValueError("image_embedding_body 必须是对象")
            rendered_body = render_payload_template(body_template, replacements)
            if "input" in rendered_body:
                image_input = rendered_body.pop("input")
            extra_params.update(rendered_body)
        if image_input is None:
            raise ValueError("图片嵌入请求模板缺少 input")
        request_overrides = split_openai_request_overrides(extra_params)
        sdk_extra_body, snapshot_extra_body = _prepare_embedding_extra_body(request_overrides.extra_body)
        provider_request = {
            "base_url": self.api_provider.base_url,
            "endpoint": "/embeddings",
            "method": "POST",
            "operation": "embeddings.create.image",
            "request_kwargs": {
                "extra_body": snapshot_extra_body,
                "extra_headers": request_overrides.extra_headers or None,
                "extra_query": request_overrides.extra_query or None,
                "image": {
                    "byte_size": len(request.image_bytes),
                    "mime_type": request.mime_type,
                },
                "model": model_info.model_identifier,
            },
        }
        try:
            raw_response = await self.client.embeddings.create(
                model=model_info.model_identifier,
                input=cast(Any, image_input),
                extra_headers=self._build_request_headers(request_overrides.extra_headers),
                extra_query=request_overrides.extra_query or None,
                extra_body=sdk_extra_body or None,
            )
        except APIConnectionError as exc:
            wrapped_error: Exception = NetworkConnectionError(str(exc))
        except APIStatusError as exc:
            wrapped_error = RespNotOkException(exc.status_code, _build_api_status_message(exc))
        except Exception as exc:
            wrapped_error = exc
        else:
            usage_record = _extract_usage_record(getattr(raw_response, "usage", None))
            if request.trace_context is not None and usage_record is not None:
                request.trace_context.record_attempt_usage(usage_record)
            if not raw_response.data:
                wrapped_error = RespParseException(raw_response, "图片嵌入响应缺少 embeddings 数据")
            else:
                response = APIResponse(embedding=raw_response.data[0].embedding, raw_data=raw_response)
                if usage_record is not None:
                    response.usage = UsageRecord.from_tuple(model_info, usage_record)
                return response

        snapshot_path = await asyncio.to_thread(
            save_failed_request_snapshot,
            api_provider=self.api_provider,
            client_type="openai",
            error=wrapped_error,
            internal_request=serialize_image_embedding_request_snapshot(request),
            model_info=model_info,
            operation="embeddings.create.image",
            provider_request=provider_request,
            trace_context=request.trace_context,
        )
        attach_request_snapshot(wrapped_error, snapshot_path)
        raise wrapped_error

    async def _get_native_image_embedding(
        self,
        request: ImageEmbeddingRequest,
        protocol: str,
        *,
        extra_params: Dict[str, Any] | None = None,
    ) -> APIResponse:
        """调用已注册的多模态图片嵌入原生协议。

        复用同一个 AsyncOpenAI 客户端向原生端点的完整 URL 发送请求：
        绝对地址由 SDK 原样使用，鉴权头、默认 headers/query、超时与连接池均不变，
        共享 `base_url` 不被修改，聊天与文本嵌入请求不受影响。
        """

        model_info = request.model_info
        validate_image_embedding_transport(self.api_provider.base_url)
        native_request = build_native_image_embedding_request(
            protocol,
            base_url=self.api_provider.base_url,
            model_identifier=model_info.model_identifier,
            image_bytes=request.image_bytes,
            mime_type=request.mime_type,
            extra_params=request.extra_params if extra_params is None else extra_params,
        )
        provider_request = {
            "base_url": self.api_provider.base_url,
            "endpoint": urlparse(native_request.endpoint_url).path,
            "method": "POST",
            "operation": f"{protocol}_image_embedding",
            "request_kwargs": {
                "extra_headers": native_request.extra_headers or None,
                "extra_query": native_request.extra_query or None,
                "image": {
                    "byte_size": len(request.image_bytes),
                    "mime_type": request.mime_type,
                },
                "model": model_info.model_identifier,
                # 写入快照前用占位符替换 Data URI，避免原图 Base64 落盘
                "payload": build_native_image_embedding_diagnostic_payload(native_request.payload),
            },
        }
        options: RequestOptions = {}
        request_headers = self._build_request_headers(native_request.extra_headers)
        if request_headers:
            options["headers"] = request_headers
        if native_request.extra_query:
            options["params"] = native_request.extra_query
        try:
            raw_response = await self.client.post(
                native_request.endpoint_url,
                cast_to=object,
                body=native_request.payload,
                options=options,
            )
        except APIConnectionError as exc:
            wrapped_error: Exception = NetworkConnectionError(str(exc))
        except APIStatusError as exc:
            wrapped_error = RespNotOkException(exc.status_code, _build_api_status_message(exc))
        else:
            try:
                parsed = parse_native_image_embedding_response(protocol, raw_response)
            except Exception as exc:
                wrapped_error = RespParseException(raw_response, f"图片嵌入响应解析失败: {exc}")
            else:
                response = APIResponse(
                    embedding=parsed.embedding,
                    raw_data=raw_response,
                    request_protocol_hash=build_native_image_embedding_fingerprint(
                        native_request,
                        model_info.model_identifier,
                    ),
                )
                if parsed.usage is not None:
                    response.usage = UsageRecord.from_tuple(model_info, parsed.usage)
                return response

        snapshot_path = await asyncio.to_thread(
            save_failed_request_snapshot,
            api_provider=self.api_provider,
            client_type="openai",
            error=wrapped_error,
            internal_request=serialize_image_embedding_request_snapshot(request),
            model_info=model_info,
            operation=provider_request["operation"],
            provider_request=provider_request,
            trace_context=request.trace_context,
        )
        attach_request_snapshot(wrapped_error, snapshot_path)
        raise wrapped_error

    async def _send_embedding_post(
        self,
        *,
        request: EmbeddingRequest,
        endpoint_or_url: str,
        body: Dict[str, Any],
        options: RequestOptions,
        operation: str,
        snapshot_provider_request: Dict[str, Any],
        parser: Callable[[Any], Tuple[List[float], UsageTuple | None]],
    ) -> Tuple[APIResponse, UsageTuple | None]:
        """发送原生或自定义文本嵌入 POST 请求并统一处理解析与失败快照。"""

        model_info = request.model_info
        raw_response: Any = None
        try:
            raw_response = await self.client.post(
                endpoint_or_url,
                cast_to=object,
                body=body,
                options=options,
            )
            embedding, usage_record = parser(raw_response)
        except APIConnectionError as exc:
            snapshot_path = await asyncio.to_thread(
                save_failed_request_snapshot,
                api_provider=self.api_provider,
                client_type="openai",
                error=exc,
                internal_request=serialize_embedding_request_snapshot(request),
                model_info=model_info,
                operation=operation,
                provider_request=snapshot_provider_request,
                trace_context=request.trace_context,
            )
            wrapped_error = NetworkConnectionError(str(exc))
            attach_request_snapshot(wrapped_error, snapshot_path)
            raise wrapped_error from exc
        except APIStatusError as exc:
            snapshot_path = await asyncio.to_thread(
                save_failed_request_snapshot,
                api_provider=self.api_provider,
                client_type="openai",
                error=exc,
                internal_request=serialize_embedding_request_snapshot(request),
                model_info=model_info,
                operation=operation,
                provider_request=snapshot_provider_request,
                trace_context=request.trace_context,
            )
            wrapped_error = RespNotOkException(exc.status_code, _build_api_status_message(exc))
            attach_request_snapshot(wrapped_error, snapshot_path)
            raise wrapped_error from exc
        except ValueError as exc:
            parse_error = RespParseException(raw_response, str(exc))
            snapshot_path = await asyncio.to_thread(
                save_failed_request_snapshot,
                api_provider=self.api_provider,
                client_type="openai",
                error=parse_error,
                internal_request=serialize_embedding_request_snapshot(request),
                model_info=model_info,
                operation=operation,
                provider_request=snapshot_provider_request,
                trace_context=request.trace_context,
            )
            attach_request_snapshot(parse_error, snapshot_path)
            raise parse_error from exc
        except Exception as exc:
            if has_request_snapshot(exc):
                raise
            snapshot_path = await asyncio.to_thread(
                save_failed_request_snapshot,
                api_provider=self.api_provider,
                client_type="openai",
                error=exc,
                internal_request=serialize_embedding_request_snapshot(request),
                model_info=model_info,
                operation=operation,
                provider_request=snapshot_provider_request,
                trace_context=request.trace_context,
            )
            attach_request_snapshot(exc, snapshot_path)
            raise

        return APIResponse(embedding=embedding, raw_data=raw_response), usage_record

    async def _execute_native_text_embedding_request(
        self,
        request: EmbeddingRequest,
        protocol: str,
        extra_params: Dict[str, Any],
    ) -> Tuple[APIResponse, UsageTuple | None]:
        """使用已注册的原生多模态嵌入协议执行文本嵌入请求。"""

        model_info = request.model_info
        native_request = build_native_text_embedding_request(
            protocol,
            base_url=self.api_provider.base_url,
            model_identifier=model_info.model_identifier,
            text=request.embedding_input,
            extra_params=extra_params,
        )
        operation = f"{native_request.protocol}_text_embedding"
        snapshot_provider_request = {
            "base_url": self.api_provider.base_url,
            "endpoint": urlparse(native_request.endpoint_url).path,
            "method": "POST",
            "operation": operation,
            "request_kwargs": {
                "extra_headers": native_request.extra_headers or None,
                "extra_query": native_request.extra_query or None,
                "input": request.embedding_input,
                "model": model_info.model_identifier,
                "payload": native_request.payload,
            },
        }
        options: RequestOptions = {}
        request_headers = self._build_request_headers(native_request.extra_headers)
        if request_headers:
            options["headers"] = request_headers
        if native_request.extra_query:
            options["params"] = native_request.extra_query

        def _parse_response(raw_response: Any) -> Tuple[List[float], UsageTuple | None]:
            parsed = parse_native_embedding_response(native_request.protocol, raw_response, media_label="文本")
            return parsed.embedding, parsed.usage

        return await self._send_embedding_post(
            request=request,
            endpoint_or_url=native_request.endpoint_url,
            body=native_request.payload,
            options=options,
            operation=operation,
            snapshot_provider_request=snapshot_provider_request,
            parser=_parse_response,
        )

    async def _execute_custom_embedding_request(
        self,
        request: EmbeddingRequest,
        *,
        extra_params: Dict[str, Any],
        raw_path: Any,
        input_template: Any,
        body_template: Any,
        response_path: Any,
    ) -> Tuple[APIResponse, UsageTuple | None]:
        """使用声明式 `embedding_path`/`embedding_input`/`embedding_body`/`embedding_response_path` 发送文本嵌入。"""

        model_info = request.model_info
        endpoint = (
            normalize_openai_relative_endpoint(raw_path, param_name="embedding_path")
            if raw_path is not None
            else "/embeddings"
        )
        normalized_response_path: str | None = None
        if response_path is not None:
            if not isinstance(response_path, str) or not response_path.strip():
                raise ValueError("embedding_response_path 必须是非空点分路径")
            normalized_response_path = response_path.strip()

        replacements = {"text": request.embedding_input}
        rendered_input: Any = (
            render_payload_template(input_template, replacements)
            if input_template is not None
            else request.embedding_input
        )
        merged_extra = dict(extra_params)
        if body_template is not None:
            if not isinstance(body_template, dict):
                raise ValueError("embedding_body 必须是对象")
            rendered_body = render_payload_template(body_template, replacements)
            if "input" in rendered_body:
                rendered_input = rendered_body.pop("input")
            merged_extra.update(rendered_body)

        request_overrides = split_openai_request_overrides(merged_extra)
        sdk_extra_body, snapshot_extra_body = _prepare_embedding_extra_body(request_overrides.extra_body)
        body: Dict[str, Any] = {
            "model": model_info.model_identifier,
            "input": rendered_input,
        }
        for key, value in sdk_extra_body.items():
            if value is omit or key in {"model", "input"}:
                continue
            body[key] = value

        operation = "embeddings.create.custom"
        snapshot_provider_request = {
            "base_url": self.api_provider.base_url,
            "endpoint": endpoint,
            "method": "POST",
            "operation": operation,
            "organization": self.api_provider.organization,
            "project": self.api_provider.project,
            "request_kwargs": {
                "extra_body": snapshot_extra_body,
                "extra_headers": request_overrides.extra_headers or None,
                "extra_query": request_overrides.extra_query or None,
                "input": rendered_input,
                "model": model_info.model_identifier,
            },
        }
        options: RequestOptions = {}
        request_headers = self._build_request_headers(request_overrides.extra_headers)
        if request_headers:
            options["headers"] = request_headers
        if request_overrides.extra_query:
            options["params"] = request_overrides.extra_query

        def _parse_response(raw_response: Any) -> Tuple[List[float], UsageTuple | None]:
            embedding = extract_embedding_from_mapping(
                raw_response,
                response_path=normalized_response_path,
                media_label="文本",
            )
            usage = extract_mapping_embedding_usage(
                raw_response.get("usage") if isinstance(raw_response, dict) else None
            )
            return embedding, usage

        return await self._send_embedding_post(
            request=request,
            endpoint_or_url=endpoint,
            body=body,
            options=options,
            operation=operation,
            snapshot_provider_request=snapshot_provider_request,
            parser=_parse_response,
        )

    async def _execute_embedding_request(
        self,
        request: EmbeddingRequest,
    ) -> Tuple[APIResponse, UsageTuple | None]:
        """执行文本嵌入请求（支持声明式模板、多模态原生协议与标准 `/embeddings`）。

        Args:
            request: 统一嵌入请求对象。

        Returns:
            Tuple[APIResponse, UsageTuple | None]: 统一响应对象与可选使用量信息。
        """
        model_info = request.model_info
        embedding_input = request.embedding_input
        extra_params = {
            key: value
            for key, value in request.extra_params.items()
            if key not in IMAGE_EMBEDDING_ONLY_EXTRA_KEYS
            and key not in ASR_ONLY_EXTRA_KEYS
            and key not in TTS_ONLY_EXTRA_KEYS
            and key not in CHAT_DIALECT_EXTRA_KEYS
            and key not in REPLYER_METADATA_EXTRA_KEYS
        }
        embedding_protocol = normalize_protocol_name(
            extra_params.pop("embedding_protocol", None),
            param_name="embedding_protocol",
        )
        raw_path = extra_params.pop("embedding_path", None)
        input_template = extra_params.pop("embedding_input", None)
        body_template = extra_params.pop("embedding_body", None)
        response_path = extra_params.pop("embedding_response_path", None)

        if any(value is not None for value in (raw_path, input_template, body_template, response_path)):
            if embedding_protocol is not None and embedding_protocol != "openai":
                raise ValueError(
                    "embedding_protocol 不能与自定义模板参数 "
                    "embedding_path/embedding_input/embedding_body/embedding_response_path 同时配置"
                )
            return await self._execute_custom_embedding_request(
                request,
                extra_params=extra_params,
                raw_path=raw_path,
                input_template=input_template,
                body_template=body_template,
                response_path=response_path,
            )

        native_protocol: str | None = None
        if embedding_protocol is not None:
            if embedding_protocol != "openai":
                native_protocol = self._resolve_explicit_native_embedding_protocol(embedding_protocol)
        elif model_info.model_type == "image_embedding":
            native_protocol = resolve_native_embedding_protocol(self.api_provider.base_url)

        if native_protocol is not None:
            return await self._execute_native_text_embedding_request(request, native_protocol, extra_params)

        snapshot_provider_request = {
            "base_url": self.api_provider.base_url,
            "endpoint": "/embeddings",
            "method": "POST",
            "operation": "embeddings.create",
            "organization": self.api_provider.organization,
            "project": self.api_provider.project,
            "request_kwargs": {},
        }

        try:
            request_overrides = split_openai_request_overrides(extra_params)
            sdk_extra_body, snapshot_extra_body = _prepare_embedding_extra_body(request_overrides.extra_body)
            snapshot_provider_request["request_kwargs"] = {
                "extra_body": snapshot_extra_body,
                "extra_headers": request_overrides.extra_headers or None,
                "extra_query": request_overrides.extra_query or None,
                "input": embedding_input,
                "model": model_info.model_identifier,
            }
            raw_response = await self.client.embeddings.create(
                model=model_info.model_identifier,
                input=embedding_input,
                extra_headers=self._build_request_headers(request_overrides.extra_headers),
                extra_query=request_overrides.extra_query or None,
                extra_body=sdk_extra_body or None,
            )
        except APIConnectionError as exc:
            snapshot_path = await asyncio.to_thread(
                save_failed_request_snapshot,
                api_provider=self.api_provider,
                client_type="openai",
                error=exc,
                internal_request=serialize_embedding_request_snapshot(request),
                model_info=model_info,
                operation="embeddings.create",
                provider_request=snapshot_provider_request,
                trace_context=request.trace_context,
            )
            wrapped_error = NetworkConnectionError(str(exc))
            attach_request_snapshot(wrapped_error, snapshot_path)
            raise wrapped_error from exc
        except APIStatusError as exc:
            snapshot_path = await asyncio.to_thread(
                save_failed_request_snapshot,
                api_provider=self.api_provider,
                client_type="openai",
                error=exc,
                internal_request=serialize_embedding_request_snapshot(request),
                model_info=model_info,
                operation="embeddings.create",
                provider_request=snapshot_provider_request,
                trace_context=request.trace_context,
            )
            wrapped_error = RespNotOkException(exc.status_code, _build_api_status_message(exc))
            attach_request_snapshot(wrapped_error, snapshot_path)
            raise wrapped_error from exc
        except Exception as exc:
            if has_request_snapshot(exc):
                raise
            snapshot_path = await asyncio.to_thread(
                save_failed_request_snapshot,
                api_provider=self.api_provider,
                client_type="openai",
                error=exc,
                internal_request=serialize_embedding_request_snapshot(request),
                model_info=model_info,
                operation="embeddings.create",
                provider_request=snapshot_provider_request,
                trace_context=request.trace_context,
            )
            attach_request_snapshot(exc, snapshot_path)
            raise

        usage_record = _extract_usage_record(getattr(raw_response, "usage", None))
        if request.trace_context is not None and usage_record is not None:
            request.trace_context.record_attempt_usage(usage_record)
        if not raw_response.data:
            exc = RespParseException(raw_response, "嵌入响应解析失败，缺少 embeddings 数据。")
            snapshot_path = await asyncio.to_thread(
                save_failed_request_snapshot,
                api_provider=self.api_provider,
                client_type="openai",
                error=exc,
                internal_request=serialize_embedding_request_snapshot(request),
                model_info=model_info,
                operation="embeddings.create",
                provider_request=snapshot_provider_request,
                trace_context=request.trace_context,
            )
            attach_request_snapshot(exc, snapshot_path)
            raise exc
        return APIResponse(embedding=raw_response.data[0].embedding), usage_record

    async def synthesize_speech(
        self,
        model: str,
        text: str,
        voice_id: str | None,
        *,
        extra_params: Mapping[str, Any] | None = None,
    ) -> SpeechAudio:
        """按注册预设或声明式 `extra_params` 合成整段正文。"""
        tts_request = build_openai_tts_request(
            base_url=self.api_provider.base_url,
            model=model,
            text=text,
            voice_id=voice_id,
            extra_params=extra_params,
        )
        speech_headers = self._build_request_headers(tts_request.extra_headers)
        options: RequestOptions = {}
        if speech_headers:
            options["headers"] = speech_headers
        if tts_request.extra_query:
            options["params"] = tts_request.extra_query
        response = await self.client.post(
            tts_request.endpoint,
            cast_to=Response,
            body=tts_request.body,
            options=options,
        )
        audio = response.content
        validate_tts_audio_response(model, audio, tts_request.media_type)
        return SpeechAudio(audio, tts_request.media_type)

    async def _execute_audio_transcription_request(
        self,
        request: AudioTranscriptionRequest,
    ) -> Tuple[APIResponse, UsageTuple | None]:
        """执行 OpenAI 兼容的音频转录请求。

        Args:
            request: 统一音频转录请求对象。

        Returns:
            Tuple[APIResponse, UsageTuple | None]: 统一响应对象与可选使用量信息。
        """
        model_info = request.model_info
        audio_base64 = request.audio_base64
        asr_spec = resolve_openai_asr_request(
            base_url=self.api_provider.base_url,
            model_type=model_info.model_type,
            model_identifier=model_info.model_identifier,
            extra_params=request.extra_params,
        )
        operation = asr_spec.operation
        snapshot_provider_request = {
            "base_url": self.api_provider.base_url,
            "endpoint": asr_spec.endpoint,
            "method": "POST",
            "operation": operation,
            "organization": self.api_provider.organization,
            "project": self.api_provider.project,
            "request_kwargs": {},
        }

        try:
            request_overrides = split_openai_request_overrides(asr_spec.remaining_extra_params)
            audio_bytes = await asyncio.to_thread(base64.b64decode, audio_base64)
            request_headers = self._build_request_headers(request_overrides.extra_headers)
            snapshot_kwargs: Dict[str, Any] = {
                "audio_base64": audio_base64,
                "extra_body": request_overrides.extra_body or None,
                "extra_headers": request_overrides.extra_headers or None,
                "extra_query": request_overrides.extra_query or None,
            }
            snapshot_provider_request["request_kwargs"] = snapshot_kwargs
            if asr_spec.prepare_audio is not None:
                audio_file: Any = await asyncio.to_thread(
                    asr_spec.prepare_audio, audio_bytes, model_info.model_type
                )
                file_name = audio_file[0]
            else:
                file_name = transcription_filename(audio_bytes) if model_info.model_type == "asr" else "audio.wav"
                audio_file = (file_name, audio_bytes)
            snapshot_kwargs["file_name"] = file_name
            if asr_spec.send_model:
                snapshot_kwargs["model"] = model_info.model_identifier

            if asr_spec.request_format == "chat_completions_input_audio":
                prepared_bytes = audio_file[1]
                audio_format = "mp3" if file_name.lower().endswith(".mp3") else "wav"
                mime_type = (
                    audio_file[2]
                    if len(audio_file) > 2 and isinstance(audio_file[2], str) and audio_file[2]
                    else f"audio/{audio_format}"
                )
                encoded_audio = await asyncio.to_thread(lambda: base64.b64encode(prepared_bytes).decode("ascii"))
                chat_body: Dict[str, Any] = dict(request_overrides.extra_body)
                if asr_spec.send_model:
                    chat_body["model"] = model_info.model_identifier
                chat_body["messages"] = [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_audio",
                                "input_audio": {
                                    "data": f"data:{mime_type};base64,{encoded_audio}",
                                    "format": audio_format,
                                },
                            }
                        ],
                    }
                ]
                chat_options: RequestOptions = {}
                if request_headers:
                    chat_options["headers"] = request_headers
                if request_overrides.extra_query:
                    chat_options["params"] = request_overrides.extra_query
                raw_response = await self.client.post(
                    asr_spec.endpoint,
                    cast_to=object,
                    body=chat_body,
                    options=chat_options,
                )
                transcription_text = _extract_chat_completion_transcription_text(raw_response)
            elif asr_spec.use_sdk_transcriptions:
                raw_response = await self.client.audio.transcriptions.create(
                    model=model_info.model_identifier,
                    file=audio_file,
                    extra_headers=request_headers,
                    extra_query=request_overrides.extra_query or None,
                    extra_body=request_overrides.extra_body or None,
                )
                transcription_text = raw_response if isinstance(raw_response, str) else raw_response.text
            else:
                form_body = dict(request_overrides.extra_body)
                if asr_spec.send_model:
                    form_body["model"] = model_info.model_identifier
                asr_options: RequestOptions = {
                    "headers": {**(request_headers or {}), "Content-Type": "multipart/form-data"},
                }
                if request_overrides.extra_query:
                    asr_options["params"] = request_overrides.extra_query
                raw_response = await self.client.post(
                    asr_spec.endpoint,
                    cast_to=object,
                    files={"file": audio_file},
                    body=form_body or None,
                    options=asr_options,
                )
                transcription_text = (
                    raw_response
                    if isinstance(raw_response, str)
                    else raw_response.get("text") if isinstance(raw_response, dict) else None
                )
            usage_record = _extract_transcription_usage(raw_response)
            if request.trace_context is not None and usage_record is not None:
                request.trace_context.record_attempt_usage(usage_record)
        except APIConnectionError as exc:
            snapshot_path = await asyncio.to_thread(
                save_failed_request_snapshot,
                api_provider=self.api_provider,
                client_type="openai",
                error=exc,
                internal_request=serialize_audio_request_snapshot(request),
                model_info=model_info,
                operation=operation,
                provider_request=snapshot_provider_request,
                trace_context=request.trace_context,
            )
            wrapped_error = NetworkConnectionError(str(exc))
            attach_request_snapshot(wrapped_error, snapshot_path)
            raise wrapped_error from exc
        except APIStatusError as exc:
            snapshot_path = await asyncio.to_thread(
                save_failed_request_snapshot,
                api_provider=self.api_provider,
                client_type="openai",
                error=exc,
                internal_request=serialize_audio_request_snapshot(request),
                model_info=model_info,
                operation=operation,
                provider_request=snapshot_provider_request,
                trace_context=request.trace_context,
            )
            wrapped_error = RespNotOkException(exc.status_code, _build_api_status_message(exc))
            attach_request_snapshot(wrapped_error, snapshot_path)
            raise wrapped_error from exc
        except Exception as exc:
            if has_request_snapshot(exc):
                raise
            snapshot_path = await asyncio.to_thread(
                save_failed_request_snapshot,
                api_provider=self.api_provider,
                client_type="openai",
                error=exc,
                internal_request=serialize_audio_request_snapshot(request),
                model_info=model_info,
                operation=operation,
                provider_request=snapshot_provider_request,
                trace_context=request.trace_context,
            )
            attach_request_snapshot(exc, snapshot_path)
            raise

        if not isinstance(transcription_text, str):
            exc = RespParseException(raw_response, "音频转写响应解析失败，缺少文本内容。")
            snapshot_path = await asyncio.to_thread(
                save_failed_request_snapshot,
                api_provider=self.api_provider,
                client_type="openai",
                error=exc,
                internal_request=serialize_audio_request_snapshot(request),
                model_info=model_info,
                operation=operation,
                provider_request=snapshot_provider_request,
                trace_context=request.trace_context,
            )
            attach_request_snapshot(exc, snapshot_path)
            raise exc
        return _build_portable_api_response(
            content=transcription_text,
            reasoning_content=None,
            tool_calls=None,
            logical_turn_id=uuid4().hex,
            raw_data=raw_response,
        ), usage_record

    def get_support_image_formats(self) -> List[str]:
        """获取支持的图片格式列表。

        Returns:
            List[str]: 当前客户端支持的图片格式列表。
        """
        return ["jpg", "jpeg", "png", "webp", "gif"]


client_registry.register_client_class("openai")(OpenaiClient)
