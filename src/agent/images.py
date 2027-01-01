"""Agent 双向附图：聊天图片和工作目录内的图片。"""

from io import BytesIO
from typing import TYPE_CHECKING, Dict, List, Sequence, Tuple

from PIL import Image, ImageOps

import asyncio
import re

from src.common.data_models.message_component_data_model import ImageComponent
from src.common.utils.safe_image import open_safe_image

if TYPE_CHECKING:
    from .service import AgentService

# 压缩后原始字节上限（约 2.00 MiB，经 acp_agent.py Base64 编码后约 2.67 MiB），
# 可同时满足按 3 MiB 原始字节或按 3 MiB Base64 载荷限流的外部 ACP 对端与上游视觉 API；
# 仅在出站图片超过该阈值时自动降采样转 JPEG，常规尺寸图片保持原始字节保真。
OUTBOUND_ACP_MAX_IMAGE_BYTES = 2_100_000
OUTBOUND_JPEG_MAX_DIMENSION = 65500


def _fit_outbound_image_bytes(data: bytes, *, max_bytes: int = OUTBOUND_ACP_MAX_IMAGE_BYTES) -> bytes:
    """将超过单图大小上限的出站图片压缩至限额内，避免被外部 ACP Agent 拒收。"""
    if len(data) <= max_bytes:
        return data

    with open_safe_image(data) as decoded:
        transposed = ImageOps.exif_transpose(decoded)
        img = transposed if transposed is not None else decoded
        if img.has_transparency_data:
            rgba = img.convert("RGBA")
            rgb = Image.new("RGB", rgba.size, (255, 255, 255))
            rgb.paste(rgba, mask=rgba.getchannel("A"))
        elif img.mode != "RGB":
            rgb = img.convert("RGB")
        else:
            rgb = img.copy()

    base_w, base_h = rgb.size
    if base_w <= 0 or base_h <= 0:
        raise ValueError("图片尺寸无效")
    max_dim = max(base_w, base_h)
    if max_dim > OUTBOUND_JPEG_MAX_DIMENSION:
        clamp_ratio = OUTBOUND_JPEG_MAX_DIMENSION / max_dim
        base_w = max(1, int(base_w * clamp_ratio))
        base_h = max(1, int(base_h * clamp_ratio))
        rgb = rgb.resize((base_w, base_h), Image.Resampling.LANCZOS)

    best = data
    scales = (1.0, 0.85, 0.72, 0.6, 0.5, 0.4, 0.32, 0.25, 0.18, 0.12, 0.08, 0.05)
    qualities = (88, 82, 75, 68, 60, 50)
    for scale in scales:
        if scale < 1.0:
            target_w = max(1, int(base_w * scale))
            target_h = max(1, int(base_h * scale))
            candidate_img = rgb.resize((target_w, target_h), Image.Resampling.LANCZOS)
        else:
            candidate_img = rgb
        for quality in qualities:
            buf = BytesIO()
            candidate_img.save(buf, format="JPEG", quality=quality, optimize=True)
            candidate = buf.getvalue()
            if len(candidate) < len(best):
                best = candidate
            if len(candidate) <= max_bytes:
                return candidate

    raise ValueError(f"图片压缩后仍超过单图大小上限（{len(best)} > {max_bytes} 字节）")


async def resolve_images(
    service: "AgentService",
    caller: str,
    references: Sequence[str],
) -> Tuple[List[ImageComponent], List[Dict[str, str]]]:
    if isinstance(references, str) or not all(isinstance(ref, str) and ref.strip() for ref in references):
        raise ValueError("images 必须是非空图片引用组成的列表")
    images: List[ImageComponent] = []
    attachments: List[Dict[str, str]] = []
    if not references:
        return images, attachments

    from .messaging import resolve_chat_source_image, source_images

    is_outbound = caller != service.agent_id
    available = await source_images(caller) if is_outbound else {}
    workspace = service.workspace

    def save(data: bytes, *, outbound: bool = False) -> Tuple[ImageComponent, Dict[str, str]]:
        # 校验真实图片格式，常规图片原始字节保真保存；阻塞解码和文件操作在线程池进行。
        with open_safe_image(data) as decoded:
            image_format = decoded.format
            if not isinstance(image_format, str) or not image_format:
                raise ValueError("无法识别图片格式")
            suffix = image_format.lower()
            decoded.verify()
        if outbound and len(data) > OUTBOUND_ACP_MAX_IMAGE_BYTES:
            data = _fit_outbound_image_bytes(data)
            suffix = "jpeg"
        image = ImageComponent(binary_hash="", binary_data=data)
        folder = workspace / "relay_images"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{image.binary_hash}.{suffix}"
        path.write_bytes(data)
        image.content = f"[传话图片 hash={image.binary_hash}，附件文件={path}]"
        return image, {"hash": image.binary_hash, "path": str(path)}

    for reference in references:
        ref = reference.strip()
        if is_outbound:
            matched = available.get(reference) or available.get(ref)
            if matched is None:
                matched = await resolve_chat_source_image(caller, ref)
            if not matched:
                raise ValueError(f"当前聊天上下文中没有图片：{reference}；请使用带图消息 ID 或图片 hash")
            for original in matched:
                image = original.clone()
                await image.load_image_binary()
                image, attachment = await asyncio.to_thread(save, image.binary_data, outbound=True)
                images.append(image)
                attachments.append(attachment)
            continue
        if re.fullmatch(r"[a-f0-9]{64}", ref):
            matches = await asyncio.to_thread(
                lambda target_hash=ref: list((workspace / "relay_images").glob(target_hash + ".*"))
            )
            if len(matches) != 1:
                raise ValueError(f"没有唯一的工作区图片：{reference}")
            data = await asyncio.to_thread(matches[0].read_bytes)
        else:
            path = await asyncio.to_thread(service.image_path, ref)
            data = await asyncio.to_thread(path.read_bytes)
        image, attachment = await asyncio.to_thread(save, data, outbound=False)
        images.append(image)
        attachments.append(attachment)
    return images, attachments
