"""安全打开图片：限定允许格式并在解码前校像素上限，防止畸形容器触发高内存占用。"""

from pathlib import Path
from typing import BinaryIO, Optional, Sequence, Tuple, Union

import io

from PIL import Image as PILImage

SAFE_IMAGE_FORMATS: Tuple[str, ...] = ("JPEG", "PNG", "GIF", "WEBP", "BMP")
DEFAULT_MAX_IMAGE_PIXELS = 40_000_000


def open_safe_image(
    source: Union[bytes, bytearray, memoryview, BinaryIO, str, Path],
    *,
    formats: Sequence[str] = SAFE_IMAGE_FORMATS,
    max_pixels: Optional[int] = DEFAULT_MAX_IMAGE_PIXELS,
) -> PILImage.Image:
    """按格式白名单与像素上限安全打开图片（支持 PNG/JPEG/MPO/GIF/WEBP/BMP）。"""
    fp: Union[BinaryIO, str, Path] = (
        io.BytesIO(source) if isinstance(source, (bytes, bytearray, memoryview)) else source
    )
    image = PILImage.open(fp, formats=list(formats))
    try:
        width, height = image.size
        if width <= 0 or height <= 0:
            raise ValueError("图片尺寸无效")
        if max_pixels is not None and width * height > max_pixels:
            raise PILImage.DecompressionBombError(
                f"图片像素数超出安全上限 ({width}x{height} = {width * height} > {max_pixels})"
            )
    except Exception:
        image.close()
        raise
    return image
