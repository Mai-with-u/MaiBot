"""MCP 结构化模型与转换工具。

负责在 MCP SDK 原始对象与主程序内部数据模型之间进行转换，
避免连接层和管理器层直接操作大量弱类型字段。
"""

from __future__ import annotations

from typing import Any, Optional

from src.core.tooling import ToolAnnotation, ToolContentItem, ToolIcon


def _dump_model_metadata(raw_value: Any) -> dict[str, Any]:
    """提取任意 MCP 模型对象中的元数据字典。

    Args:
        raw_value: MCP SDK 返回的原始对象。

    Returns:
        dict[str, Any]: 归一化后的元数据字典。
    """

    metadata = getattr(raw_value, "meta", None)
    if isinstance(metadata, dict):
        return dict(metadata)
    return {}


def build_tool_icon(raw_icon: Any) -> ToolIcon:
    """将 MCP 图标对象转换为统一图标模型。

    Args:
        raw_icon: MCP SDK 返回的图标对象。

    Returns:
        ToolIcon: 统一图标模型。
    """

    sizes_value = getattr(raw_icon, "sizes", None)
    sizes = [str(item) for item in sizes_value] if isinstance(sizes_value, list) else []
    return ToolIcon(
        src=str(getattr(raw_icon, "src", "") or ""),
        mime_type=str(getattr(raw_icon, "mimeType", "") or ""),
        sizes=sizes,
    )


def build_tool_annotation(raw_annotation: Any) -> Optional[ToolAnnotation]:
    """将 MCP 注解对象转换为统一注解模型。

    Args:
        raw_annotation: MCP SDK 返回的注解对象。

    Returns:
        Optional[ToolAnnotation]: 统一注解模型；无有效内容时返回 ``None``。
    """

    if raw_annotation is None:
        return None

    audience_value = getattr(raw_annotation, "audience", None)
    audience = [str(item) for item in audience_value] if isinstance(audience_value, list) else []
    priority_value = getattr(raw_annotation, "priority", None)
    priority = float(priority_value) if isinstance(priority_value, int | float) else None
    title = str(getattr(raw_annotation, "title", "") or "").strip()
    read_only = getattr(raw_annotation, "readOnlyHint", None)
    destructive = getattr(raw_annotation, "destructiveHint", None)
    idempotent = getattr(raw_annotation, "idempotentHint", None)
    open_world = getattr(raw_annotation, "openWorldHint", None)
    metadata = _dump_model_metadata(raw_annotation)

    if (
        not audience
        and priority is None
        and not title
        and read_only is None
        and destructive is None
        and idempotent is None
        and open_world is None
        and not metadata
    ):
        return None

    return ToolAnnotation(
        audience=audience,
        priority=priority,
        title=title,
        read_only=read_only if isinstance(read_only, bool) else None,
        destructive=destructive if isinstance(destructive, bool) else None,
        idempotent=idempotent if isinstance(idempotent, bool) else None,
        open_world=open_world if isinstance(open_world, bool) else None,
        metadata=metadata,
    )


def build_tool_content_item(raw_content: Any) -> ToolContentItem:
    """将 MCP 内容块转换为统一工具内容项。

    Args:
        raw_content: MCP SDK 返回的内容块对象。

    Returns:
        ToolContentItem: 统一工具内容项。
    """

    content_type = str(getattr(raw_content, "type", "") or "").strip().lower()
    annotation = build_tool_annotation(getattr(raw_content, "annotations", None))
    metadata = _dump_model_metadata(raw_content)

    if content_type == "text" or hasattr(raw_content, "text"):
        return ToolContentItem(
            content_type="text",
            text=str(getattr(raw_content, "text", "") or ""),
            annotation=annotation,
            metadata=metadata,
        )

    if content_type == "image":
        return ToolContentItem(
            content_type="image",
            data=str(getattr(raw_content, "data", "") or ""),
            mime_type=str(getattr(raw_content, "mimeType", "") or ""),
            annotation=annotation,
            metadata=metadata,
        )

    if content_type == "audio":
        return ToolContentItem(
            content_type="audio",
            data=str(getattr(raw_content, "data", "") or ""),
            mime_type=str(getattr(raw_content, "mimeType", "") or ""),
            annotation=annotation,
            metadata=metadata,
        )

    if content_type == "resource_link":
        return ToolContentItem(
            content_type="resource_link",
            uri=str(getattr(raw_content, "uri", "") or ""),
            name=str(getattr(raw_content, "name", "") or ""),
            description=str(getattr(raw_content, "description", "") or ""),
            mime_type=str(getattr(raw_content, "mimeType", "") or ""),
            annotation=annotation,
            metadata=metadata,
        )

    if content_type == "resource" or hasattr(raw_content, "resource"):
        resource = getattr(raw_content, "resource", None)
        resource_metadata = metadata | _dump_model_metadata(resource)
        return ToolContentItem(
            content_type="resource",
            text=str(getattr(resource, "text", "") or ""),
            data=str(getattr(resource, "blob", "") or ""),
            mime_type=str(getattr(resource, "mimeType", "") or ""),
            uri=str(getattr(resource, "uri", "") or ""),
            name=str(getattr(resource, "name", "") or ""),
            annotation=annotation,
            metadata=resource_metadata,
        )

    if hasattr(raw_content, "data"):
        return ToolContentItem(
            content_type="binary",
            data=str(getattr(raw_content, "data", "") or ""),
            mime_type=str(getattr(raw_content, "mimeType", "") or ""),
            annotation=annotation,
            metadata=metadata,
        )

    return ToolContentItem(
        content_type="unknown",
        text=str(raw_content),
        annotation=annotation,
        metadata=metadata,
    )


def build_tool_content_items(raw_contents: list[Any] | None) -> list[ToolContentItem]:
    """批量转换 MCP 内容块列表。

    Args:
        raw_contents: MCP SDK 返回的内容块列表。

    Returns:
        list[ToolContentItem]: 转换后的统一内容项列表。
    """

    if not raw_contents:
        return []
    return [build_tool_content_item(item) for item in raw_contents]
