"""Agent 双向附图：聊天图片和工作目录内的图片。"""

from io import BytesIO
from typing import TYPE_CHECKING, Dict, List, Sequence, Tuple

from PIL import Image, ImageOps

import asyncio
import re

from src.common.data_models.message_component_data_model import ImageComponent

if TYPE_CHECKING:
    from .service import AgentService

# 多数 ACP 客户端/外部 Agent 与上游视觉 API 对单张图片存在 3 MiB 左右上限；
# 仅在出站图片超过该阈值时自动降采样转 JPEG，常规尺寸图片保持原始字节保真。
OUTBOUND_ACP_MAX_IMAGE_BYTES = 2_800_000


def _fit_outbound_image_bytes(data: bytes, *, max_bytes: int = OUTBOUND_ACP_MAX_IMAGE_BYTES) -> bytes:
    """将超过单图大小上限的出站图片压缩至限额内，避免被外部 ACP Agent 拒收。"""
    if len(data) <= max_bytes:
        return data

    with Image.open(BytesIO(data)) as decoded:
        transposed = ImageOps.exif_transpose(decoded)
        img = transposed if transposed is not None else decoded
        if img.mode in {"RGBA", "LA", "PA"} or (img.mode == "P" and "transparency" in img.info):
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

    if len(best) > max_bytes:
        raise ValueError(f"图片压缩后仍超过单图大小上限（{len(best)} > {max_bytes} 字节）")
    return best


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
        with Image.open(BytesIO(data)) as decoded:
            image_format = decoded.format
            if not isinstance(image_format, str) or not image_format:
                raise ValueError("无法识别图片格式")
            suffix = image_format.lower()
            decoded.verify()
        if outbound and len(data) > OUTBOUND_ACP_MAX_IMAGE_BYTES:
            data = _fit_outbound_image_bytes(data)
            with Image.open(BytesIO(data)) as fitted:
                fitted_format = fitted.format
                if not isinstance(fitted_format, str) or not fitted_format:
                    raise ValueError("无法识别图片格式")
                suffix = fitted_format.lower()
        image = ImageComponent(binary_hash="", binary_data=data)
        folder = workspace / "relay_images"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{image.binary_hash}.{suffix}"
        path.write_bytes(data)
        image.content = f"[传话图片 hash={image.binary_hash}，附件文件={path}]"
        return image, {"hash": image.binary_hash, "path": str(path)}

    for reference in references:
        ref = reference.strip()
        matched_in_memory = available.get(reference) or available.get(ref)
        if matched_in_memory is not None:
            for original in matched_in_memory:
                image = original.clone()
                await image.load_image_binary()
                image, attachment = await asyncio.to_thread(save, image.binary_data, outbound=True)
                images.append(image)
                attachments.append(attachment)
            continue
        if is_outbound:
            fallback_images = await resolve_chat_source_image(caller, ref)
            if fallback_images:
                for original in fallback_images:
                    image = original.clone()
                    await image.load_image_binary()
                    image, attachment = await asyncio.to_thread(save, image.binary_data, outbound=True)
                    images.append(image)
                    attachments.append(attachment)
                continue
            raise ValueError(f"当前聊天上下文中没有图片：{reference}；请使用带图消息 ID 或图片 hash")
        if re.fullmatch(r"[a-f0-9]{64}", ref):
            matches = await asyncio.to_thread(
                lambda target_hash=ref: list((workspace / "relay_images").glob(target_hash + ".*"))
            )
            if len(matches) != 1:
                raise ValueError(f"没有唯一的工作区图片：{reference}")
            data = await asyncio.to_thread(matches[0].read_bytes)
        else:
            path = await asyncio.to_thread(service.image_path, reference)
            data = await asyncio.to_thread(path.read_bytes)
        image, attachment = await asyncio.to_thread(save, data, outbound=False)
        images.append(image)
        attachments.append(attachment)
    return images, attachments
