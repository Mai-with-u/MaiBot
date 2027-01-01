"""模型请求图片的尺寸限制与长截图分段。"""

from collections import OrderedDict
from dataclasses import replace
from io import BytesIO
from threading import Lock
from typing import List, Sequence, Tuple

from PIL import Image, ImageOps, UnidentifiedImageError

import base64
import binascii
import hashlib
import math
import struct

from src.common.logger import get_logger
from src.common.utils.safe_image import open_safe_image
from src.llm_models.payload_content.context_item import (
    AssistantMessageItem,
    ContextContentPart,
    ContextImagePart,
    ContextItem,
    ContextTextPart,
    SystemMessageItem,
    UserMessageItem,
)

MODEL_IMAGE_MAX_SIDE = 8000
MODEL_IMAGE_SPLIT_RATIO = 3
MODEL_IMAGE_OVERLAP = 24
MODEL_IMAGE_MAX_SEGMENTS = 16
_IMAGE_HEADER_B64_CHARS = 512
_IMAGE_PART_CACHE_MAX = 128
_BYTES_PER_MIB = 1024 * 1024
_IMAGE_OMITTED_TEXT = "[图片因模型数量限制已省略]"
_PASSTHROUGH_FORMATS = {"jpeg", "png", "webp"}
_ImageCacheKey = Tuple[str, str, int, int]
_image_part_cache: "OrderedDict[_ImageCacheKey, Tuple[Tuple[ContextImagePart, ...], int]]" = OrderedDict()
_image_part_cache_bytes = 0
_image_part_cache_lock = Lock()
logger = get_logger("model_image_normalizer")


def _resize_image(image: Image.Image, scale: float) -> Image.Image:
    """保持比例缩放图片，并保证极窄图片仍有至少一个像素。"""
    return image.resize(
        (max(1, int(image.width * scale)), max(1, int(image.height * scale))),
        Image.Resampling.LANCZOS,
    )


def _fast_digest(image_base64: str) -> str:
    return hashlib.blake2b(image_base64.encode("utf-8"), digest_size=16).hexdigest()


def _parts_base64_bytes(parts: Sequence[ContextImagePart]) -> int:
    """按条目中全部切片实际保留的 Base64 字符长度累计字节占用。"""
    return sum(len(part.image_base64) for part in parts)


def _image_part_cache_max_bytes() -> int:
    from src.config.config import global_config

    return max(0, int(global_config.visual.image_normalizer_cache_max_mb)) * _BYTES_PER_MIB


def _evict_cache_locked(max_bytes: int) -> None:
    global _image_part_cache_bytes
    if max_bytes <= 0:
        _image_part_cache.clear()
        _image_part_cache_bytes = 0
        return
    while _image_part_cache and (
        len(_image_part_cache) > _IMAGE_PART_CACHE_MAX or _image_part_cache_bytes > max_bytes
    ):
        _, (_, evicted_bytes) = _image_part_cache.popitem(last=False)
        _image_part_cache_bytes -= evicted_bytes


def _cache_get(key: _ImageCacheKey) -> List[ContextImagePart] | None:
    max_bytes = _image_part_cache_max_bytes()
    with _image_part_cache_lock:
        if max_bytes <= 0:
            _evict_cache_locked(0)
            return None
        if _image_part_cache_bytes > max_bytes:
            _evict_cache_locked(max_bytes)
        cached = _image_part_cache.get(key)
        if cached is None:
            return None
        _image_part_cache.move_to_end(key)
        return list(cached[0])


def _cache_put(key: _ImageCacheKey, parts: List[ContextImagePart]) -> List[ContextImagePart]:
    global _image_part_cache_bytes
    max_bytes = _image_part_cache_max_bytes()
    entry_bytes = _parts_base64_bytes(parts)
    with _image_part_cache_lock:
        if max_bytes <= 0:
            _evict_cache_locked(0)
            return parts
        existing = _image_part_cache.pop(key, None)
        if existing is not None:
            _image_part_cache_bytes -= existing[1]
        if entry_bytes > max_bytes:
            # 单项超出总预算时直接返回并跳过缓存，避免挤掉其他已缓存条目。
            _evict_cache_locked(max_bytes)
            return parts
        _image_part_cache[key] = (tuple(parts), entry_bytes)
        _image_part_cache_bytes += entry_bytes
        _evict_cache_locked(max_bytes)
    return parts


def _decode_header_bytes(image_base64: str) -> bytes | None:
    sample = image_base64[:_IMAGE_HEADER_B64_CHARS]
    if not sample:
        return None
    sample += "=" * ((-len(sample)) % 4)
    try:
        return base64.b64decode(sample, validate=False)
    except (binascii.Error, ValueError):
        return None


def _jpeg_size(header: bytes) -> Tuple[int, int] | None:
    if len(header) < 4 or not header.startswith(b"\xff\xd8"):
        return None
    offset = 2
    while offset + 8 < len(header):
        if header[offset] != 0xFF:
            return None
        while offset < len(header) and header[offset] == 0xFF:
            offset += 1
        if offset >= len(header):
            return None
        marker = header[offset]
        offset += 1
        if marker == 0x01 or 0xD0 <= marker <= 0xD9:
            continue
        if offset + 2 > len(header):
            return None
        segment_length = struct.unpack(">H", header[offset : offset + 2])[0]
        if segment_length < 2:
            return None
        if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}:
            if offset + 7 > len(header):
                return None
            height, width = struct.unpack(">HH", header[offset + 3 : offset + 7])
            if width <= 0 or height <= 0:
                return None
            return width, height
        offset += segment_length
    return None


def _is_animated_image(image: Image.Image) -> bool:
    """安全判断 Pillow 图像是否为动图（JPEG/BMP 等子类不定义 is_animated 属性）。"""
    return bool(getattr(image, "is_animated", False))


def _passthrough_part(part: ContextImagePart, detected_format: str) -> ContextImagePart:
    if part.normalized_image_format == detected_format:
        return part
    return ContextImagePart(detected_format, part.image_base64)


def _png_size(header: bytes) -> Tuple[int, int] | None:
    if len(header) < 33 or not header.startswith(b"\x89PNG\r\n\x1a\n") or header[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", header[16:24])
    if width <= 0 or height <= 0:
        return None
    # APNG 规范要求 acTL 必须出现在首个 IDAT 之前；未见到 IDAT 时保守交给 PIL 检查。
    offset = 8
    while offset + 8 <= len(header):
        chunk_len = struct.unpack(">I", header[offset : offset + 4])[0]
        chunk_type = header[offset + 4 : offset + 8]
        if chunk_type == b"acTL":
            return None
        if chunk_type == b"IDAT":
            return width, height
        offset += 12 + chunk_len
    return None


def _webp_size(header: bytes) -> Tuple[int, int] | None:
    if len(header) < 30 or header[0:4] != b"RIFF" or header[8:12] != b"WEBP":
        return None
    chunk = header[12:16]
    if chunk == b"VP8X":
        # VP8X 第 20 字节的 0x02 位表示动图 WebP，必须交给 PIL 抽取首帧。
        if header[20] & 0x02:
            return None
        width = 1 + int.from_bytes(header[24:27], "little")
        height = 1 + int.from_bytes(header[27:30], "little")
    elif chunk == b"VP8 " and header[23:26] == b"\x9d\x01\x2a":
        width = int.from_bytes(header[26:28], "little") & 0x3FFF
        height = int.from_bytes(header[28:30], "little") & 0x3FFF
    elif chunk == b"VP8L" and header[20] == 0x2F:
        bits = int.from_bytes(header[21:25], "little")
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
    else:
        return None
    if width <= 0 or height <= 0:
        return None
    return width, height


def _peek_image_header(image_base64: str) -> Tuple[str, int, int] | None:
    """只解码头部少量 base64 字符，识别未超尺寸的静态 JPEG/PNG/WebP。"""
    header = _decode_header_bytes(image_base64)
    if header is None:
        return None
    png_size = _png_size(header)
    if png_size is not None:
        return ("png", png_size[0], png_size[1])
    jpeg_size = _jpeg_size(header)
    if jpeg_size is not None:
        return ("jpeg", jpeg_size[0], jpeg_size[1])
    webp_size = _webp_size(header)
    if webp_size is not None:
        return ("webp", webp_size[0], webp_size[1])
    return None


def _within_limits(width: int, height: int, max_side: int, min_side: int) -> bool:
    return max(width, height) <= max_side and min(width, height) >= min_side


def _png_part_from_frame(frame: Image.Image) -> ContextImagePart:
    if frame.mode not in {"RGB", "RGBA"}:
        frame = frame.convert("RGBA")
    output = BytesIO()
    frame.save(output, format="PNG")
    return ContextImagePart("png", base64.b64encode(output.getvalue()).decode("ascii"))


def normalize_image_part(
    part: ContextImagePart,
    max_side: int = MODEL_IMAGE_MAX_SIDE,
    min_side: int = 1,
) -> List[ContextImagePart]:
    """按模型边长限制处理图片；长图按顺序分段，其他图片等比例缩放。

    超限动图使用首帧，PNG 等图片保留透明通道。尺寸合规的图片保持原始数据。
    """
    header = _peek_image_header(part.image_base64)
    if (
        header is not None
        and header[0] in _PASSTHROUGH_FORMATS
        and _within_limits(header[1], header[2], max_side, min_side)
    ):
        return [_passthrough_part(part, header[0])]

    cache_key = (_fast_digest(part.image_base64), part.normalized_image_format, max_side, min_side)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    try:
        image_bytes = base64.b64decode(part.image_base64, validate=True)
        image = open_safe_image(image_bytes)
    except (binascii.Error, ValueError, UnidentifiedImageError, OSError):
        # 无效图片仍交给原有客户端校验逻辑处理，尺寸处理不改变其既有行为。
        return [part]

    with image:
        detected = (image.format or "").upper()
        long_side, short_side = max(image.size), min(image.size)
        if detected == "GIF" or _is_animated_image(image):
            image.seek(0)
            frame = image.copy()
            if _within_limits(frame.width, frame.height, max_side, min_side):
                return _cache_put(cache_key, [_png_part_from_frame(frame)])

        if detected in {"JPEG", "PNG", "WEBP"} and _within_limits(long_side, short_side, max_side, min_side):
            return [_passthrough_part(part, detected.lower())]

        image.seek(0)
        frame = image.copy()
        overlap = min(MODEL_IMAGE_OVERLAP, max_side - 1)
        if long_side <= max_side or long_side / short_side <= MODEL_IMAGE_SPLIT_RATIO:
            scale = min(max(1.0, min_side / short_side), max_side / long_side)
            frame = _resize_image(frame, scale)
            segments = [frame]
        else:
            # 先约束短边和最大总长度，再裁剪，避免极长图片生成无界数量的图片。
            max_length = (
                max_side * MODEL_IMAGE_MAX_SEGMENTS
                - overlap * (MODEL_IMAGE_MAX_SEGMENTS - 1)
            )
            scale = min(1.0, max_side / short_side, max_length / long_side)
            if scale < 1.0:
                frame = _resize_image(frame, scale)
            long_side, short_side = max(frame.size), min(frame.size)
            segment_length = min(
                max_side,
                max(
                    short_side * MODEL_IMAGE_SPLIT_RATIO,
                    math.ceil(
                        (long_side + overlap * (MODEL_IMAGE_MAX_SEGMENTS - 1))
                        / MODEL_IMAGE_MAX_SEGMENTS
                    ),
                ),
            )
            segments: List[Image.Image] = []
            start = 0
            while start < long_side:
                end = min(start + segment_length, long_side)
                box = (0, start, frame.width, end) if frame.height >= frame.width else (start, 0, end, frame.height)
                segments.append(frame.crop(box))
                if end == long_side:
                    break
                start = end - overlap

        normalized_parts: List[ContextImagePart] = []
        image_format = "jpeg" if image.format == "JPEG" else "png"
        for segment in segments:
            if min(segment.size) < min_side:
                scale = min(min_side / min(segment.size), max_side / max(segment.size))
                segment = _resize_image(segment, scale)
                # 极端长宽比无法同时满足两端限制时，补边以保留完整内容。
                segment = ImageOps.expand(
                    segment,
                    border=(0, 0, max(0, min_side - segment.width), max(0, min_side - segment.height)),
                )
            if image_format == "jpeg":
                segment = segment.convert("RGB")
            elif segment.mode not in {"RGB", "RGBA", "L", "LA", "P", "I;16"}:
                segment = segment.convert("RGBA")
            output = BytesIO()
            if image_format == "jpeg":
                segment.save(output, format="JPEG", quality=95)
            else:
                segment.save(output, format="PNG")
            normalized_parts.append(
                ContextImagePart(image_format, base64.b64encode(output.getvalue()).decode("ascii"))
            )
        return _cache_put(cache_key, normalized_parts)


def _message_items_with_limited_images(items: List[ContextItem], max_images: int) -> List[ContextItem]:
    """先按数量丢掉更早的图片，避免对不会发送的历史图做解码。"""
    if not max_images:
        return items
    image_count = sum(
        isinstance(part, ContextImagePart)
        for item in items
        if isinstance(item, (SystemMessageItem, UserMessageItem, AssistantMessageItem))
        for part in item.parts
    )
    excess = image_count - max_images
    if excess <= 0:
        return items
    logger.info(f"请求图片数量 {image_count} 超过模型上限 {max_images}，保留最近 {max_images} 张图片")
    limited_items: List[ContextItem] = []
    for item in items:
        if excess <= 0 or not isinstance(item, (SystemMessageItem, UserMessageItem, AssistantMessageItem)):
            limited_items.append(item)
            continue
        parts: List[ContextContentPart] = []
        changed = False
        for part in item.parts:
            if isinstance(part, ContextImagePart) and excess > 0:
                parts.append(ContextTextPart(_IMAGE_OMITTED_TEXT))
                excess -= 1
                changed = True
            else:
                parts.append(part)
        if changed and isinstance(item, AssistantMessageItem):
            limited_items.append(replace(item, parts=tuple(parts), replay=None))
        elif changed:
            limited_items.append(replace(item, parts=tuple(parts)))
        else:
            limited_items.append(item)
    return limited_items


def normalize_context_images(
    items: List[ContextItem],
    max_images: int = 0,
    max_side: int = MODEL_IMAGE_MAX_SIDE,
    min_side: int = 1,
) -> List[ContextItem]:
    """先按数量截断，再规范化保留下来的图片，不修改共享的历史对象。"""
    if max_images < 0 or not 1 <= min_side <= max_side:
        raise ValueError("图片限制必须满足数量 >= 0，1 <= 最小边长 <= 最大边长")
    items = _message_items_with_limited_images(items, max_images)
    normalized_items: List[ContextItem] = []
    for item in items:
        if not isinstance(item, (SystemMessageItem, UserMessageItem, AssistantMessageItem)):
            normalized_items.append(item)
            continue
        parts: List[ContextContentPart] = []
        changed = False
        for part in item.parts:
            if isinstance(part, ContextImagePart):
                images = normalize_image_part(part, max_side, min_side)
                parts.extend(images)
                changed = changed or len(images) != 1 or images[0] is not part
            else:
                parts.append(part)
        if not changed:
            normalized_items.append(item)
        elif isinstance(item, AssistantMessageItem):
            # 修改正文后，原始 Provider 回放片段已失效，不能绕过尺寸限制重发原图。
            normalized_items.append(replace(item, parts=tuple(parts), replay=None))
        else:
            normalized_items.append(replace(item, parts=tuple(parts)))
    # 切图后仍按模型张数上限保留最近片段；被提前丢掉的历史图不会进入这一步。
    return _message_items_with_limited_images(normalized_items, max_images)
