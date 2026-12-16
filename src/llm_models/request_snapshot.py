from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Mapping, Protocol, Sequence, Set, Tuple, cast

import base64
import binascii
import hashlib
import json
import os
import re
import threading
import time
import uuid

from src.common.paths import get_instance_root
from src.common.logger import get_logger
from src.common.operation_timing import log_operation, timed_operation
from src.config.model_configs import APIProvider, ModelInfo
from .request_privacy import request_snapshots_suppressed
from src.llm_models.model_client.base_client import (
    APIResponse,
    AudioTranscriptionRequest,
    ClientRequest,
    EmbeddingRequest,
    ImageEmbeddingRequest,
    GenerationAttempt,
    RequestTraceContext,
    ResponseRequest,
)
from src.llm_models.generation_diagnostics import sanitize_diagnostic_url, sanitize_generation_diagnostic
from src.llm_models.payload_content.context_item import (
    CONTEXT_ITEM_SCHEMA_VERSION,
    ContextItem,
    ContextItemBuilder,
    ContextItemMeta,
    ContextToolCall,
    FunctionCallItem,
    ProviderOpaqueItem,
    ReasoningItem,
    ReasoningRepresentation,
    RoleType,
)
from src.llm_models.payload_content.context_snapshot import (
    deserialize_context_item_snapshot,
    serialize_context_item_snapshot,
    serialize_context_items_snapshot,
)
from src.llm_models.payload_content.resp_format import JsonSchema, RespFormat, RespFormatType
from src.llm_models.payload_content.tool_option import ToolCall, ToolOption, normalize_tool_options

PROJECT_ROOT = get_instance_root()
LLM_REQUEST_LOG_DIR = PROJECT_ROOT / "logs" / "maisaka_prompt" / "llm_error"
LLM_REQUEST_AUDIO_DIR = PROJECT_ROOT / "data" / "prompt_audio"
REPLAY_SCRIPT_RELATIVE_PATH = Path("scripts") / "replay_llm_request.py"
REPLAY_SCRIPT_PATH = PROJECT_ROOT / REPLAY_SCRIPT_RELATIVE_PATH
FILENAME_SAFE_PATTERN = re.compile(r"[^A-Za-z0-9._-]+")
_CACHE_AUDIO_NAME_PATTERN = re.compile(r"[0-9a-f]{64}\.[A-Za-z0-9._-]+")
_AUDIO_PATH_NAME_PATTERN = re.compile(r"prompt_audio(?:[/\\]|%2[fF]|%5[cC])+([0-9a-f]{64}\.[A-Za-z0-9._-]+)")
SNAPSHOT_VERSION = 6
DEFAULT_LLM_REQUEST_SNAPSHOT_LIMIT = 128

logger = get_logger("llm_request_snapshot")

PROMPT_PREVIEW_STORAGE_LOCK = threading.RLock()
_storage_operation = ""


@dataclass(frozen=True, slots=True)
class SnapshotHooks:
    """外部显示与存储层注入给请求快照模块的回调集合。"""

    resolve_session_dir_name: Callable[[str], str]
    collect_image_assets: Callable[[], AbstractContextManager[Dict[Path, bytes]]]
    sanitize_context_items: Callable[..., list[dict[str, Any]]]
    sanitize_context_item_snapshot: Callable[..., dict[str, Any]]
    write_record_file: Callable[[Path, str, Dict[Path, bytes]], None]
    append_record_event: Callable[[Path, str, Dict[Path, bytes]], None]
    delete_record_files: Callable[[Sequence[Path]], None]


_snapshot_hooks_lock = threading.Lock()
_registered_snapshot_hooks: SnapshotHooks | None = None


def register_snapshot_hooks(hooks: SnapshotHooks | None) -> None:
    """注册或重置快照持久化与脱敏回调；传入 None 时恢复默认适配。"""
    global _registered_snapshot_hooks
    with _snapshot_hooks_lock:
        _registered_snapshot_hooks = hooks


@contextmanager
def use_snapshot_hooks(hooks: SnapshotHooks | None) -> Iterator[None]:
    """在作用域内临时替换快照回调，退出时恢复先前配置。"""
    global _registered_snapshot_hooks
    with _snapshot_hooks_lock:
        previous = _registered_snapshot_hooks
        _registered_snapshot_hooks = hooks
    try:
        yield
    finally:
        with _snapshot_hooks_lock:
            _registered_snapshot_hooks = previous


def _build_default_maisaka_snapshot_hooks() -> SnapshotHooks:
    """延迟绑定默认 Maisaka 显示/存储层实现，避免模块导入期形成双向依赖环。"""
    from src.maisaka.display.preview_path_utils import build_preview_chat_dir_name
    from src.maisaka.display.prompt_cli_renderer import PromptCLIVisualizer
    from src.maisaka.display.prompt_preview_logger import PromptPreviewLogger

    def _delete_record_files(file_paths: Sequence[Path]) -> None:
        existing_paths = [path for path in file_paths if path.exists() or path.is_symlink()]
        if not existing_paths:
            return
        with timed_prompt_preview_storage_lock("snapshot.batch_delete"):
            PromptPreviewLogger._ensure_image_index()
            for file_path in existing_paths:
                file_path.unlink(missing_ok=True)
            PromptPreviewLogger._release_record_indexes(existing_paths)
            PromptPreviewLogger._persist_image_index(force=True)

    return SnapshotHooks(
        resolve_session_dir_name=build_preview_chat_dir_name,
        collect_image_assets=PromptPreviewLogger.collect_image_assets,
        sanitize_context_items=PromptCLIVisualizer.build_structured_context_item_payload,
        sanitize_context_item_snapshot=PromptCLIVisualizer.sanitize_structured_context_item_snapshot,
        write_record_file=PromptPreviewLogger.write_record_file,
        append_record_event=PromptPreviewLogger.append_record_event,
        delete_record_files=_delete_record_files,
    )


def _get_snapshot_hooks() -> SnapshotHooks:
    with _snapshot_hooks_lock:
        registered = _registered_snapshot_hooks
    if registered is not None:
        return registered
    return _build_default_maisaka_snapshot_hooks()


@contextmanager
def timed_prompt_preview_storage_lock(operation: str, *, quiet: bool = False) -> Iterator[None]:
    """记录共享存储锁等待与持有时间，避免 llm_models 反向依赖 maisaka.display。"""
    global _storage_operation

    started_at = time.perf_counter()
    thread_name = threading.current_thread().name
    previous_operation = _storage_operation
    waiting_owner = previous_operation or "空闲"
    if not quiet:
        logger.debug(f"存储锁等待开始: operation={operation} thread={thread_name} owner={waiting_owner}")
    with PROMPT_PREVIEW_STORAGE_LOCK:
        acquired_at = time.perf_counter()
        wait_seconds = acquired_at - started_at
        # 获取锁后再读取，兼容同线程 RLock 的嵌套调用。
        previous_operation = _storage_operation
        _storage_operation = f"{operation} thread={thread_name}"
        log = logger.warning if wait_seconds >= 0.5 else logger.debug
        if not quiet or wait_seconds >= 0.5:
            log(
                f"存储锁已获取: operation={operation} thread={thread_name} "
                f"等待={wait_seconds:.3f}s waiting_owner={waiting_owner}"
            )
        try:
            yield
        finally:
            hold_seconds = time.perf_counter() - acquired_at
            _storage_operation = previous_operation
            # 总耗时由外层操作告警，锁持有时间仅供诊断，避免重复告警。
            if not quiet:
                logger.debug(f"存储锁操作结束: operation={operation} thread={thread_name} 持有={hold_seconds:.3f}s")


class _SnapshotCarrier(Protocol):
    generation_trace_context: RequestTraceContext
    request_snapshot_attempt: int
    request_snapshot_path: str
    request_snapshot_uri: str
    request_snapshot_replay_command: str


def _json_friendly(value: Any) -> Any:
    """将任意对象尽量转换为可写入 JSON 的结构。"""
    if value is None or isinstance(value, (bool, float, int, str)):
        return value

    if isinstance(value, Enum):
        return value.value

    if isinstance(value, Path):
        return str(value)

    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(bytes(value)).decode("ascii")

    if isinstance(value, Mapping):
        return {str(key): _json_friendly(item) for key, item in value.items()}

    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray, str)):
        return [_json_friendly(item) for item in value]

    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return _json_friendly(model_dump(mode="json", exclude_none=True))
        except TypeError:
            return _json_friendly(model_dump(exclude_none=True))

    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return _json_friendly(to_dict())

    return str(value)


def _sanitize_filename_component(value: str) -> str:
    """将任意字符串转换为适合文件名使用的片段。"""
    normalized_value = FILENAME_SAFE_PATTERN.sub("-", value.strip())
    normalized_value = normalized_value.strip("-._")
    return normalized_value or "unknown"


def _serialize_tool_call(tool_call: ToolCall) -> dict[str, Any]:
    """序列化单个工具调用。"""
    payload = {
        "id": tool_call.call_id,
        "function": {
            "name": tool_call.func_name,
            "arguments": _json_friendly(tool_call.args or {}),
        },
    }
    if tool_call.extra_content:
        payload["extra_content"] = _json_friendly(tool_call.extra_content)
    return payload


def serialize_tool_calls_snapshot(tool_calls: Sequence[ToolCall] | None) -> list[dict[str, Any]]:
    """序列化工具调用列表。"""
    if not tool_calls:
        return []
    return [_serialize_tool_call(tool_call) for tool_call in tool_calls]


def deserialize_tool_calls_snapshot(raw_tool_calls: Any) -> list[ToolCall]:
    """从快照恢复工具调用列表。"""
    if raw_tool_calls in (None, []):
        return []
    if not isinstance(raw_tool_calls, list):
        raise ValueError("快照中的 tool_calls 必须是列表")

    normalized_tool_calls: list[ToolCall] = []
    for raw_tool_call in raw_tool_calls:
        if not isinstance(raw_tool_call, dict):
            raise ValueError("快照中的 tool_call 项必须是字典")

        function_info = raw_tool_call.get("function", {})
        if isinstance(function_info, dict):
            function_name = function_info.get("name")
            function_arguments = function_info.get("arguments")
        else:
            function_name = raw_tool_call.get("name")
            function_arguments = raw_tool_call.get("arguments")

        call_id = raw_tool_call.get("id") or raw_tool_call.get("call_id")
        if not isinstance(call_id, str) or not isinstance(function_name, str):
            raise ValueError("快照中的 tool_call 缺少 id 或 function.name")

        extra_content = raw_tool_call.get("extra_content")
        normalized_tool_calls.append(
            ToolCall(
                call_id=call_id,
                func_name=function_name,
                args=function_arguments if isinstance(function_arguments, dict) else {},
                extra_content=extra_content if isinstance(extra_content, dict) else None,
            )
        )
    return normalized_tool_calls


def deserialize_persisted_context_items_snapshot(raw_items: Any) -> list[ContextItem]:
    """从省略内联媒体的结构化记录恢复规范 Context Items。"""

    if not isinstance(raw_items, list):
        raise ValueError("结构化记录中的 request_items 必须是列表")
    restored_items: list[ContextItem] = []
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            raise ValueError("结构化记录中的 Context Item 必须是字典")
        restored_item = _json_friendly(raw_item)
        raw_parts = restored_item.get("parts")
        if isinstance(raw_parts, list):
            restored_parts: list[Any] = []
            for raw_part in raw_parts:
                if not isinstance(raw_part, dict):
                    restored_parts.append(raw_part)
                    continue
                image_part = _extract_structured_image_part(raw_part)
                if image_part is None:
                    restored_parts.append(raw_part)
                    continue
                image_format, image_base64 = image_part
                restored_parts.append(
                    {
                        "type": "image",
                        "image_format": image_format,
                        "image_base64": image_base64,
                    }
                )
            restored_item["parts"] = restored_parts
        restored_items.append(deserialize_context_item_snapshot(restored_item))
    return restored_items


def _resolve_snapshot_media_path(raw_path: str) -> Path:
    """解析结构化日志中的项目内媒体路径。"""

    candidate = Path(raw_path)
    resolved_path = candidate.resolve() if candidate.is_absolute() else (PROJECT_ROOT / candidate).resolve()
    try:
        resolved_path.relative_to(PROJECT_ROOT)
    except ValueError as exc:
        raise ValueError(f"媒体引用不在项目目录内: {raw_path}") from exc
    if not resolved_path.is_file():
        raise ValueError(f"媒体引用文件不存在: {raw_path}")
    return resolved_path


def _extract_structured_image_part(raw_part: dict[str, Any]) -> tuple[str, str] | None:
    part_type = str(raw_part.get("type") or "").strip().lower()
    if part_type not in {"image", "image_url", "input_image"}:
        return None
    image_reference = raw_part.get("image_reference")
    reference = image_reference if isinstance(image_reference, dict) else raw_part
    raw_path = str(reference.get("image_path") or raw_part.get("image_path") or "")
    if not raw_path:
        return None
    image_format = str(raw_part.get("image_format") or reference.get("image_format") or "png")
    image_base64 = base64.b64encode(_resolve_snapshot_media_path(raw_path).read_bytes()).decode("ascii")
    return image_format, image_base64


def deserialize_structured_context_items_snapshot(raw_messages: Any) -> list[ContextItem]:
    """从旧推理过程 Chat 投影恢复 Context Items。"""

    if not isinstance(raw_messages, list):
        raise ValueError("快照中的 messages 必须是列表")

    items: list[ContextItem] = []
    logical_turn_by_call_id: dict[str, str] = {}
    for raw_message in raw_messages:
        if not isinstance(raw_message, dict):
            raise ValueError("快照中的 message 必须是字典")
        role = RoleType(str(raw_message.get("role") or "user"))
        builder = ContextItemBuilder().set_role(role)
        content = raw_message.get("content")
        content_parts = content if isinstance(content, list) else [{"type": "text", "text": str(content or "")}]
        for raw_part in content_parts:
            if isinstance(raw_part, str):
                builder.add_text_content(raw_part)
                continue
            if not isinstance(raw_part, dict):
                continue
            image_part = _extract_structured_image_part(raw_part)
            if image_part is not None:
                image_format, image_base64 = image_part
                builder.add_image_content(image_format=image_format, image_base64=image_base64)
                continue
            if str(raw_part.get("type") or "") == "text":
                builder.add_text_content(str(raw_part.get("text") or ""))

        tool_call_id = raw_message.get("tool_call_id")
        if role == RoleType.Tool and isinstance(tool_call_id, str):
            builder.set_tool_call_id(tool_call_id)
            builder.set_meta(
                ContextItemMeta.create(logical_turn_id=logical_turn_by_call_id.get(tool_call_id))
            )
        tool_name = raw_message.get("tool_name")
        if role == RoleType.Tool and isinstance(tool_name, str) and tool_name:
            builder.set_tool_name(tool_name)
        if role != RoleType.Assistant:
            items.append(builder.build())
            continue

        logical_turn_id = uuid.uuid4().hex
        assistant_group_items: list[ContextItem] = []
        reasoning_content = raw_message.get("reasoning_content")
        if isinstance(reasoning_content, str) and reasoning_content:
            assistant_group_items.append(
                ReasoningItem(
                    meta=ContextItemMeta.create(logical_turn_id=logical_turn_id),
                    text_parts=(reasoning_content,),
                    representation=ReasoningRepresentation.RAW_TEXT,
                )
            )
        if content not in (None, "", []):
            assistant_group_items.append(builder.build())
        for tool_call in deserialize_tool_calls_snapshot(raw_message.get("tool_calls")):
            assistant_group_items.append(
                FunctionCallItem(
                    meta=ContextItemMeta.create(logical_turn_id=logical_turn_id),
                    tool_call=ContextToolCall.create(
                        call_id=tool_call.call_id,
                        func_name=tool_call.func_name,
                        args=tool_call.args,
                        extra_content=tool_call.extra_content,
                    ),
                )
            )
        for item in assistant_group_items:
            bound_item = replace(item, meta=replace(item.meta, logical_turn_id=logical_turn_id))
            items.append(bound_item)
            if isinstance(bound_item, FunctionCallItem):
                logical_turn_by_call_id[bound_item.tool_call.call_id] = logical_turn_id
    return items


def read_structured_audio_base64(raw_items: Any) -> str:
    """读取旧消息或 v5 Item 中的音频引用并恢复 Base64。"""

    def find_audio_path(value: Any) -> str:
        if isinstance(value, list):
            for item in value:
                if raw_path := find_audio_path(item):
                    return raw_path
            return ""
        if not isinstance(value, dict):
            return ""
        if str(value.get("type") or "") == "audio":
            return str(value.get("audio_path") or "")
        for item in value.values():
            if raw_path := find_audio_path(item):
                return raw_path
        return ""

    raw_path = find_audio_path(raw_items)
    if raw_path:
        return base64.b64encode(_resolve_snapshot_media_path(raw_path).read_bytes()).decode("ascii")
    return ""


def serialize_model_info_snapshot(model_info: ModelInfo) -> dict[str, Any]:
    """序列化模型信息。"""
    return {
        "api_provider": model_info.api_provider,
        "extra_params": _json_friendly(dict(model_info.extra_params)),
        "force_stream_mode": model_info.force_stream_mode,
        "max_tokens": model_info.max_tokens,
        "max_images": model_info.max_images,
        "image_max_side": model_info.image_max_side,
        "image_min_side": model_info.image_min_side,
        "model_identifier": model_info.model_identifier,
        "model_type": model_info.model_type,
        "name": model_info.name,
        "send_temperature": model_info.send_temperature,
        "temperature": model_info.temperature,
        "visual": model_info.visual,
    }


def deserialize_model_info_snapshot(raw_model_info: Any) -> ModelInfo:
    """从快照恢复模型信息。"""
    if not isinstance(raw_model_info, dict):
        raise ValueError("快照中的 model_info 必须是字典")

    return ModelInfo(
        api_provider=str(raw_model_info.get("api_provider") or ""),
        extra_params=dict(raw_model_info.get("extra_params") or {}),
        force_stream_mode=bool(raw_model_info.get("force_stream_mode", False)),
        max_tokens=raw_model_info.get("max_tokens"),
        max_images=raw_model_info.get("max_images", 0),
        image_max_side=raw_model_info.get("image_max_side", 8000),
        image_min_side=raw_model_info.get("image_min_side", 1),
        model_identifier=str(raw_model_info.get("model_identifier") or ""),
        model_type=raw_model_info["model_type"],
        name=str(raw_model_info.get("name") or ""),
        send_temperature=bool(raw_model_info.get("send_temperature", True)),
        temperature=raw_model_info.get("temperature"),
        visual=bool(raw_model_info.get("visual", False)),
    )


def serialize_response_format_snapshot(response_format: RespFormat | None) -> dict[str, Any] | None:
    """序列化响应格式定义。"""
    if response_format is None:
        return None
    return response_format.to_dict()


def deserialize_response_format_snapshot(raw_response_format: Any) -> RespFormat | None:
    """从快照恢复响应格式定义。"""
    if raw_response_format is None:
        return None
    if not isinstance(raw_response_format, dict):
        raise ValueError("快照中的 response_format 必须是字典")

    raw_format_type = raw_response_format.get("format_type")
    if not isinstance(raw_format_type, str):
        raise ValueError("快照中的 response_format 缺少 format_type")

    format_type = RespFormatType(raw_format_type)
    raw_schema = raw_response_format.get("schema")
    schema = cast(JsonSchema, raw_schema) if isinstance(raw_schema, dict) else None
    return RespFormat(format_type=format_type, schema=schema)


def serialize_tool_options_snapshot(tool_options: Sequence[ToolOption] | None) -> list[dict[str, Any]]:
    """序列化工具定义列表。"""
    if not tool_options:
        return []
    return [tool_option.to_openai_function_schema() for tool_option in tool_options]


def deserialize_tool_options_snapshot(raw_tool_options: Any) -> list[ToolOption] | None:
    """从快照恢复工具定义列表。"""
    if raw_tool_options in (None, []):
        return None
    if not isinstance(raw_tool_options, list):
        raise ValueError("快照中的 tool_options 必须是列表")
    return normalize_tool_options(raw_tool_options)


def serialize_response_request_snapshot(request: ResponseRequest) -> dict[str, Any]:
    """序列化文本/多模态请求。"""
    return {
        "item_schema_version": CONTEXT_ITEM_SCHEMA_VERSION,
        "extra_params": _json_friendly(dict(request.extra_params)),
        "max_tokens": request.max_tokens,
        "context_items": serialize_context_items_snapshot(request.context_items),
        "logical_turn_id": request.logical_turn_id,
        "model_info": serialize_model_info_snapshot(request.model_info),
        "request_kind": "response",
        "response_format": serialize_response_format_snapshot(request.response_format),
        "temperature": request.temperature,
        "tool_options": serialize_tool_options_snapshot(request.tool_options),
        "tool_choice": request.tool_choice,
    }


def serialize_embedding_request_snapshot(request: EmbeddingRequest) -> dict[str, Any]:
    """序列化嵌入请求。"""
    return {
        "embedding_input": request.embedding_input,
        "extra_params": _json_friendly(dict(request.extra_params)),
        "model_info": serialize_model_info_snapshot(request.model_info),
        "request_kind": "embedding",
    }


def serialize_image_embedding_request_snapshot(request: ImageEmbeddingRequest) -> dict[str, Any]:
    """序列化图片嵌入请求，只保留可诊断的摘要。"""

    from hashlib import sha256

    return {
        "byte_size": len(request.image_bytes),
        "content_sha256": sha256(request.image_bytes).hexdigest(),
        "extra_params": _json_friendly(dict(request.extra_params)),
        "mime_type": request.mime_type,
        "model_info": serialize_model_info_snapshot(request.model_info),
        "preprocess_version": request.preprocess_version,
        "request_kind": "image_embedding",
    }


def serialize_audio_request_snapshot(request: AudioTranscriptionRequest) -> dict[str, Any]:
    """序列化音频转写请求。"""
    return {
        "audio_base64": request.audio_base64,
        "extra_params": _json_friendly(dict(request.extra_params)),
        "max_tokens": request.max_tokens,
        "model_info": serialize_model_info_snapshot(request.model_info),
        "request_kind": "audio_transcription",
    }


def serialize_api_provider_snapshot(api_provider: APIProvider) -> dict[str, Any]:
    """序列化 API Provider 配置，排除敏感认证信息。"""
    return {
        "auth_header_name": api_provider.auth_header_name,
        "auth_header_prefix": api_provider.auth_header_prefix,
        "auth_query_name": api_provider.auth_query_name,
        "auth_type": api_provider.auth_type,
        "base_url": api_provider.base_url,
        "client_type": api_provider.client_type,
        "default_headers": sanitize_generation_diagnostic(dict(api_provider.default_headers)),
        "default_query": sanitize_generation_diagnostic(dict(api_provider.default_query)),
        "model_list_endpoint": api_provider.model_list_endpoint,
        "name": api_provider.name,
        "organization": api_provider.organization,
        "project": api_provider.project,
        "retry_interval": api_provider.retry_interval,
        "timeout": api_provider.timeout,
    }


def serialize_client_request_snapshot(request: ClientRequest) -> dict[str, Any]:
    """按统一客户端请求类型生成可重放快照。"""

    if isinstance(request, ResponseRequest):
        return serialize_response_request_snapshot(request)
    if isinstance(request, EmbeddingRequest):
        return serialize_embedding_request_snapshot(request)
    if isinstance(request, ImageEmbeddingRequest):
        return serialize_image_embedding_request_snapshot(request)
    return serialize_audio_request_snapshot(request)


def _build_structured_items(
    internal_request: dict[str, Any],
    *,
    hooks: SnapshotHooks | None = None,
    audio_assets: Dict[Path, bytes] | None = None,
) -> list[dict[str, Any]]:
    """把内部请求快照转换成 v5 Item-first 结构化记录。"""

    active_hooks = hooks or _get_snapshot_hooks()
    request_kind = str(internal_request.get("request_kind") or "")
    if request_kind == "embedding":
        embedding_input = str(internal_request.get("embedding_input") or "")
        return active_hooks.sanitize_context_items(
            [ContextItemBuilder().add_text_content(embedding_input).build()],
            keep_base64=False,
        )
    if request_kind == "audio_transcription":
        audio_reference = _build_audio_reference(
            str(internal_request.get("audio_base64") or ""),
            str((internal_request.get("extra_params") or {}).get("audio_mime_type") or "audio/wav"),
            audio_assets=audio_assets,
        )
        audio_item = serialize_context_item_snapshot(
            ProviderOpaqueItem(
                meta=ContextItemMeta.create(),
                provider_type="audio_transcription",
                display_summary="音频转写输入",
            )
        )
        audio_item["audio_reference"] = audio_reference
        return [audio_item]

    raw_items = internal_request.get("context_items")
    if not isinstance(raw_items, list):
        return []
    return [
        active_hooks.sanitize_context_item_snapshot(raw_item, keep_base64=False)
        for raw_item in raw_items
        if isinstance(raw_item, dict)
    ]


def _write_bytes_atomic(file_path: Path, data: bytes) -> None:
    file_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = file_path.with_name(f".{file_path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary_path.write_bytes(data)
        os.replace(temporary_path, file_path)
    finally:
        temporary_path.unlink(missing_ok=True)


def _write_audio_assets(audio_assets: Mapping[Path, bytes]) -> None:
    for audio_path, audio_bytes in audio_assets.items():
        if not audio_path.exists():
            _write_bytes_atomic(audio_path, audio_bytes)


def _has_prompt_audio_files() -> bool:
    if not LLM_REQUEST_AUDIO_DIR.is_dir():
        return False
    with os.scandir(LLM_REQUEST_AUDIO_DIR) as entries:
        return any(
            entry.is_file(follow_symlinks=False) and _CACHE_AUDIO_NAME_PATTERN.fullmatch(entry.name) is not None
            for entry in entries
        )


def _cleanup_orphan_prompt_audio() -> int:
    """按现存快照文件引用清理 data/prompt_audio 中的孤儿音频文件；调用方需持有存储锁。"""
    if not LLM_REQUEST_AUDIO_DIR.is_dir():
        return 0
    with os.scandir(LLM_REQUEST_AUDIO_DIR) as entries:
        candidates = [
            Path(entry.path)
            for entry in entries
            if entry.is_file(follow_symlinks=False) and _CACHE_AUDIO_NAME_PATTERN.fullmatch(entry.name) is not None
        ]
    if not candidates:
        return 0

    referenced_names: Set[str] = set()
    if LLM_REQUEST_LOG_DIR.is_dir():
        directories = [LLM_REQUEST_LOG_DIR]
        while directories:
            directory = directories.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        directories.append(Path(entry.path))
                        continue
                    if not entry.is_file(follow_symlinks=False) or not entry.name.endswith((".json", ".events.jsonl")):
                        continue
                    content = Path(entry.path).read_text(encoding="utf-8")
                    referenced_names.update(_AUDIO_PATH_NAME_PATTERN.findall(content))

    deleted_count = 0
    for candidate in candidates:
        if candidate.name in referenced_names:
            continue
        candidate.unlink(missing_ok=True)
        deleted_count += 1
    if deleted_count:
        logger.debug(f"清理孤儿 prompt_audio 文件 {deleted_count} 个")
    return deleted_count


def _build_audio_reference(
    audio_base64: str,
    mime_type: str,
    *,
    audio_assets: Dict[Path, bytes] | None = None,
) -> dict[str, Any]:
    """把音频外置到 data/prompt_audio，并返回可重放引用。"""

    normalized_mime_type = mime_type.strip().lower() or "audio/wav"
    audio_format = normalized_mime_type.partition("/")[2].split(";", maxsplit=1)[0] or "bin"
    payload: dict[str, Any] = {
        "type": "audio",
        "audio_format": audio_format,
        "mime_type": normalized_mime_type,
        "base64_omitted": True,
    }
    try:
        audio_bytes = base64.b64decode(audio_base64, validate=True)
    except (ValueError, binascii.Error):
        payload.update({"audio_available": False, "size_bytes": 0})
        return payload

    digest = hashlib.sha256(audio_bytes).hexdigest()
    audio_path = LLM_REQUEST_AUDIO_DIR / f"{digest}.{_sanitize_filename_component(audio_format)}"
    if audio_assets is not None:
        if not audio_path.exists():
            audio_assets[audio_path] = audio_bytes
    elif not audio_path.exists():
        _write_bytes_atomic(audio_path, audio_bytes)
    payload.update(
        {
            "audio_available": True,
            "audio_hash": digest,
            "audio_path": _build_display_path(audio_path),
            "audio_uri": audio_path.resolve().as_uri(),
            "size_bytes": len(audio_bytes),
        }
    )
    return payload


def _build_request_parameters(internal_request: dict[str, Any]) -> dict[str, Any]:
    """保留重放所需参数，同时排除已经提升为公共字段的正文和媒体。"""

    excluded_keys = {
        "audio_base64",
        "context_items",
        "embedding_input",
        "model_info",
        "request_kind",
        "tool_options",
    }
    return {
        key: sanitize_generation_diagnostic(value, key=key)
        for key, value in internal_request.items()
        if key not in excluded_keys
    }


def serialize_generation_attempt(attempt: GenerationAttempt) -> dict[str, Any]:
    """把运行时 Attempt DTO 转换为 schema v6 JSON。"""

    payload: dict[str, Any] = {
        "attempt_id": attempt.attempt_id,
        "workflow_purpose": attempt.workflow_purpose,
        "workflow_attempt": attempt.workflow_attempt,
        "provider_attempt": attempt.provider_attempt,
        "model_attempt": attempt.model_attempt,
        "status": attempt.status,
        "started_at": attempt.started_at,
        "duration_ms": attempt.duration_ms,
        "provider": attempt.provider,
        "endpoint": sanitize_diagnostic_url(attempt.endpoint),
        "model": attempt.model,
        "client_type": attempt.client_type,
        "operation": attempt.operation,
        "wire_protocol": attempt.wire_protocol,
    }
    if attempt.error is not None:
        payload["error"] = sanitize_generation_diagnostic(attempt.error)
    return payload


def record_failed_generation_attempt(
    *,
    api_provider: APIProvider,
    client_type: str,
    error: Exception,
    model_info: ModelInfo,
    operation: str,
    trace_context: RequestTraceContext,
) -> GenerationAttempt:
    """把一次实际失败调用追加到内存诊断链。"""

    attempt_number = trace_context.attempt or len(trace_context.generation_attempts) + 1
    started_timestamp = trace_context.current_attempt_started_at or time.time()
    attempt = GenerationAttempt(
        attempt_id=f"{trace_context.request_id}:{attempt_number}",
        workflow_purpose=trace_context.request_type or trace_context.task_name,
        workflow_attempt=1,
        provider_attempt=attempt_number,
        model_attempt=trace_context.model_attempt or 1,
        status="failed",
        started_at=datetime.fromtimestamp(started_timestamp).isoformat(timespec="milliseconds"),
        duration_ms=round(max(0.0, time.time() - started_timestamp) * 1000, 2),
        provider=api_provider.name,
        endpoint=sanitize_diagnostic_url(api_provider.base_url),
        model=model_info.model_identifier,
        client_type=client_type,
        operation=operation,
        wire_protocol=client_type,
        error={
            "message": str(error),
            "status_code": getattr(error, "status_code", None),
            "type": type(error).__name__,
        },
    )
    for index, existing_attempt in enumerate(trace_context.generation_attempts):
        if existing_attempt.provider_attempt == attempt_number:
            trace_context.generation_attempts[index] = attempt
            break
    else:
        trace_context.generation_attempts.append(attempt)
    return attempt


def _build_snapshot_path(trace_context: RequestTraceContext, *, hooks: SnapshotHooks | None = None) -> Path:
    active_hooks = hooks or _get_snapshot_hooks()
    if trace_context.session_id:
        session_dir_name = active_hooks.resolve_session_dir_name(trace_context.session_id)
    else:
        session_dir_name = "system"
    session_dir = LLM_REQUEST_LOG_DIR / session_dir_name
    timestamp = datetime.fromtimestamp(trace_context.started_at)
    file_name = f"{timestamp.strftime('%Y%m%d_%H%M%S_%f')}_{trace_context.request_id}.json"
    return (session_dir / file_name).resolve()


def _build_display_path(file_path: Path) -> str:
    resolved_path = file_path.resolve()
    try:
        return resolved_path.relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        return resolved_path.as_posix()


def _read_snapshot(snapshot_path: Path) -> Tuple[Dict[str, Any], str]:
    content = snapshot_path.read_text(encoding="utf-8")
    payload = json.loads(content)
    if not isinstance(payload, dict):
        raise ValueError("请求快照必须是 JSON 对象")
    return payload, content


def _serialize_snapshot_event(event: Dict[str, Any], *, request_id: str) -> str:
    event_payload = dict(event)
    event_payload["request_id"] = request_id
    event_payload["recorded_at"] = datetime.now().isoformat(timespec="seconds")
    return json.dumps(event_payload, ensure_ascii=False, default=str)


def _append_snapshot_event(
    snapshot_path: Path,
    event: Dict[str, Any],
    image_assets: Dict[Path, bytes] | None = None,
    *,
    request_id: str | None = None,
    serialized_event: str | None = None,
    hooks: SnapshotHooks | None = None,
    audio_assets: Mapping[Path, bytes] | None = None,
) -> None:
    """事件流只追加，不改写快照或已经保存的事件。"""
    active_hooks = hooks or _get_snapshot_hooks()
    prepared_line = serialized_event
    if prepared_line is None and request_id:
        prepared_line = _serialize_snapshot_event(event, request_id=request_id)

    with timed_prompt_preview_storage_lock("snapshot.append_event"):
        if not snapshot_path.is_file():
            return
        if prepared_line is None:
            payload, _ = _read_snapshot(snapshot_path)
            prepared_line = _serialize_snapshot_event(event, request_id=str(payload["metadata"]["request_id"]))
        if audio_assets:
            _write_audio_assets(audio_assets)
        active_hooks.append_record_event(
            snapshot_path.with_suffix(".events.jsonl"),
            prepared_line,
            image_assets if image_assets is not None else {},
        )


def read_request_snapshot(snapshot_path: Path) -> Dict[str, Any]:
    """读取原始快照并在内存汇总事件；兼容没有事件流的旧快照。"""
    payload, _ = read_request_snapshot_with_source(snapshot_path)
    return payload


def read_request_snapshot_with_source(snapshot_path: Path) -> Tuple[Dict[str, Any], str | None]:
    """返回快照及其原文。合并事件后原文已过期，仅返回合并结果。"""
    with log_operation(logger, "snapshot.read", quiet=True, path=str(snapshot_path)):
        payload, content = _read_snapshot(snapshot_path)
        # 普通预览与不可变快照无需存储锁；只有实际存在事件流时才与追加互斥。
        event_path = snapshot_path.with_suffix(".events.jsonl")
        if not event_path.exists():
            return payload, content
        with timed_prompt_preview_storage_lock("snapshot.read_events", quiet=True):
            try:
                return _read_request_snapshot_events(event_path, payload), None
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"无法合并 {event_path.name} 中的事件，{exc}") from exc


def _read_request_snapshot_events(event_path: Path, payload: Dict[str, Any]) -> Dict[str, Any]:
    if not event_path.exists():
        return payload
    with event_path.open(encoding="utf-8") as stream:
        for line in stream:
            event = json.loads(line)
            kind = event["type"]
            attempts = payload.setdefault("generation_attempts", [])
            if kind == "failed_attempt":
                latest = event["snapshot"]
                combined = list(attempts)
                for latest_attempt in latest["generation_attempts"]:
                    for index, existing in enumerate(combined):
                        if existing.get("attempt_id") == latest_attempt["attempt_id"]:
                            combined[index] = latest_attempt
                            break
                    else:
                        combined.append(latest_attempt)
                payload.update(latest)
                payload["generation_attempts"] = combined
            elif kind == "attempt_status":
                for attempt in reversed(attempts):
                    if event["provider_attempt"] <= 0 or attempt.get("provider_attempt") == event["provider_attempt"]:
                        attempt["status"] = event["status"]
                        if event.get("retry_interval") is not None:
                            attempt["retry_interval"] = event["retry_interval"]
                        break
                payload["metadata"]["status"] = event["status"]
            elif kind == "succeeded":
                payload["output_items"] = event["output_items"]
                if "request_items" in event:
                    payload["request_items"] = event["request_items"]
                payload["metadata"].update(event["metadata"])
                attempts.extend(event["generation_attempts"])
            else:
                raise ValueError(f"未知模型请求事件类型: {kind}")
            payload["metadata"]["updated_at"] = event["recorded_at"]
    return payload


@timed_operation(logger, "snapshot.write_snapshot")
def _write_snapshot(
    snapshot_path: Path,
    payload: dict[str, Any],
    *,
    image_assets: Dict[Path, bytes] | None = None,
    serialized_content: str | None = None,
    hooks: SnapshotHooks | None = None,
    audio_assets: Mapping[Path, bytes] | None = None,
) -> None:
    """写入不可变的首次失败快照。"""

    active_hooks = hooks or _get_snapshot_hooks()
    if serialized_content is None:
        payload["metadata"]["updated_at"] = datetime.now().isoformat(timespec="seconds")
        with log_operation(logger, "snapshot.serialize", path=str(snapshot_path)) as stats:
            serialized_content = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
            stats["chars"] = len(serialized_content)

    overwritten = snapshot_path.is_file()
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    if audio_assets:
        _write_audio_assets(audio_assets)
    active_hooks.write_record_file(
        snapshot_path,
        serialized_content,
        image_assets if image_assets is not None else {},
    )
    if overwritten and _has_prompt_audio_files():
        _cleanup_orphan_prompt_audio()


def build_replay_command(snapshot_path: Path) -> str:
    """构建回放当前快照的命令。"""
    return f'uv run python {REPLAY_SCRIPT_RELATIVE_PATH.as_posix()} "{snapshot_path.resolve()}"'


def _get_llm_request_snapshot_limit() -> int:
    try:
        from src.config.config import global_config

        return max(1, int(global_config.log.llm_request_snapshot_limit or DEFAULT_LLM_REQUEST_SNAPSHOT_LIMIT))
    except Exception:
        return DEFAULT_LLM_REQUEST_SNAPSHOT_LIMIT


@timed_operation(logger, "snapshot.trim_llm_request_snapshots")
def _trim_llm_request_snapshots(*, hooks: SnapshotHooks | None = None) -> None:
    if not LLM_REQUEST_LOG_DIR.is_dir():
        return
    with log_operation(logger, "snapshot.scan", directory=str(LLM_REQUEST_LOG_DIR)) as stats:
        limit = _get_llm_request_snapshot_limit()
        snapshot_files = [file_path for file_path in LLM_REQUEST_LOG_DIR.rglob("*.json") if file_path.is_file()]
        stats.update(files=len(snapshot_files), limit=limit)
    if len(snapshot_files) <= limit:
        return

    active_hooks = hooks or _get_snapshot_hooks()
    with log_operation(logger, "snapshot.trim") as stats:
        sorted_files = sorted(snapshot_files, key=lambda file_path: file_path.stat().st_mtime)
        evicted_files = sorted_files[: len(snapshot_files) - limit]
        files_to_delete: list[Path] = []
        for old_file in evicted_files:
            files_to_delete.append(old_file)
            event_file = old_file.with_suffix(".events.jsonl")
            if event_file.exists() or event_file.is_symlink():
                files_to_delete.append(event_file)
        active_hooks.delete_record_files(files_to_delete)
        if _has_prompt_audio_files():
            _cleanup_orphan_prompt_audio()
        stats["deleted"] = len(evicted_files)


def _compute_snapshot_items_digest(internal_request: dict[str, Any]) -> str:
    """计算请求正文/媒体项的稳定指纹，供重试增量事件判定是否需重写 request_items。"""
    request_kind = str(internal_request.get("request_kind") or "")
    if request_kind == "embedding":
        basis: Any = ("embedding", internal_request.get("embedding_input"))
    elif request_kind == "audio_transcription":
        basis = (
            "audio_transcription",
            internal_request.get("audio_base64"),
            (internal_request.get("extra_params") or {}).get("audio_mime_type"),
        )
    elif request_kind == "image_embedding":
        basis = (
            "image_embedding",
            internal_request.get("content_sha256"),
            internal_request.get("mime_type"),
            internal_request.get("preprocess_version"),
        )
    else:
        basis = ("response", internal_request.get("context_items"))
    encoded = json.dumps(basis, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.blake2b(encoded, digest_size=16).hexdigest()


def _build_full_snapshot_payload(
    *,
    snapshot_path: Path,
    active_trace_context: RequestTraceContext,
    api_provider: APIProvider,
    client_type: str,
    internal_request: dict[str, Any],
    model_info: ModelInfo,
    operation: str,
    serialized_attempt: dict[str, Any],
    hooks: SnapshotHooks,
    audio_assets: Dict[Path, bytes],
) -> tuple[dict[str, Any], str]:
    created_at = datetime.fromtimestamp(active_trace_context.started_at).isoformat(timespec="seconds")
    updated_at = datetime.now().isoformat(timespec="seconds")
    request_kind = str(internal_request.get("request_kind") or "request")
    snapshot_payload = {
        "schema_version": SNAPSHOT_VERSION,
        "request": {
            "kind": request_kind,
            "operation": operation,
            "request_type": active_trace_context.request_type,
            "task_name": active_trace_context.task_name,
        },
        "metadata": {
            "client_type": client_type,
            "created_at": created_at,
            "model_name": model_info.name,
            "provider_name": api_provider.name,
            "request_id": active_trace_context.request_id,
            "session_id": active_trace_context.session_id,
            "status": "failed",
            "updated_at": updated_at,
        },
        "presentation": {"output_title": "输出 Items"},
        "request_items": _build_structured_items(internal_request, hooks=hooks, audio_assets=audio_assets),
        "output_items": [],
        "tool_definitions": internal_request.get("tool_options") or [],
        "request_parameters": _build_request_parameters(internal_request),
        "model_info": serialize_model_info_snapshot(model_info),
        "api_provider": serialize_api_provider_snapshot(api_provider),
        "generation_attempts": [serialized_attempt],
        "replay": {
            "command": build_replay_command(snapshot_path),
            "file_uri": snapshot_path.as_uri(),
            "script_path": str(REPLAY_SCRIPT_PATH),
        },
    }
    with log_operation(logger, "snapshot.serialize", path=str(snapshot_path)) as stats:
        serialized_content = json.dumps(snapshot_payload, ensure_ascii=False, indent=2, default=str)
        stats["chars"] = len(serialized_content)
    return snapshot_payload, serialized_content


@timed_operation(logger, "snapshot.save_failed_request_snapshot")
def save_failed_request_snapshot(
    *,
    api_provider: APIProvider,
    client_type: str,
    error: Exception,
    internal_request: dict[str, Any] | None = None,
    request: ClientRequest | None = None,
    model_info: ModelInfo,
    operation: str,
    trace_context: RequestTraceContext | None = None,
) -> Path | None:
    """首次失败保存固定快照，后续失败只追加轻量增量事件；脱敏与序列化均在锁外执行。"""
    if request_snapshots_suppressed():
        return None
    if internal_request is None:
        if request is None:
            raise ValueError("save_failed_request_snapshot 需要提供 request 或 internal_request")
        internal_request = serialize_client_request_snapshot(request)

    hooks = _get_snapshot_hooks()
    try:
        active_trace_context = trace_context or RequestTraceContext()
        generation_attempt = record_failed_generation_attempt(
            api_provider=api_provider,
            client_type=client_type,
            error=error,
            model_info=model_info,
            operation=operation,
            trace_context=active_trace_context,
        )
        snapshot_error = cast(_SnapshotCarrier, error)
        snapshot_error.generation_trace_context = active_trace_context
        snapshot_error.request_snapshot_attempt = generation_attempt.provider_attempt

        snapshot_path = (
            Path(active_trace_context.snapshot_path).resolve()
            if active_trace_context.snapshot_path
            else _build_snapshot_path(active_trace_context, hooks=hooks)
        )
        active_trace_context.snapshot_path = str(snapshot_path)

        serialized_attempt = serialize_generation_attempt(generation_attempt)
        items_digest = _compute_snapshot_items_digest(internal_request)
        follow_up_mode = snapshot_path.is_file()

        audio_assets: Dict[Path, bytes] = {}
        full_content: str | None = None
        event_line: str | None = None
        with hooks.collect_image_assets() as image_assets:
            with log_operation(logger, "snapshot.build", path=str(snapshot_path)):
                if follow_up_mode:
                    created_at = datetime.fromtimestamp(active_trace_context.started_at).isoformat(timespec="seconds")
                    updated_at = datetime.now().isoformat(timespec="seconds")
                    delta_snapshot: dict[str, Any] = {
                        "metadata": {
                            "client_type": client_type,
                            "created_at": created_at,
                            "model_name": model_info.name,
                            "provider_name": api_provider.name,
                            "request_id": active_trace_context.request_id,
                            "session_id": active_trace_context.session_id,
                            "status": "failed",
                            "updated_at": updated_at,
                        },
                        "request_parameters": _build_request_parameters(internal_request),
                        "model_info": serialize_model_info_snapshot(model_info),
                        "api_provider": serialize_api_provider_snapshot(api_provider),
                        "generation_attempts": [serialized_attempt],
                    }
                    if items_digest != active_trace_context.snapshot_items_digest:
                        delta_snapshot["request_items"] = _build_structured_items(
                            internal_request, hooks=hooks, audio_assets=audio_assets
                        )
                    event_line = _serialize_snapshot_event(
                        {"type": "failed_attempt", "snapshot": delta_snapshot},
                        request_id=active_trace_context.request_id,
                    )
                else:
                    _, full_content = _build_full_snapshot_payload(
                        snapshot_path=snapshot_path,
                        active_trace_context=active_trace_context,
                        api_provider=api_provider,
                        client_type=client_type,
                        internal_request=internal_request,
                        model_info=model_info,
                        operation=operation,
                        serialized_attempt=serialized_attempt,
                        hooks=hooks,
                        audio_assets=audio_assets,
                    )

            with timed_prompt_preview_storage_lock("snapshot.save_transaction"):
                if snapshot_path.is_file():
                    if event_line is None:
                        delta_snapshot = {
                            "metadata": {
                                "client_type": client_type,
                                "created_at": datetime.fromtimestamp(active_trace_context.started_at).isoformat(
                                    timespec="seconds"
                                ),
                                "model_name": model_info.name,
                                "provider_name": api_provider.name,
                                "request_id": active_trace_context.request_id,
                                "session_id": active_trace_context.session_id,
                                "status": "failed",
                                "updated_at": datetime.now().isoformat(timespec="seconds"),
                            },
                            "request_parameters": _build_request_parameters(internal_request),
                            "model_info": serialize_model_info_snapshot(model_info),
                            "api_provider": serialize_api_provider_snapshot(api_provider),
                            "generation_attempts": [serialized_attempt],
                        }
                        event_line = _serialize_snapshot_event(
                            {"type": "failed_attempt", "snapshot": delta_snapshot},
                            request_id=active_trace_context.request_id,
                        )
                    if audio_assets:
                        _write_audio_assets(audio_assets)
                    hooks.append_record_event(
                        snapshot_path.with_suffix(".events.jsonl"),
                        event_line,
                        image_assets,
                    )
                else:
                    if full_content is None:
                        _, full_content = _build_full_snapshot_payload(
                            snapshot_path=snapshot_path,
                            active_trace_context=active_trace_context,
                            api_provider=api_provider,
                            client_type=client_type,
                            internal_request=internal_request,
                            model_info=model_info,
                            operation=operation,
                            serialized_attempt=serialized_attempt,
                            hooks=hooks,
                            audio_assets=audio_assets,
                        )
                    _write_snapshot(
                        snapshot_path,
                        {},
                        image_assets=image_assets,
                        serialized_content=full_content,
                        hooks=hooks,
                        audio_assets=audio_assets,
                    )
                _trim_llm_request_snapshots(hooks=hooks)
        active_trace_context.snapshot_items_digest = items_digest
        return snapshot_path
    except Exception:
        logger.exception("保存 LLM 失败请求快照时发生异常")
        return None


def _resolve_snapshot_from_exception(exception: Exception) -> tuple[Path | None, int]:
    for candidate in (exception, exception.__cause__):
        if candidate is None:
            continue
        snapshot_path = str(getattr(candidate, "request_snapshot_path", "") or "")
        if snapshot_path:
            return Path(snapshot_path).resolve(), int(getattr(candidate, "request_snapshot_attempt", 0) or 0)
    return None, 0


@timed_operation(logger, "snapshot.update_failed_request_attempt")
def update_failed_request_attempt(
    exception: Exception,
    *,
    status: str,
    retry_interval: float | None = None,
) -> None:
    """追加异常对应尝试的后续状态（重试、切模型或最终失败），保留原始失败快照。"""

    snapshot_path, attempt_number = _resolve_snapshot_from_exception(exception)
    trace_context = getattr(exception, "generation_trace_context", None)
    request_id: str | None = None
    if isinstance(trace_context, RequestTraceContext):
        trace_context.replace_attempt_status(attempt_number, status)
        request_id = trace_context.request_id
    if snapshot_path is None:
        return
    event: Dict[str, Any] = {
        "type": "attempt_status",
        "provider_attempt": attempt_number,
        "status": status,
    }
    if retry_interval is not None:
        event["retry_interval"] = retry_interval
    serialized_event = _serialize_snapshot_event(event, request_id=request_id) if request_id else None
    _append_snapshot_event(
        snapshot_path,
        event,
        request_id=request_id,
        serialized_event=serialized_event,
    )


@timed_operation(logger, "snapshot.mark_request_succeeded")
def mark_request_succeeded(request: ClientRequest, response: APIResponse) -> None:
    """请求在失败后成功时追加成功事件。"""

    trace_context = request.trace_context
    if trace_context is None or not trace_context.snapshot_path:
        return
    snapshot_path = Path(trace_context.snapshot_path).resolve()
    hooks = _get_snapshot_hooks()

    with hooks.collect_image_assets() as image_assets:
        event: Dict[str, Any] = {
            "type": "succeeded",
            "output_items": serialize_context_items_snapshot(response.output_items),
            "metadata": {
                "model_name": request.model_info.name,
                "provider_name": request.model_info.api_provider,
                "status": "succeeded_after_retry",
            },
            "generation_attempts": (
                [serialize_generation_attempt(trace_context.generation_attempts[-1])]
                if trace_context.generation_attempts
                else []
            ),
        }
        if isinstance(request, ResponseRequest):
            event["request_items"] = hooks.sanitize_context_items(request.context_items, keep_base64=False)
        serialized_event = _serialize_snapshot_event(event, request_id=trace_context.request_id)
        _append_snapshot_event(
            snapshot_path,
            event,
            image_assets,
            request_id=trace_context.request_id,
            serialized_event=serialized_event,
            hooks=hooks,
        )


def attach_request_snapshot(exception: Exception, snapshot_path: Path | None) -> None:
    """将请求快照信息挂载到异常对象上。"""
    if snapshot_path is None:
        return

    attached = cast(_SnapshotCarrier, exception)
    attached.request_snapshot_path = str(snapshot_path.resolve())
    attached.request_snapshot_uri = snapshot_path.resolve().as_uri()
    attached.request_snapshot_replay_command = build_replay_command(snapshot_path)


def has_request_snapshot(exception: Exception) -> bool:
    """判断异常是否已关联了请求快照。"""
    for candidate in (exception, exception.__cause__):
        if candidate is None:
            continue
        if getattr(candidate, "request_snapshot_path", ""):
            return True
    return False


def format_request_snapshot_log_info(exception: Exception, *, include_snapshot_path: bool = True) -> str:
    """将异常上的快照信息格式化为日志片段。

    Args:
        exception: 携带请求快照信息的异常。
        include_snapshot_path: 是否输出本地快照路径；模型运行日志默认只需要可重放命令。
    """
    for candidate in (exception, exception.__cause__):
        if candidate is None:
            continue

        snapshot_path = getattr(candidate, "request_snapshot_path", "")
        replay_command = getattr(candidate, "request_snapshot_replay_command", "")
        if not any([snapshot_path, replay_command]):
            continue

        lines: list[str] = []
        if include_snapshot_path and snapshot_path:
            lines.append(f"调用完整信息（如果需要求助，请发送该文本）: {snapshot_path}")
        if replay_command:
            lines.append(f"调用完整信息: {replay_command}")
        if lines:
            return "\n  " + "\n  ".join(lines)

    return ""
