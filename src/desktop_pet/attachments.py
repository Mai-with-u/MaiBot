"""桌宠图文请求校验与本地请求文件读取：大附件不经过按行读取的进程管道。"""

from pathlib import Path
from typing import Any, Dict

from PIL import Image
import base64
import binascii
import json
import re

from src.common.utils.safe_image import open_safe_image

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_REQUEST_BYTES = 48 * 1024 * 1024


def validate_chat_request(payload: Dict[str, Any]) -> Dict[str, Any]:
    """校验实际图片内容；在工作线程执行解码和图片检查。"""
    text = payload.get("text")
    images = payload.get("images")
    if not isinstance(text, str) or not isinstance(images, list):
        raise ValueError("图文请求必须包含 text 字符串和 images 列表")
    text = text.strip()
    if len(text) > 10000 or len(images) > 4 or not (text or images):
        raise ValueError("最多 10000 字、4 张图片，消息不能为空")
    normalized = []
    for item in images:
        if not isinstance(item, dict) or not isinstance(item.get("base64"), str):
            raise ValueError("图片必须包含 base64 数据")
        encoded = item["base64"]
        if len(encoded) > (MAX_IMAGE_BYTES + 2) // 3 * 4:
            raise ValueError("每张图片不能超过 8 MiB")
        try:
            raw = base64.b64decode(encoded, validate=True)
            if len(raw) > MAX_IMAGE_BYTES:
                raise ValueError("每张图片不能超过 8 MiB")
            with open_safe_image(raw) as picture:
                if picture.format not in {"PNG", "JPEG", "WEBP", "GIF"}:
                    raise ValueError("仅支持 PNG、JPEG、WebP 或 GIF 图片")
                if picture.width * picture.height > 25_000_000:
                    raise ValueError("图片不能超过 2500 万像素")
                mime = Image.MIME[picture.format]
                picture.verify()
        except (binascii.Error, OSError, Image.DecompressionBombError) as exc:
            raise ValueError("图片数据无效") from exc
        normalized.append({"base64": encoded, "mime_type": mime})
    return {"text": text, "images": normalized}


def read_request(directory: Path, request_id: str) -> Dict[str, Any]:
    if not re.fullmatch(r"[0-9a-f]{32}", request_id):
        raise ValueError("无效的桌宠请求 ID")
    path = directory / f"{request_id}.json"
    try:
        if path.stat().st_size > MAX_REQUEST_BYTES:
            raise ValueError("图文消息过大")
        request = json.loads(path.read_text("utf-8"))
        if not isinstance(request, dict):
            raise ValueError("图文请求必须是 JSON 对象")
        return validate_chat_request(request)
    finally:
        path.unlink(missing_ok=True)
