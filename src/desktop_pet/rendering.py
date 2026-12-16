"""桌宠气泡消息转换。"""

from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlmodel import col, select

import base64

from src.common.database.database import get_db_session
from src.common.database.database_model import Images, ImageType
from src.common.logger import get_logger
from src.common.utils.image_path import StoredImagePathError, resolve_stored_image_path

logger = get_logger("desktop_pet")
_HASH_QUERY_CHUNK_SIZE = 400


def _detect_image_mime(head: bytes) -> str:
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"GIF8"):
        return "image/gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("无法识别的图片格式")


def _load_media_sources(image_hashes: Set[str], emoji_hashes: Set[str]) -> Dict[Tuple[str, str], Optional[str]]:
    if not image_hashes and not emoji_hashes:
        return {}
    paths_by_key: Dict[Tuple[str, str], Path] = {}
    with get_db_session(auto_commit=False) as session:
        for media_kind, image_type, hashes in (
            ("image", ImageType.IMAGE, image_hashes),
            ("emoji", ImageType.EMOJI, emoji_hashes),
        ):
            hash_list = list(hashes)
            for offset in range(0, len(hash_list), _HASH_QUERY_CHUNK_SIZE):
                chunk = hash_list[offset : offset + _HASH_QUERY_CHUNK_SIZE]
                statement = select(Images.image_hash, Images.full_path, Images.no_file_flag).where(
                    col(Images.image_type) == image_type,
                    col(Images.image_hash).in_(chunk),
                )
                for image_hash, full_path, no_file_flag in session.exec(statement).all():
                    key = (media_kind, image_hash)
                    if key in paths_by_key or no_file_flag:
                        continue
                    try:
                        file_path = resolve_stored_image_path(full_path)
                    except (OSError, RuntimeError, StoredImagePathError):
                        continue
                    if file_path.is_file():
                        paths_by_key[key] = file_path

    src_cache: Dict[Tuple[str, str], Optional[str]] = {}
    for key, file_path in paths_by_key.items():
        try:
            raw = file_path.read_bytes()
            mime = _detect_image_mime(raw[:16])
        except (OSError, ValueError) as exc:
            logger.warning("读取桌宠历史媒体失败: kind=%s hash=%s error=%s", key[0], key[1], exc)
            src_cache[key] = None
        else:
            src_cache[key] = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
    return src_cache


def render_history_events(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """只适配聊天流浏览的消息事件展示，查询和分页由共享事件账本负责。"""
    folded: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    for event in events:
        kind = event["event"]
        if kind not in {"message.ingested", "message.sent", "message.updated"}:
            continue
        data = event["data"]
        folded[data["message_id"]] = (kind, data)

    image_hashes: Set[str] = set()
    emoji_hashes: Set[str] = set()
    for _, data in folded.values():
        for media in data.get("media", []):
            media_kind = media.get("kind")
            media_hash = str(media.get("hash") or "").strip()
            if not media_hash:
                continue
            if media_kind == "image":
                image_hashes.add(media_hash)
            elif media_kind == "emoji":
                emoji_hashes.add(media_hash)

    src_cache = _load_media_sources(image_hashes, emoji_hashes)
    items: List[Dict[str, Any]] = []
    for message_id, (kind, data) in folded.items():
        parts: List[Dict[str, str]] = [{"kind": "text", "text": data["content"]}]
        for media in data.get("media", []):
            media_kind = media.get("kind")
            if media_kind not in {"image", "emoji"}:
                continue
            media_hash = str(media.get("hash") or "").strip()
            src = src_cache.get((media_kind, media_hash)) if media_hash else None
            if src is not None:
                parts.append({"kind": "image", "src": src})
            else:
                label = "图片" if media_kind == "image" else "表情"
                parts.append({"kind": "text", "text": f"[{label}已失效]"})
        items.append({"id": message_id, "who": "mai" if kind == "message.sent" else "me", "parts": parts})
    return items


def image_src(segment: Dict[str, Any]) -> str:
    """把图片/表情消息段转成页面可直接显示的 data URI。"""
    encoded = segment["binary_data_base64"]
    mime = _detect_image_mime(base64.b64decode(encoded[:24]))
    return f"data:{mime};base64,{encoded}"


def render_parts(segments: List[Dict[str, Any]], skipped: List[str]) -> List[Dict[str, str]]:
    """把消息段转成桌宠气泡能显示的文本与图片，气泡放不下的类型（语音、文件等）记入 skipped。"""
    parts: List[Dict[str, str]] = []
    for segment in segments:
        kind = segment["type"]
        if kind == "text":
            parts.append({"kind": "text", "text": segment["data"]})
        elif kind == "at":
            data = segment["data"]
            label = data.get("target_user_cardname") or data.get("target_user_nickname") or data["target_user_id"]
            parts.append({"kind": "text", "text": f"@{label} "})
        elif kind in {"image", "emoji"}:
            parts.append({"kind": "image", "src": image_src(segment)})
        elif kind == "reply":
            continue  # 桌宠只有一个对话对象，引用关系不需要展示。
        elif kind == "forward":
            for node in segment["data"]:
                parts.extend(render_parts(node["content"], skipped))
        else:
            skipped.append(kind)
    return parts


