"""提供 WebUI 聊天路由使用的消息序列化能力。"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import base64
import hashlib
import mimetypes

from src.common.data_models.message_component_data_model import (
    AtComponent,
    DictComponent,
    EmojiComponent,
    FileComponent,
    ForwardComponent,
    ForwardNodeComponent,
    ImageComponent,
    MessageSequence,
    ReplyComponent,
    StandardMessageComponents,
    TextComponent,
    VoiceComponent,
)
from src.common.logger import get_logger
from src.common.paths import get_instance_root
from src.common.utils.audio_format import detect_audio_format
from src.common.utils.image_path import StoredImagePathError, resolve_stored_image_path
from src.maisaka.monitor.voice_media import monitor_voice_url
from src.webui.services.voice_playback import silk_to_wav

logger = get_logger("webui.chat")

_MEDIA_BATCH_QUERY_SIZE = 450
_CORRUPT_MEDIA_PLACEHOLDERS: Dict[str, str] = {
    "image": "[图片]",
    "emoji": "[表情]",
    "voice": "[语音]",
}


def _corrupt_media_placeholder(segment_type: str, fallback_text: str) -> Dict[str, Any]:
    text = fallback_text.strip() if fallback_text else ""
    return {"type": "text", "data": text or _CORRUPT_MEDIA_PLACEHOLDERS.get(segment_type, "[媒体]")}


@dataclass
class _MediaBatchCache:
    """单次消息批序列化共享的媒体索引与去重编码结果。"""

    image_records: Dict[Tuple[Any, str], Any] = field(default_factory=dict)
    voice_paths: Dict[str, Path] = field(default_factory=dict)
    encoded_data_urls: Dict[Tuple[str, str], Optional[str]] = field(default_factory=dict)


def _collect_media_refs(
    components: Sequence[StandardMessageComponents],
    image_hashes_by_type: Dict[str, Set[str]],
    voice_hashes: Set[str],
) -> None:
    """递归收集批内缺失二进制内容的图片、表情与语音哈希。"""

    for component in components:
        if isinstance(component, ImageComponent):
            if not component.binary_data:
                normalized_hash = str(component.binary_hash or "").strip()
                if normalized_hash:
                    image_hashes_by_type.setdefault("IMAGE", set()).add(normalized_hash)
        elif isinstance(component, EmojiComponent):
            if not component.binary_data:
                normalized_hash = str(component.binary_hash or "").strip()
                if normalized_hash:
                    image_hashes_by_type.setdefault("EMOJI", set()).add(normalized_hash)
        elif isinstance(component, VoiceComponent):
            if not component.binary_data:
                normalized_hash = str(component.binary_hash or "").strip()
                if normalized_hash:
                    voice_hashes.add(normalized_hash)
        elif isinstance(component, ForwardNodeComponent):
            for item in component.forward_components:
                _collect_media_refs(item.content, image_hashes_by_type, voice_hashes)


def _build_media_batch_cache(message_sequences: Sequence[Optional[MessageSequence]]) -> _MediaBatchCache:
    """使用单次数据库会话按 IN 批量预取缺失媒体路径。"""

    image_hashes_by_type: Dict[str, Set[str]] = {}
    voice_hashes: Set[str] = set()
    for message_sequence in message_sequences:
        if message_sequence is not None and message_sequence.components:
            _collect_media_refs(message_sequence.components, image_hashes_by_type, voice_hashes)

    cache = _MediaBatchCache()
    if not image_hashes_by_type and not voice_hashes:
        return cache

    from sqlalchemy import and_, or_
    from sqlmodel import col, select

    from src.common.database.database import get_db_session
    from src.common.database.database_model import BinaryData, Images, ImageType

    def store_image_rows(rows: Sequence[Images]) -> None:
        for row in rows:
            key = (row.image_type, row.image_hash)
            existing = cache.image_records.get(key)
            if existing is None or (existing.no_file_flag and not row.no_file_flag):
                cache.image_records[key] = row

    with get_db_session(auto_commit=False) as db:
        total_image_hashes = sum(len(hashes) for hashes in image_hashes_by_type.values())
        if total_image_hashes > 0:
            if total_image_hashes <= _MEDIA_BATCH_QUERY_SIZE:
                clauses = [
                    and_(col(Images.image_type) == ImageType[type_name], col(Images.image_hash).in_(sorted(hashes)))
                    for type_name, hashes in image_hashes_by_type.items()
                    if hashes
                ]
                store_image_rows(db.exec(select(Images).where(or_(*clauses))).all())
            else:
                for type_name, hashes in image_hashes_by_type.items():
                    image_type = ImageType[type_name]
                    hash_list = sorted(hashes)
                    for start in range(0, len(hash_list), _MEDIA_BATCH_QUERY_SIZE):
                        chunk = hash_list[start : start + _MEDIA_BATCH_QUERY_SIZE]
                        store_image_rows(
                            db.exec(
                                select(Images).where(
                                    col(Images.image_type) == image_type,
                                    col(Images.image_hash).in_(chunk),
                                )
                            ).all()
                        )

        if voice_hashes:
            hash_list = sorted(voice_hashes)
            root = get_instance_root()
            for start in range(0, len(hash_list), _MEDIA_BATCH_QUERY_SIZE):
                chunk = hash_list[start : start + _MEDIA_BATCH_QUERY_SIZE]
                voice_rows = db.exec(select(BinaryData).where(col(BinaryData.data_hash).in_(chunk))).all()
                for row in voice_rows:
                    try:
                        cache.voice_paths.setdefault(row.data_hash, root / row.full_path)
                    except (TypeError, ValueError) as exc:
                        logger.warning(f"预取语音路径失败，已跳过损坏记录: hash={row.data_hash}, error={exc}")

    return cache


def serialize_message_sequences(message_sequences: Sequence[Optional[MessageSequence]]) -> List[List[Dict[str, Any]]]:
    """批量将多条消息组件序列转换为 WebUI 消息段，共享媒体预取与哈希编码缓存。"""

    media_cache = _build_media_batch_cache(message_sequences)
    results: List[List[Dict[str, Any]]] = []
    for message_sequence in message_sequences:
        if message_sequence is None or not message_sequence.components:
            results.append([])
            continue
        try:
            results.append(serialize_message_sequence(message_sequence, _media_cache=media_cache))
        except (StoredImagePathError, ValueError, KeyError, TypeError, OSError) as exc:
            logger.warning(f"批量序列化单条消息序列失败，降级为空消息段: error={exc}")
            results.append([])
    return results


def serialize_message_sequence(
    message_sequence: MessageSequence,
    *,
    _media_cache: Optional[_MediaBatchCache] = None,
) -> List[Dict[str, Any]]:
    """将内部统一消息组件序列转换为 WebUI 富文本消息段。

    Args:
        message_sequence: 内部统一消息组件序列。

    Returns:
        List[Dict[str, Any]]: 可直接广播给 WebUI 前端的消息段列表。
    """
    media_cache = _media_cache if _media_cache is not None else _build_media_batch_cache([message_sequence])
    serialized_segments: List[Dict[str, Any]] = []
    for component in message_sequence.components:
        try:
            serialized_segment = serialize_message_component(component, _media_cache=media_cache)
        except (StoredImagePathError, ValueError, KeyError, TypeError, OSError) as exc:
            logger.warning(f"序列化消息组件失败，跳过或降级损坏组件: component={type(component).__name__}, error={exc}")
            if isinstance(component, (ImageComponent, EmojiComponent, VoiceComponent)):
                serialized_segments.append(_corrupt_media_placeholder(component.format_name, component.content))
            continue
        if serialized_segment is not None:
            serialized_segments.append(serialized_segment)
    return serialized_segments


def serialize_message_component(
    component: StandardMessageComponents,
    *,
    _media_cache: Optional[_MediaBatchCache] = None,
) -> Optional[Dict[str, Any]]:
    """将单个内部消息组件转换为 WebUI 消息段。

    Args:
        component: 待序列化的内部消息组件。

    Returns:
        Optional[Dict[str, Any]]: 序列化后的 WebUI 消息段；若组件不应展示则返回 ``None``。
    """
    if isinstance(component, TextComponent):
        return {"type": "text", "data": component.text}

    if isinstance(component, ImageComponent):
        return _serialize_binary_component(
            segment_type="image",
            mime_type="image/png",
            binary_data=component.binary_data,
            binary_hash=component.binary_hash,
            image_type_name="IMAGE",
            fallback_text=component.content,
            media_cache=_media_cache,
        )

    if isinstance(component, EmojiComponent):
        return _serialize_binary_component(
            segment_type="emoji",
            mime_type="image/gif",
            binary_data=component.binary_data,
            binary_hash=component.binary_hash,
            image_type_name="EMOJI",
            fallback_text=component.content,
            media_cache=_media_cache,
        )

    if isinstance(component, VoiceComponent):
        return _serialize_voice_component(component, media_cache=_media_cache)

    if isinstance(component, FileComponent):
        return {"type": "file", "data": component.to_payload()}

    if isinstance(component, AtComponent):
        return {
            "type": "at",
            "data": {
                "target_user_id": component.target_user_id,
                "target_user_nickname": component.target_user_nickname,
                "target_user_cardname": component.target_user_cardname,
            },
        }

    if isinstance(component, ReplyComponent):
        return {
            "type": "reply",
            "data": {
                "target_message_id": component.target_message_id,
                "target_message_content": component.target_message_content,
                "target_message_sender_id": component.target_message_sender_id,
                "target_message_sender_nickname": component.target_message_sender_nickname,
                "target_message_sender_cardname": component.target_message_sender_cardname,
            },
        }

    if isinstance(component, ForwardNodeComponent):
        return {
            "type": "forward",
            "data": [_serialize_forward_component(item, media_cache=_media_cache) for item in component.forward_components],
        }

    if isinstance(component, DictComponent):
        return _serialize_dict_component(component.data)

    return {"type": "unknown", "data": str(component)}


def _stored_voice_segment(data_url: Optional[str], digest: str, text: str) -> Dict[str, Any]:
    segment = _segment_from_data_url("voice", data_url, text)
    if data_url and data_url.startswith("data:audio/silk;"):
        # 历史记录只携带压缩原件，点击播放时再请求 WAV。
        segment["playback_url"] = f"{monitor_voice_url(digest)}?playback=true"
    return segment


def _serialize_voice_component(
    component: VoiceComponent,
    *,
    media_cache: Optional[_MediaBatchCache],
) -> Dict[str, Any]:
    try:
        if component.binary_data:
            extension, mime_type = detect_audio_format(component.binary_data)
            segment = _binary_segment("voice", mime_type, component.binary_data, component.content)
            if extension == "silk":
                # 实时广播可能先于落盘，尚无可供回放接口读取的原件。
                wav = silk_to_wav(component.binary_data)
                segment["playback_url"] = f"data:audio/wav;base64,{base64.b64encode(wav).decode()}"
            return segment

        normalized_hash = str(component.binary_hash or "").strip()
        if not normalized_hash:
            return _binary_segment("voice", "audio/mpeg", b"", component.content)

        cache_key = ("VOICE", normalized_hash)
        if media_cache is not None and cache_key in media_cache.encoded_data_urls:
            return _stored_voice_segment(media_cache.encoded_data_urls[cache_key], normalized_hash, component.content)

        data = b""
        if media_cache is not None:
            voice_path = media_cache.voice_paths.get(normalized_hash)
            if voice_path is not None:
                try:
                    data = voice_path.read_bytes()
                except FileNotFoundError:
                    data = b""
                else:
                    if hashlib.sha256(data).hexdigest() != normalized_hash:
                        raise ValueError(f"语音文件内容与记录的哈希不一致: {voice_path}")
        else:
            from src.common.utils.utils_file import FileUtils

            try:
                data = FileUtils.read_voice(normalized_hash)
            except FileNotFoundError:
                # 旧消息可能只保存了转写文字和哈希。
                data = b""

        data_url: Optional[str] = None
        if data:
            _, mime_type = detect_audio_format(data)
            data_url = f"data:{mime_type};base64,{base64.b64encode(data).decode()}"
        if media_cache is not None:
            media_cache.encoded_data_urls[cache_key] = data_url
        return _stored_voice_segment(data_url, normalized_hash, component.content)
    except (StoredImagePathError, ValueError, OSError) as exc:
        logger.warning(f"加载或编码语音组件失败，降级为文本占位: hash={component.binary_hash}, error={exc}")
        return _corrupt_media_placeholder("voice", component.content)


def _serialize_binary_component(
    segment_type: str,
    mime_type: str,
    binary_data: bytes,
    binary_hash: str,
    image_type_name: str,
    fallback_text: str,
    media_cache: Optional[_MediaBatchCache] = None,
) -> Dict[str, Any]:
    """序列化带二进制负载的消息组件。"""

    try:
        if binary_data:
            return _binary_segment(
                segment_type, _detect_binary_mime_type(binary_data, mime_type), binary_data, fallback_text
            )

        normalized_hash = str(binary_hash or "").strip()
        if not normalized_hash or not image_type_name:
            return _binary_segment(segment_type, mime_type, b"", fallback_text)

        cache_key = (image_type_name, normalized_hash)
        if media_cache is not None and cache_key in media_cache.encoded_data_urls:
            return _segment_from_data_url(segment_type, media_cache.encoded_data_urls[cache_key], fallback_text)

        loaded_binary_data, loaded_mime_type = _load_cached_binary_data(
            binary_data=binary_data,
            binary_hash=normalized_hash,
            image_type_name=image_type_name,
            default_mime_type=mime_type,
            media_cache=media_cache,
        )
        data_url = (
            f"data:{loaded_mime_type};base64,{base64.b64encode(loaded_binary_data).decode()}"
            if loaded_binary_data
            else None
        )
        if media_cache is not None:
            media_cache.encoded_data_urls[cache_key] = data_url
        return _segment_from_data_url(segment_type, data_url, fallback_text)
    except (StoredImagePathError, ValueError, OSError) as exc:
        logger.warning(
            f"加载或编码媒体组件失败，降级为文本占位: type={segment_type}, hash={binary_hash}, error={exc}"
        )
        return _corrupt_media_placeholder(segment_type, fallback_text)


def _segment_from_data_url(segment_type: str, data_url: Optional[str], fallback_text: str) -> Dict[str, Any]:
    if data_url:
        return {"type": segment_type, "data": data_url}
    if fallback_text:
        return {"type": "text", "data": fallback_text}
    return {"type": "unknown", "original_type": segment_type, "data": ""}


def _binary_segment(segment_type: str, mime_type: str, data: bytes, fallback_text: str) -> Dict[str, Any]:
    if data:
        encoded_payload = base64.b64encode(data).decode()
        return {"type": segment_type, "data": f"data:{mime_type};base64,{encoded_payload}"}

    if fallback_text:
        return {"type": "text", "data": fallback_text}

    return {"type": "unknown", "original_type": segment_type, "data": ""}


def _load_cached_binary_data(
    *,
    binary_data: bytes,
    binary_hash: str,
    image_type_name: str,
    default_mime_type: str,
    media_cache: Optional[_MediaBatchCache] = None,
) -> tuple[bytes, str]:
    """从组件自身或图片缓存中读取 WebUI 可展示的二进制数据。"""

    if binary_data:
        return binary_data, _detect_binary_mime_type(binary_data, default_mime_type)

    normalized_hash = str(binary_hash or "").strip()
    if not normalized_hash or not image_type_name:
        return b"", default_mime_type

    from src.common.database.database_model import ImageType

    image_type = ImageType[image_type_name]
    if media_cache is not None:
        image_record = media_cache.image_records.get((image_type, normalized_hash))
    else:
        from sqlmodel import select

        from src.common.database.database import get_db_session
        from src.common.database.database_model import Images

        with get_db_session(auto_commit=False) as db:
            statement = select(Images).filter_by(image_hash=normalized_hash, image_type=image_type).limit(1)
            image_record = db.exec(statement).first()
    if image_record is None or image_record.no_file_flag:
        return b"", default_mime_type

    try:
        image_path = resolve_stored_image_path(image_record.full_path)
        if not image_path.is_file():
            return b"", default_mime_type
        guessed_mime_type = mimetypes.guess_type(str(image_path))[0] or default_mime_type
        return image_path.read_bytes(), guessed_mime_type
    except (StoredImagePathError, ValueError, OSError) as exc:
        logger.warning(f"读取图片缓存文件失败: path={image_record.full_path}, error={exc}")
        raise


def _detect_binary_mime_type(binary_data: bytes, default_mime_type: str) -> str:
    """从二进制签名识别图片 MIME，避免把用户表情包统一误标为 GIF。"""

    if binary_data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if binary_data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if binary_data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if binary_data.startswith(b"RIFF") and binary_data[8:12] == b"WEBP":
        return "image/webp"
    return default_mime_type


def _serialize_forward_component(
    component: ForwardComponent,
    *,
    media_cache: Optional[_MediaBatchCache] = None,
) -> Dict[str, Any]:
    """序列化单个转发节点。"""
    return {
        "message_id": component.message_id,
        "user_id": component.user_id,
        "user_nickname": component.user_nickname,
        "user_cardname": component.user_cardname,
        "content": serialize_message_sequence(MessageSequence(component.content), _media_cache=media_cache),
    }


def _serialize_dict_component(data: Dict[str, Any]) -> Dict[str, Any]:
    """最佳努力地序列化非标准字典组件。

    Args:
        data: 原始字典组件内容。

    Returns:
        Dict[str, Any]: 序列化后的 WebUI 消息段。
    """
    raw_type = str(data.get("type") or "dict").strip()
    raw_payload = data.get("data", data)

    if raw_type in {"text", "image", "emoji", "voice", "video", "file", "music", "face"}:
        return {"type": raw_type, "data": raw_payload}

    if raw_type == "reply":
        return {"type": "reply", "data": raw_payload}

    if raw_type == "forward" and isinstance(raw_payload, list):
        return {"type": "forward", "data": raw_payload}

    return {"type": "unknown", "original_type": raw_type, "data": raw_payload}
