"""请求构建期间暂存图片编码任务，只编码最终保留的图片。

内部占位仅存在于同步构建作用域；返回请求前必须解析，不能交给序列化或模型客户端。
ContextVar 隔离并发构建，不改写历史消息、原始图片或公共 Context Item 协议。
"""

from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import wraps
from typing import Callable, Dict, List, Optional, ParamSpec, Tuple, TypeVar, Union

from PIL.Image import DecompressionBombError

import threading
import uuid

from src.common.utils.image_path import StoredImagePathError
from src.llm_models.payload_content.context_item import (
    AssistantMessageItem,
    ContextContentPart,
    ContextImagePart,
    ContextItem,
    ContextItemBuilder,
    ContextTextPart,
    SystemMessageItem,
    UserMessageItem,
)

P = ParamSpec("P")
R = TypeVar("R")
ImageEncoder = Callable[[], Tuple[str, str]]


class VisualDataError(ValueError):
    """视觉素材缺失或格式无法识别。"""


@dataclass(frozen=True)
class _PendingImage:
    encode: ImageEncoder
    replacement_text: str

    def resolve(self) -> Union[ContextImagePart, ContextTextPart]:
        try:
            image_format, image_base64 = self.encode()
        except (VisualDataError, StoredImagePathError, OSError, DecompressionBombError):
            return ContextTextPart(self.replacement_text)
        return ContextImagePart(image_format=image_format, image_base64=image_base64)


_pending_images: ContextVar[Optional[Dict[str, _PendingImage]]] = ContextVar("pending_context_images", default=None)


def append_context_image(
    builder: ContextItemBuilder, encode: ImageEncoder, *, replacement_text: str = "[图片]"
) -> None:
    """无构建作用域时保持立即编码；作用域内仅登记一次图片出现位置。"""
    task = _PendingImage(encode, replacement_text)
    pending = _pending_images.get()
    if pending is None:
        part = task.resolve()
        if isinstance(part, ContextTextPart):
            builder.add_text_content(part.text)
        else:
            builder.add_image_content(part.image_format, part.image_base64)
        return
    marker = f"deferred-image:{uuid.uuid4().hex}"
    pending[marker] = task
    builder.add_image_content("png", marker)


def transform_context_image(
    part: ContextImagePart,
    transform: Callable[[ContextImagePart], ContextImagePart],
) -> ContextImagePart:
    """对已编码图片立即变换；延迟图片将变换组合进编码任务，仍只处理最终保留项。"""
    pending = _pending_images.get()
    if pending is None or part.image_base64 not in pending:
        return transform(part)

    task = pending[part.image_base64]

    def encode_transformed() -> Tuple[str, str]:
        image_format, image_base64 = task.encode()
        transformed = transform(ContextImagePart(image_format, image_base64))
        return transformed.image_format, transformed.image_base64

    # 为变换结果创建独立任务，不改写原片段及其编码器；同图的不同尺寸可共存。
    marker = f"deferred-image:{uuid.uuid4().hex}"
    pending[marker] = replace(task, encode=encode_transformed)
    return replace(part, image_base64=marker)


def defer_context_image_encoding(
    select_items: Callable[[R], List[ContextItem]],
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """在现有构建/裁剪逻辑返回后解析保留图片，丢弃其他编码任务。

    select_items 必须返回构建函数新创建的请求列表；列表内的历史 Item 仍按不可变对象处理。
    既支持直接返回请求列表，也支持同时返回历史计数的规划器。
    """
    def decorate(build: Callable[P, R]) -> Callable[P, R]:
        @wraps(build)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
            pending: Dict[str, _PendingImage] = {}
            token = _pending_images.set(pending)
            try:
                result = build(*args, **kwargs)
            except BaseException:
                pending.clear()
                raise
            finally:
                _pending_images.reset(token)
            try:
                items = select_items(result)
                for index, item in enumerate(items):
                    if not isinstance(item, (SystemMessageItem, UserMessageItem, AssistantMessageItem)):
                        continue
                    parts: List[ContextContentPart] = []
                    changed = False
                    for part in item.parts:
                        if isinstance(part, ContextImagePart) and part.image_base64 in pending:
                            parts.append(pending[part.image_base64].resolve())
                            changed = True
                        else:
                            parts.append(part)
                    if changed:
                        items[index] = replace(item, parts=tuple(parts))
                return result
            finally:
                # 被裁掉的任务也可能引用大图片；不能让闭包跨请求保留。
                pending.clear()
        return wrapped
    return decorate


VISUAL_BYTE_CACHE_BUDGET = 64 * 1024 * 1024


class VisualByteCache:
    """按字节预算缓存读盘得到的图片和表情，避免历史全量驻留。"""

    def __init__(self, max_bytes: int = VISUAL_BYTE_CACHE_BUDGET) -> None:
        if max_bytes <= 0:
            raise ValueError("视觉字节缓存上限必须大于 0")
        self.max_bytes = max_bytes
        self._items: OrderedDict[str, bytes] = OrderedDict()
        self._total_bytes = 0
        self._lock = threading.Lock()

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    def get_or_load(self, key: str, loader: Callable[[], bytes]) -> bytes:
        """命中时直接返回；未命中时调用 loader，并在超过预算时淘汰最老项。"""

        with self._lock:
            cached = self._items.get(key)
            if cached is not None:
                self._items.move_to_end(key)
                return cached
        payload = bytes(loader())
        with self._lock:
            cached = self._items.get(key)
            if cached is not None:
                self._items.move_to_end(key)
                return cached
            self._items[key] = payload
            self._total_bytes += len(payload)
            self._evict_locked()
        return payload

    def load_kind(self, binary_hash: str, *, kind: str) -> bytes:
        """按图片或表情 hash 读取磁盘字节，并放入全局字节预算。"""

        normalized_hash = binary_hash.strip()
        if not normalized_hash:
            raise ValueError("视觉二进制 hash 不能为空")
        if kind not in {"image", "emoji"}:
            raise ValueError(f"未知视觉类型: {kind}")
        return self.get_or_load(
            f"{kind}:{normalized_hash}",
            lambda: _read_stored_visual_bytes(normalized_hash, kind=kind),
        )

    def _evict_locked(self) -> None:
        while self._total_bytes > self.max_bytes and len(self._items) > 1:
            _key, oldest = self._items.popitem(last=False)
            self._total_bytes -= len(oldest)
        if self._total_bytes > self.max_bytes and self._items:
            _key, only = self._items.popitem(last=False)
            self._total_bytes -= len(only)


def _read_stored_visual_bytes(binary_hash: str, *, kind: str) -> bytes:
    from sqlmodel import select

    from src.common.database.database import get_db_session
    from src.common.database.database_model import ImageType, Images
    from src.common.utils.image_path import resolve_stored_image_path

    image_type = ImageType.IMAGE if kind == "image" else ImageType.EMOJI
    with get_db_session(auto_commit=False) as session:
        statement = select(Images).filter_by(image_hash=binary_hash, image_type=image_type).limit(1)
        image_record = session.exec(statement).first()
        if image_record is None or image_record.no_file_flag:
            raise VisualDataError(f"无法通过 hash 加载视觉二进制数据: kind={kind} hash={binary_hash}")
        image_path = resolve_stored_image_path(image_record.full_path)
    return image_path.read_bytes()


visual_byte_cache = VisualByteCache()
