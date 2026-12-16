"""工具调用记录落库数据构造工具。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Optional

from src.config.config import global_config
from src.core.tooling import ToolExecutionResult, ToolInvocation, ToolSpec

EXPLICIT_MEDIA_KEYS = frozenset({"base64", "image_base64", "audio_base64", "emoji_base64"})
_DATA_URL_MEDIA_KEYS = frozenset({"data_url", "image_url", "audio_url"})
_BASE64_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=\r\n")
_INLINE_BASE64_MIN_CHARS = 4096


def normalize_tool_record_value(value: Any, *, omit_media: bool = False) -> Any:
    """将工具记录值规范化为可 JSON 序列化的结构，按需在单次遍历中脱敏内联媒体。"""

    return _normalize_tool_record_node(value, omit_media=omit_media)


def sanitize_tool_record_value(value: Any) -> Any:
    """单次遍历规范化并脱敏工具记录中的内联媒体与大块 Base64。"""

    return _normalize_tool_record_node(value, omit_media=True)


def is_inline_media_data_uri(value: str) -> bool:
    normalized_value = value.strip().lower()
    if normalized_value.startswith(("data:image/", "data:audio/")):
        return True
    return normalized_value.startswith("data:") and ";base64," in normalized_value


def is_large_base64_blob(value: str) -> bool:
    normalized_value = value.strip()
    if len(normalized_value) < _INLINE_BASE64_MIN_CHARS:
        return False
    sample = normalized_value[:_INLINE_BASE64_MIN_CHARS]
    return all(char in _BASE64_CHARS for char in sample)


def _should_omit_media_text(key: str, value: str) -> bool:
    if key in EXPLICIT_MEDIA_KEYS:
        return bool(value.strip())
    if key == "data_url":
        return bool(value.strip())
    if key in _DATA_URL_MEDIA_KEYS:
        return is_inline_media_data_uri(value) or is_large_base64_blob(value)
    return is_inline_media_data_uri(value) or is_large_base64_blob(value)


def _normalize_tool_record_node(
    value: Any,
    *,
    omit_media: bool,
    key: str = "",
    content_type: str = "",
    mime_type: str = "",
    image_format: str = "",
) -> Any:
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, str):
        if omit_media and _should_omit_media_text(key, value):
            return build_omitted_media_marker(
                value,
                content_type=content_type,
                mime_type=mime_type,
                image_format=image_format,
            )
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        next_content_type = str(value.get("content_type") or "").strip().lower() if omit_media else ""
        next_mime_type = str(value.get("mime_type") or "").strip() if omit_media else ""
        next_image_format = (
            str(value.get("image_format") or value.get("format") or "").strip() if omit_media else ""
        )
        normalized_dict: dict[str, Any] = {}
        for raw_key, item in value.items():
            normalized_key = str(raw_key)
            normalized_dict[normalized_key] = _normalize_tool_record_node(
                item,
                omit_media=omit_media,
                key=normalized_key,
                content_type=next_content_type,
                mime_type=next_mime_type,
                image_format=next_image_format,
            )
        return normalized_dict
    if isinstance(value, (list, tuple, set)):
        return [
            _normalize_tool_record_node(
                item,
                omit_media=omit_media,
            )
            for item in value
        ]
    if isinstance(value, bytes):
        return f"<bytes:{len(value)}>"
    if hasattr(value, "model_dump"):
        try:
            return _normalize_tool_record_node(
                value.model_dump(),
                omit_media=omit_media,
                key=key,
                content_type=content_type,
                mime_type=mime_type,
                image_format=image_format,
            )
        except Exception:
            return str(value)
    if hasattr(value, "__dict__"):
        try:
            return _normalize_tool_record_node(
                dict(value.__dict__),
                omit_media=omit_media,
                key=key,
                content_type=content_type,
                mime_type=mime_type,
                image_format=image_format,
            )
        except Exception:
            return str(value)
    return str(value)


def build_omitted_media_marker(
    value: str,
    *,
    content_type: str = "",
    mime_type: str = "",
    image_format: str = "",
) -> dict[str, Any]:
    approx_size = max(0, len(value) * 3 // 4)
    marker: dict[str, Any] = {
        "base64_omitted": True,
        "original_length": len(value),
        "approx_bytes": approx_size,
    }
    if content_type:
        marker["content_type"] = content_type
    if mime_type:
        marker["mime_type"] = mime_type
    if image_format:
        marker["image_format"] = image_format
    return marker


def _build_omitted_structured_content_marker(value: Any) -> dict[str, Any]:
    marker: dict[str, Any] = {
        "structured_content_omitted": True,
        "reason": "debug.record_tool_structured_content=false",
        "value_type": type(value).__name__,
    }
    if isinstance(value, Mapping):
        marker["top_level_keys"] = [str(key) for key in value.keys()]
    elif isinstance(value, (list, tuple, set)):
        marker["item_count"] = len(value)
    return marker


def build_tool_record_structured_content(value: Any) -> Any:
    """构造工具记录中的 structured_content 字段。"""

    if value is None:
        return None
    if not global_config.debug.record_tool_structured_content:
        return _build_omitted_structured_content_marker(value)
    return sanitize_tool_record_value(value)


def build_tool_record_payload(
    invocation: ToolInvocation,
    result: ToolExecutionResult,
    tool_spec: Optional[ToolSpec],
) -> dict[str, Any]:
    """构造统一工具落库数据。"""

    payload: dict[str, Any] = {
        "call_id": invocation.call_id,
        "session_id": invocation.session_id,
        "stream_id": invocation.stream_id,
        "arguments": sanitize_tool_record_value(invocation.arguments),
        "success": result.success,
        "content": result.content,
        "error_message": result.error_message,
        "history_content": result.get_history_content(),
        "structured_content": build_tool_record_structured_content(result.structured_content),
        "metadata": sanitize_tool_record_value(result.metadata),
        "stop_after_execution": result.stop_after_execution,
    }
    if tool_spec is not None:
        payload["provider_name"] = tool_spec.provider_name
        payload["provider_type"] = tool_spec.provider_type
        payload["description"] = tool_spec.description
        payload["title"] = tool_spec.title
    return payload
