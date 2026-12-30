"""Maisaka 内部上下文消息抽象。"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from io import BytesIO
from typing import Any, Dict, Optional, Sequence, Tuple
import base64
import hashlib
import threading
import uuid

from PIL import Image as PILImage, ImageOps

from src.chat.message_receive.message import SessionMessage
from src.common.data_models.message_component_data_model import (
    AtComponent,
    DictComponent,
    EmojiComponent,
    FileComponent,
    ForwardNodeComponent,
    ImageComponent,
    MessageSequence,
    ReplyComponent,
    StandardMessageComponents,
    TextComponent,
    VoiceComponent,
)
from src.common.utils.safe_image import open_safe_image
from src.llm_models.payload_content.context_item import (
    AssistantMessageItem,
    ContextItem,
    ContextItemBuilder,
    ContextItemMeta,
    ContextToolCall,
    FunctionCallOutputItem,
    ModelOutputItem,
    ProviderActivityItem,
    ProviderOpaqueItem,
    ReasoningItem,
    RoleType,
    SUPPORTED_IMAGE_FORMATS,
    get_item_text,
    get_response_tool_calls,
)
from src.llm_models.payload_content.tool_option import ToolCall
from src.maisaka.visual.deferred_images import VisualDataError, append_context_image, visual_byte_cache
from src.maisaka.visual.emoji_image_cache import emoji_image_cache

FORWARD_PREVIEW_LIMIT = 4
IMAGE_QUALITY_MAX_SIDE: Dict[str, int] = {"normal": 512, "high": 1024}
# 图片转码和缩图结果缓存条数；规划器每轮都会重建上下文，缓存可避免同一张图片被反复解码转码。
TRANSCODED_IMAGE_CACHE_SIZE = 16
# 以图片字节的 SHA-256 摘要及尺寸限制为键缓存结果，缓存键不长期持有原始图片字节；字典按插入顺序充当 LRU。
# 上下文也可能在 asyncio.to_thread 的工作线程中构建，读写需加锁。
_transcoded_image_cache: Dict[Tuple[str, Optional[int]], Tuple[str, str]] = {}
_transcoded_image_cache_lock = threading.Lock()


def _guess_image_format(image_bytes: bytes) -> Optional[str]:
    if not image_bytes:
        return None

    try:
        with open_safe_image(image_bytes) as image:
            return image.format.lower() if image.format else None
    except Exception:
        return None


def _transcode_first_frame_for_context(image_bytes: bytes, max_side: Optional[int] = None) -> Tuple[str, str]:
    """将图片首帧转码为上下文图片片段可接受的格式，返回 `(image_format, image_base64)`。

    首帧不含透明信息时编码为 JPEG（quality=95，与 `compress_messages` 一致）：MPO 本身就是 JPEG 容器，
    照片若转码为 PNG 会耗时数秒阻塞事件循环且体积膨胀数倍；仅含透明信息的首帧编码为 PNG 以保留透明度。
    结果由调用方按图片摘要缓存；无法解码的图片会直接抛出异常，不做静默跳过。
    """
    with open_safe_image(image_bytes) as image:
        # 多帧图片（如手机相机拍摄的 MPO）只取首帧主图。
        image.seek(0)
        # 转码结果不携带 EXIF 方向信息，先按 EXIF 方向摆正，避免照片转码后发生旋转。
        first_frame = ImageOps.exif_transpose(image)
        if max_side is not None:
            # 只改变本次模型输入，原始消息和磁盘图片保持不变；小图不放大。
            first_frame.thumbnail((max_side, max_side), PILImage.Resampling.LANCZOS)
        output_buffer = BytesIO()
        if first_frame.has_transparency_data:
            # 含透明信息（RGBA/LA，或带 transparency 的 P 等模式）时保留为 PNG，避免透明区域被填黑。
            if first_frame.mode not in {"RGBA", "LA"}:
                first_frame = first_frame.convert("RGBA")
            first_frame.save(output_buffer, format="PNG")
            transcoded_format = "png"
        else:
            # 照片等不透明图片编码为 JPEG：编码耗时和体积都远小于 PNG，不会长时间占住事件循环。
            if first_frame.mode not in {"RGB", "L"}:
                first_frame = first_frame.convert("RGB")
            first_frame.save(output_buffer, format="JPEG", quality=95)
            transcoded_format = "jpeg"
    return transcoded_format, base64.b64encode(output_buffer.getvalue()).decode("utf-8")


def _encode_image_for_context(
    image_bytes: bytes, image_format: str, max_side: Optional[int] = None
) -> Tuple[str, str]:
    """将图片编码为上下文图片片段可接受的 `(image_format, image_base64)`。

    未启用尺寸限制或尺寸未超限时，受支持的格式直接透传原始字节；其余格式取首帧转码为 JPEG（含透明信息时为 PNG）。
    超限图片等比例缩小，结果按图片摘要和尺寸限制放入容量为 `TRANSCODED_IMAGE_CACHE_SIZE` 的 LRU 缓存。
    """
    if image_format in SUPPORTED_IMAGE_FORMATS:
        if max_side is None:
            return image_format, base64.b64encode(image_bytes).decode("utf-8")
        with open_safe_image(image_bytes) as image:
            if max(image.size) <= max_side:
                return image_format, base64.b64encode(image_bytes).decode("utf-8")

    image_digest = hashlib.sha256(image_bytes).hexdigest()
    cache_key = (image_digest, max_side)
    with _transcoded_image_cache_lock:
        cached_result = _transcoded_image_cache.pop(cache_key, None)
        if cached_result is not None:
            # 重新插入到末尾，标记为最近使用。
            _transcoded_image_cache[cache_key] = cached_result
            return cached_result

    transcoded_result = _transcode_first_frame_for_context(image_bytes, max_side)
    with _transcoded_image_cache_lock:
        _transcoded_image_cache[cache_key] = transcoded_result
        while len(_transcoded_image_cache) > TRANSCODED_IMAGE_CACHE_SIZE:
            # 字典按插入顺序迭代，第一个键即最久未使用的条目。
            _transcoded_image_cache.pop(next(iter(_transcoded_image_cache)))
    return transcoded_result


def _encode_stored_emoji(component: EmojiComponent, *, limit_emoji_size: bool) -> Tuple[str, str]:
    """只在图片最终保留后读取表情字节。"""

    image_bytes = visual_byte_cache.load_kind(component.binary_hash, kind="emoji")
    if limit_emoji_size:
        part = emoji_image_cache.get(component.binary_hash, image_bytes)
        return part.image_format, part.image_base64
    image_format = _guess_image_format(image_bytes)
    if not image_format:
        raise VisualDataError(f"无法识别表情格式: {component.binary_hash}")
    return _encode_image_for_context(image_bytes, image_format)


def _append_emoji_component(
    builder: ContextItemBuilder,
    component: EmojiComponent,
    *,
    enable_visual_message: bool,
    limit_emoji_size: bool = False,
) -> bool:
    """将表情组件追加到 LLM 消息构建器。"""
    replacement_text = component.content.strip() or "[表情包]"
    if enable_visual_message and limit_emoji_size and component.binary_data:
        def encode_emoji() -> Tuple[str, str]:
            part = emoji_image_cache.get(component.binary_hash, component.binary_data)
            return part.image_format, part.image_base64

        append_context_image(builder, encode_emoji, replacement_text=replacement_text)
        return True

    if enable_visual_message and component.binary_hash and not component.binary_data:
        if not limit_emoji_size:
            builder.add_text_content("[消息类型]表情包")
        append_context_image(
            builder,
            lambda: _encode_stored_emoji(component, limit_emoji_size=limit_emoji_size),
            replacement_text=replacement_text,
        )
        return True

    if enable_visual_message and component.binary_data:
        def encode_raw_emoji() -> Tuple[str, str]:
            image_format = _guess_image_format(component.binary_data)
            if not image_format:
                raise VisualDataError(f"无法识别表情格式: {component.binary_hash}")
            return _encode_image_for_context(component.binary_data, image_format)

        builder.add_text_content("[消息类型]表情包")
        append_context_image(builder, encode_raw_emoji, replacement_text=replacement_text)
        return True

    builder.add_text_content(replacement_text)
    return True


def _append_image_component(
    builder: ContextItemBuilder,
    component: ImageComponent,
    *,
    enable_visual_message: bool,
    max_image_side: Optional[int] = None,
) -> bool:
    """将图片组件追加到 LLM 消息构建器。"""
    normalized_content = component.content.strip()
    replacement_text = normalized_content or "[图片]"
    if enable_visual_message and component.binary_hash and not component.binary_data:
        def encode_stored_image() -> Tuple[str, str]:
            image_bytes = visual_byte_cache.load_kind(component.binary_hash, kind="image")
            stored_format = _guess_image_format(image_bytes)
            if not stored_format:
                raise VisualDataError(f"无法识别图片格式: {component.binary_hash}")
            return _encode_image_for_context(image_bytes, stored_format, max_image_side)

        append_context_image(builder, encode_stored_image, replacement_text=replacement_text)
        return True

    if enable_visual_message and component.binary_data:
        def encode_raw_image() -> Tuple[str, str]:
            image_format = _guess_image_format(component.binary_data)
            if not image_format:
                raise VisualDataError(f"无法识别图片格式: {component.binary_hash}")
            return _encode_image_for_context(component.binary_data, image_format, max_image_side)

        append_context_image(builder, encode_raw_image, replacement_text=replacement_text)
        return True

    if normalized_content:
        builder.add_text_content(normalized_content)
        return True

    builder.add_text_content("[图片，识别中.....]")
    return True


def _render_at_component_text(component: AtComponent) -> str:
    """灏?AtComponent 娓叉煋涓烘枃鏈舰寮忋€?"""

    target_name = component.target_user_cardname or component.target_user_nickname or component.target_user_id
    return f"@{target_name}".strip()


def _append_at_component(builder: ContextItemBuilder, component: AtComponent) -> bool:
    """灏?@ 缁勪欢杞崲涓烘枃鏈苟鍐欏叆 LLM 娑堟伅銆?"""

    rendered_text = _render_at_component_text(component)
    if not rendered_text:
        return False

    builder.add_text_content(rendered_text)
    return True


def contains_complex_message(message_sequence: MessageSequence) -> bool:
    """判断消息序列中是否包含需要通过转发浏览工具展开的组件。"""

    return any(isinstance(component, ForwardNodeComponent) for component in message_sequence.components)


def build_full_complex_message_content_from_sequence(
    message_sequence: MessageSequence,
    path: Sequence[int] = (),
) -> str:
    """从消息组件序列按路径构造转发消息当前层级的文本内容。"""

    return _build_complex_message_full_text(message_sequence, path)


def _prepare_unresolved_visual_components(components: Sequence[StandardMessageComponents]) -> bool:
    """检查转发消息内是否存在需要补充识图文本的图片或表情。"""

    found_unresolved = False
    for component in components:
        if isinstance(component, ImageComponent):
            normalized_content = component.content.strip()
            if normalized_content in {"[image]", "[图片，识别中.....]"}:
                component.content = ""
                normalized_content = ""
            if not normalized_content and component.binary_data:
                found_unresolved = True
            continue

        if isinstance(component, EmojiComponent):
            normalized_content = component.content.strip()
            if normalized_content in {"[emoji]", "[表情包]"}:
                component.content = ""
                normalized_content = ""
            if not normalized_content and component.binary_data:
                found_unresolved = True
            continue

        if isinstance(component, ForwardNodeComponent):
            for forward_component in component.forward_components:
                if _prepare_unresolved_visual_components(forward_component.content):
                    found_unresolved = True

    return found_unresolved


def _build_complex_message_full_text(message_sequence: MessageSequence, path: Sequence[int]) -> str:
    """构造转发消息浏览工具返回的当前层级文本。"""

    root_components = [
        component for component in message_sequence.components if isinstance(component, ForwardNodeComponent)
    ]
    if path:
        target_component = _resolve_forward_component(root_components, path)
        return _build_forward_full_text(target_component, tuple(path))

    return "\n".join(
        _build_forward_full_text(component, (index,)) for index, component in enumerate(root_components)
    ).strip()


def _resolve_forward_component(
    root_components: Sequence[ForwardNodeComponent],
    path: Sequence[int],
) -> ForwardNodeComponent:
    """根据转发组件路径定位需要展开的节点。"""

    current_components = list(root_components)
    current_component: ForwardNodeComponent | None = None
    for depth, component_index in enumerate(path):
        if component_index < 0 or component_index >= len(current_components):
            raise ValueError(f"转发消息路径无效：第 {depth + 1} 级索引 {component_index} 超出范围。")
        current_component = current_components[component_index]
        current_components = _collect_nested_forward_components(current_component)

    if current_component is None:
        raise ValueError("转发消息路径不能为空。")
    return current_component


def _collect_nested_forward_components(component: ForwardNodeComponent) -> list[ForwardNodeComponent]:
    """按消息顺序收集当前层级直接包含的嵌套转发组件。"""

    return [
        nested_component
        for node in component.forward_components
        for nested_component in node.content
        if isinstance(nested_component, ForwardNodeComponent)
    ]


def _build_forward_full_text(component: ForwardNodeComponent, path: tuple[int, ...]) -> str:
    """构造合并转发消息的当前层级文本。"""

    forward_lines = ["【合并转发消息:"]
    nested_component_index = 0
    for node in component.forward_components:
        sender_name = node.user_cardname or node.user_nickname or node.user_id or "未知用户"
        content, nested_component_index = _render_components_for_browser(
            node.content,
            path,
            nested_component_index,
        )
        forward_lines.append(f"【{sender_name}】: {content or '[空消息]'}")
    forward_lines.append("】")
    return "\n".join(forward_lines)


def _render_components_for_browser(
    components: Sequence[StandardMessageComponents],
    parent_path: tuple[int, ...],
    nested_component_index: int,
) -> tuple[str, int]:
    """渲染当前层级组件，并为嵌套转发提供下一次展开路径。"""

    rendered_parts: list[str] = []
    for component in components:
        if isinstance(component, ForwardNodeComponent):
            nested_path = [*parent_path, nested_component_index]
            rendered_parts.append(
                f"[嵌套转发消息，path={nested_path}，可再次调用 view_forward_message 展开]"
            )
            nested_component_index += 1
            continue

        rendered_text = _render_component_for_prompt(component)
        normalized_text = _normalize_inline_text(rendered_text)
        if normalized_text:
            rendered_parts.append(normalized_text)

    return " ".join(rendered_parts).strip(), nested_component_index


def _build_complex_message_prompt_text(message_sequence: MessageSequence) -> str:
    """将转发消息转换为适合注入 Prompt 的摘要文本。"""

    prompt_parts: list[str] = []
    for component in message_sequence.components:
        rendered_text = _render_component_for_prompt(component)
        if rendered_text:
            prompt_parts.append(rendered_text)
    return "\n".join(part for part in prompt_parts if part).strip()


def _render_component_for_prompt(component: StandardMessageComponents) -> str:
    """将单个组件渲染为 Prompt 文本。"""

    if isinstance(component, TextComponent):
        return (component.text or "").strip()

    if isinstance(component, ImageComponent):
        return component.content.strip() if component.content else "[图片，识别中.....]"

    if isinstance(component, EmojiComponent):
        return component.content.strip() if component.content else "[表情包]"

    if isinstance(component, VoiceComponent):
        return component.content.strip() if component.content else "[语音消息]"

    if isinstance(component, FileComponent):
        return component.to_plain_text()

    if isinstance(component, AtComponent):
        return _render_at_component_text(component)

    if isinstance(component, ReplyComponent):
        return ""

    if isinstance(component, ForwardNodeComponent):
        return _build_forward_preview_block(component)

    if isinstance(component, DictComponent):
        raw_type = component.data.get("type") if isinstance(component.data, dict) else None
        if isinstance(raw_type, str) and raw_type.strip():
            return f"[{raw_type.strip()}消息]"
        return "[非标准消息]"

    return ""


def _build_forward_preview_block(component: ForwardNodeComponent) -> str:
    """构造转发消息的预览块。"""

    preview_lines = ["[消息类型]转发消息", f"预览前{FORWARD_PREVIEW_LIMIT}条："]
    preview_nodes = component.forward_components[:FORWARD_PREVIEW_LIMIT]

    for node in preview_nodes:
        sender_name = node.user_cardname or node.user_nickname or node.user_id or "未知用户"
        content = _render_components_inline(node.content) or "[空消息]"
        preview_lines.append(f"{sender_name}：{content}")

    total_count = len(component.forward_components)
    if total_count > FORWARD_PREVIEW_LIMIT:
        preview_lines.append("......")
        preview_lines.append(f"共{total_count}条，可以使用 view_forward_message 查看完整转发内容。")

    return "\n".join(preview_lines).strip()


def _render_components_inline(components: Sequence[StandardMessageComponents]) -> str:
    """将组件序列压缩为单行预览文本。"""

    rendered_parts: list[str] = []
    for component in components:
        if isinstance(component, ForwardNodeComponent):
            rendered_parts.append("[转发消息]")
            continue

        rendered_text = _render_component_for_prompt(component)
        normalized_text = _normalize_inline_text(rendered_text)
        if normalized_text:
            rendered_parts.append(normalized_text)

    return " ".join(rendered_parts).strip()


def _normalize_inline_text(text: str) -> str:
    """将多行文本压缩为适合预览的一行。"""

    return " ".join((text or "").split()).strip()


def _build_item_from_sequence(
    message_sequence: MessageSequence,
    fallback_text: str,
    *,
    enable_visual_message: bool = True,
    limit_emoji_size: bool = False,
    max_image_side: Optional[int] = None,
    meta: ContextItemMeta | None = None,
) -> Optional[ContextItem]:
    """根据消息片段构造统一 Context Item。"""
    builder = ContextItemBuilder().set_role(RoleType.User)
    if meta is not None:
        builder.set_meta(meta)

    has_content = False
    for component in message_sequence.components:
        if isinstance(component, TextComponent):
            if component.text.strip():
                builder.add_text_content(component.text)
                has_content = True
            continue

        if isinstance(component, EmojiComponent):
            has_content = (
                _append_emoji_component(
                    builder,
                    component,
                    enable_visual_message=enable_visual_message,
                    limit_emoji_size=limit_emoji_size,
                )
                or has_content
            )
            continue

        if isinstance(component, ImageComponent):
            has_content = (
                _append_image_component(
                    builder,
                    component,
                    enable_visual_message=enable_visual_message,
                    max_image_side=max_image_side,
                )
                or has_content
            )
            continue

        if isinstance(component, VoiceComponent):
            voice_text = component.content.strip() if component.content else "[语音消息]"
            builder.add_text_content(voice_text)
            has_content = True
            continue

        if isinstance(component, FileComponent):
            builder.add_text_content(component.to_plain_text())
            has_content = True
            continue

        if isinstance(component, AtComponent):
            has_content = _append_at_component(builder, component) or has_content
            continue

    if not has_content and fallback_text.strip():
        builder.add_text_content(fallback_text)
        has_content = True

    if not has_content:
        return None
    return builder.build()


class ReferenceMessageType(str, Enum):
    """参考消息类型。"""

    CONTEXT_RESTORE = "context_restore"
    CUSTOM = "custom"
    JARGON = "jargon"
    MEMORY = "memory"
    TOOL_HINT = "tool_hint"


class LLMContextMessage(ABC):
    """Maisaka 内部用于组织 LLM 上下文的统一消息抽象。"""

    timestamp: datetime

    @property
    def received_at(self) -> Optional[datetime]:
        """返回真实入站接收时间；生成的上下文和未知历史不伪造接收时刻。"""
        return None

    @property
    @abstractmethod
    def role(self) -> str:
        """返回 LLM 消息角色。"""

    @property
    @abstractmethod
    def processed_plain_text(self) -> str:
        """返回可读的纯文本内容。"""

    @property
    def count_in_context(self) -> bool:
        """是否计入真实收发消息条数；内部上下文默认不计数。"""
        return False

    @property
    def source(self) -> str:
        """返回消息来源。"""
        return self.__class__.__name__

    @abstractmethod
    def to_context_item(self, enable_visual_message: bool = True) -> ContextItem | None:
        """转换为唯一的统一 Context Item；没有模型上下文内容时返回 None。"""

    def consume_once(self) -> bool:
        """消费一次生命周期，返回是否继续保留。"""
        return True


@dataclass(slots=True)
class ContentContextMessage(LLMContextMessage):
    """以 user 角色传给模型的图文内容；不表示内容来自 IM。"""

    raw_message: MessageSequence
    visible_text: str
    timestamp: datetime
    message_id: Optional[str] = None
    source_kind: str = "user"
    context_item_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def media_sequence(self) -> MessageSequence:
        """提供需要识别或刷新的原始媒体组件。"""
        return self.raw_message

    async def expand_forward_content(self, path: Sequence[int]) -> str:
        """内部图文直接展开现有组件。"""
        return build_full_complex_message_content_from_sequence(self.media_sequence, path)

    def render_visible_text(self, *, include_reply_components: bool = True) -> str:
        """返回用于展示的内容；内部上下文使用自己的可见文本。"""
        return self.visible_text

    @property
    def role(self) -> str:
        return RoleType.User.value

    @property
    def processed_plain_text(self) -> str:
        return self.visible_text

    @property
    def source(self) -> str:
        return self.source_kind

    def to_context_item(
        self, enable_visual_message: bool = True, *, limit_emoji_size: bool = False,
        max_image_side: Optional[int] = None,
    ) -> ContextItem | None:
        return _build_item_from_sequence(
            self.raw_message,
            self.processed_plain_text,
            enable_visual_message=enable_visual_message,
            limit_emoji_size=limit_emoji_size,
            max_image_side=max_image_side,
            meta=ContextItemMeta.create(item_id=self.context_item_id, timestamp=self.timestamp),
        )


@dataclass(slots=True)
class InternalContextMessage(ContentContextMessage):
    """内部生成或插件插入的上下文，不占据真实 IM 消息位置。"""

    source_kind: str = "internal"
    current_cycle_only: bool = False

    def consume_once(self) -> bool:
        """仅供当前回合使用的内部提示在回合结束后移除。"""
        return not self.current_cycle_only


@dataclass(slots=True)
class ToolResultMediaMessage(InternalContextMessage):
    """工具返回的媒体，显式关联所属调用，不从消息编号解析归属。"""

    tool_call_id: str = field(kw_only=True)
    session_id: str = ""
    source_kind: str = "tool_result_media"

    def __post_init__(self) -> None:
        if not self.tool_call_id.strip():
            raise ValueError("工具媒体必须关联有效的调用 ID")


@dataclass(slots=True)
class SessionBackedMessage(ContentContextMessage):
    """真实接收或发送的 IM 消息，必须保留原始消息与消息编号。"""

    original_message: SessionMessage = field(kw_only=True)

    def __post_init__(self) -> None:
        if self.original_message is None or not self.message_id:
            raise ValueError("真实 IM 上下文必须具有原始消息和消息编号")

    @property
    def count_in_context(self) -> bool:
        """用户与麦麦实际收发的每条 IM 消息各计一条。"""
        return True

    @property
    def received_at(self) -> Optional[datetime]:
        return self.original_message.received_at

    @property
    def media_sequence(self) -> MessageSequence:
        return self.original_message.raw_message

    async def expand_forward_content(self, path: Sequence[int]) -> str:
        """真实 IM 转发先完成未解析媒体的分析，再展开请求的层级。"""
        if _prepare_unresolved_visual_components(self.media_sequence.components):
            await self.original_message.process(enable_heavy_media_analysis=True, enable_voice_transcription=False)
        return build_full_complex_message_content_from_sequence(self.media_sequence, path)

    def render_visible_text(self, *, include_reply_components: bool = True) -> str:
        from .history import build_session_message_visible_text

        return build_session_message_visible_text(self.original_message, include_reply_components=include_reply_components)

    @classmethod
    def from_session_message(
        cls,
        session_message: SessionMessage,
        *,
        raw_message: MessageSequence,
        visible_text: str,
        source_kind: str = "user",
    ) -> "SessionBackedMessage":
        """从真实 SessionMessage 构造上下文消息。"""
        return cls(
            raw_message=raw_message,
            visible_text=visible_text,
            timestamp=session_message.timestamp,
            message_id=session_message.message_id,
            original_message=session_message,
            source_kind=source_kind,
        )


@dataclass(slots=True)
class ComplexSessionMessage(SessionBackedMessage):
    """复杂消息上下文消息。"""

    prompt_text: str = ""
    complex_message_type: str = "forward"

    @property
    def source(self) -> str:
        return f"{self.source_kind}:{self.complex_message_type}"

    def to_context_item(
        self, enable_visual_message: bool = True, *, limit_emoji_size: bool = False,
        max_image_side: Optional[int] = None,
    ) -> ContextItem | None:
        del enable_visual_message, limit_emoji_size, max_image_side
        message_sequence = MessageSequence([TextComponent(self.prompt_text)])
        return _build_item_from_sequence(
            message_sequence,
            self.prompt_text,
            meta=ContextItemMeta.create(item_id=self.context_item_id, timestamp=self.timestamp),
        )

    @classmethod
    def from_complex_session_message(
        cls,
        session_message: SessionMessage,
        *,
        planner_prefix: str,
        visible_text: str,
        source_kind: str = "user",
    ) -> Optional["ComplexSessionMessage"]:
        """从真实 SessionMessage 构造复杂消息上下文消息。"""

        prompt_text = _build_complex_message_prompt_text(session_message.raw_message)
        if not prompt_text:
            return None

        return cls(
            raw_message=session_message.raw_message,
            visible_text=visible_text,
            timestamp=session_message.timestamp,
            message_id=session_message.message_id,
            original_message=session_message,
            source_kind=source_kind,
            prompt_text=f"{planner_prefix}{prompt_text}",
        )


@dataclass(slots=True)
class ReferenceMessage(LLMContextMessage):
    """参考消息。"""

    content: str
    timestamp: datetime
    reference_type: ReferenceMessageType = ReferenceMessageType.CUSTOM
    remaining_uses_value: Optional[int] = 1
    display_prefix: str = "[参考消息]"
    context_item_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    jargon_entries: tuple[tuple[str, str], ...] = ()

    @property
    def role(self) -> str:
        return RoleType.User.value

    @property
    def processed_plain_text(self) -> str:
        return f"{self.display_prefix}\n{self.content}".strip()

    @property
    def count_in_context(self) -> bool:
        return False

    @property
    def source(self) -> str:
        return self.reference_type.value

    def to_context_item(self, enable_visual_message: bool = True) -> ContextItem | None:
        del enable_visual_message
        message_sequence = MessageSequence([TextComponent(self.processed_plain_text)])
        return _build_item_from_sequence(
            message_sequence,
            self.processed_plain_text,
            meta=ContextItemMeta.create(item_id=self.context_item_id, timestamp=self.timestamp),
        )

    def consume_once(self) -> bool:
        if self.remaining_uses_value is None:
            return True

        self.remaining_uses_value -= 1
        return self.remaining_uses_value > 0


@dataclass(slots=True)
class ReplyDeliveryFailureMessage(ReferenceMessage):
    """被动回复的投递失败回执，仅在完全未送达且明确被拒时保留重发目标。"""

    blocked_reply_target_id: Optional[str] = field(kw_only=True)


@dataclass(slots=True)
class WaitCompletedMessage(ReferenceMessage):
    """回复后的等待完成提醒，延续原思考轮但不重复生成 reply 工具回执。"""

    logical_turn_id: str = field(kw_only=True)


@dataclass(slots=True)
class ModelOutputContextMessage(LLMContextMessage):
    """单个模型输出 Item 的 MaiSaka 历史条目。"""

    output_item: ModelOutputItem
    source_kind: str = "assistant"
    timestamp: datetime = field(init=False)

    def __post_init__(self) -> None:
        self.timestamp = self.output_item.meta.timestamp

    @property
    def content(self) -> str:
        if not isinstance(self.output_item, AssistantMessageItem):
            return ""
        return get_item_text(self.output_item)

    @property
    def tool_call_refs(self) -> list[ContextToolCall]:
        """返回免参数解码的工具调用引用列表。"""

        return list(get_response_tool_calls((self.output_item,)))

    @property
    def tool_calls(self) -> list[ToolCall]:
        return [
            ToolCall(
                call_id=tool_call.call_id,
                func_name=tool_call.func_name,
                args=tool_call.materialize_args(),
                extra_content=tool_call.materialize_extra_content(),
            )
            for tool_call in self.tool_call_refs
        ]

    @property
    def role(self) -> str:
        if isinstance(self.output_item, ReasoningItem):
            return "reasoning"
        if isinstance(self.output_item, ProviderActivityItem):
            return "provider_activity"
        if isinstance(self.output_item, ProviderOpaqueItem):
            return "provider_opaque"
        return RoleType.Assistant.value

    @property
    def processed_plain_text(self) -> str:
        return get_item_text(self.output_item)

    @property
    def count_in_context(self) -> bool:
        return False

    @property
    def source(self) -> str:
        return self.source_kind

    def to_context_item(self, enable_visual_message: bool = True) -> ContextItem:
        del enable_visual_message
        return self.output_item


def build_model_output_context_messages(
    output_items: Sequence[ModelOutputItem],
    *,
    source_kind: str = "assistant",
) -> list[ModelOutputContextMessage]:
    """把模型输出按 Item 粒度写入 MaiSaka 历史，不创建响应级容器。"""

    return [ModelOutputContextMessage(output_item=item, source_kind=source_kind) for item in output_items]


@dataclass(slots=True)
class ToolResultMessage(LLMContextMessage):
    """工具返回结果消息。"""

    content: str
    timestamp: datetime
    tool_call_id: str
    logical_turn_id: str
    tool_name: str = ""
    success: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)
    context_item_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def __post_init__(self) -> None:
        if not self.tool_call_id.strip():
            raise ValueError("工具结果的调用 ID 不能为空")
        if not self.logical_turn_id or not self.logical_turn_id.strip():
            raise ValueError(f"工具结果必须具有 logical_turn_id: {self.tool_call_id}")

    @property
    def role(self) -> str:
        return RoleType.Tool.value

    @property
    def processed_plain_text(self) -> str:
        return self.content

    @property
    def count_in_context(self) -> bool:
        return False

    @property
    def source(self) -> str:
        return self.tool_name or "tool"

    def to_context_item(self, enable_visual_message: bool = True) -> ContextItem:
        del enable_visual_message
        return FunctionCallOutputItem(
            meta=ContextItemMeta.create(
                item_id=self.context_item_id,
                logical_turn_id=self.logical_turn_id,
                timestamp=self.timestamp,
            ),
            call_id=self.tool_call_id,
            output=self.content,
            tool_name=self.tool_name,
            success=self.success,
        )


def build_context_items_from_history_entry(
    context_message: LLMContextMessage,
    *,
    enable_visual_message: bool = True,
    limit_emoji_size: bool = False,
    max_image_side: Optional[int] = None,
) -> tuple[ContextItem, ...]:
    """将 Maisaka 历史条目转换为发给 LLM 的统一 Context Items。"""

    # 尺寸限制由 planner/replyer 显式启用，其他已有调用保持原来的图片策略。
    if isinstance(context_message, ContentContextMessage) and (limit_emoji_size or max_image_side is not None):
        item = context_message.to_context_item(
            enable_visual_message=enable_visual_message,
            limit_emoji_size=limit_emoji_size,
            max_image_side=max_image_side,
        )
    else:
        item = context_message.to_context_item(enable_visual_message=enable_visual_message)
    return (item,) if item is not None else ()


def has_llm_context_content(
    messages: LLMContextMessage | Sequence[LLMContextMessage],
) -> bool:
    """判断消息能否进入模型上下文。只检查文本和组件类型，不解码图片。"""

    if isinstance(messages, LLMContextMessage):
        return _message_has_llm_context_content(messages)
    return any(_message_has_llm_context_content(message) for message in messages)


def _message_has_llm_context_content(message: LLMContextMessage) -> bool:
    if isinstance(message, ComplexSessionMessage):
        return bool(message.prompt_text.strip())
    if isinstance(message, (ModelOutputContextMessage, ToolResultMessage)):
        return True
    if isinstance(message, ReferenceMessage):
        return bool(message.processed_plain_text.strip())
    if isinstance(message, ContentContextMessage):
        return _sequence_has_llm_context_content(message.raw_message, message.processed_plain_text)
    return bool(message.processed_plain_text.strip())


def _sequence_has_llm_context_content(message_sequence: MessageSequence, fallback_text: str) -> bool:
    for component in message_sequence.components:
        if isinstance(component, TextComponent):
            if component.text.strip():
                return True
            continue
        if isinstance(component, (EmojiComponent, ImageComponent, VoiceComponent, FileComponent)):
            return True
        if isinstance(component, AtComponent):
            target_name = (
                component.target_user_cardname or component.target_user_nickname or component.target_user_id
            )
            if f"@{target_name}".strip():
                return True
    return bool(fallback_text.strip())
