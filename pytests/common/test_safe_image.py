from pathlib import Path
from typing import Tuple

import io
import re
import struct
import zlib

from PIL import Image as PILImage, UnidentifiedImageError
import pytest

from src.A_memorix.core.image.asset_store import ImageAssetStore
from src.common.data_models.image_data_model import MaiImage
from src.common.utils.safe_image import open_safe_image
from src.maisaka.context.messages import _guess_image_format

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _encode_image(fmt: str, size: Tuple[int, int] = (16, 12), mode: str = "RGB") -> bytes:
    buffer = io.BytesIO()
    PILImage.new(mode, size, "orange").save(buffer, format=fmt)
    return buffer.getvalue()


def _encode_mpo() -> bytes:
    buffer = io.BytesIO()
    first = PILImage.new("RGB", (20, 16), "red")
    second = PILImage.new("RGB", (20, 16), "blue")
    first.save(buffer, format="MPO", save_all=True, append_images=[second])
    return buffer.getvalue()


def _png_header_with_dimensions(width: int, height: int) -> bytes:
    raw = bytearray(_encode_image("PNG", size=(1, 1)))
    raw[16:24] = struct.pack(">II", width, height)
    crc = zlib.crc32(raw[12:29]) & 0xFFFFFFFF
    raw[29:33] = struct.pack(">I", crc)
    return bytes(raw)


def _wrap_png_in_ico(png_bytes: bytes, icon_width: int = 32, icon_height: int = 32) -> bytes:
    entry_width = icon_width if 0 < icon_width < 256 else 0
    entry_height = icon_height if 0 < icon_height < 256 else 0
    header = struct.pack(
        "<HHHBBBBHHII",
        0,
        1,
        1,
        entry_width,
        entry_height,
        0,
        0,
        1,
        32,
        len(png_bytes),
        22,
    )
    return header + png_bytes


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "GIF", "WEBP", "BMP"])
def test_open_safe_image_accepts_supported_formats(fmt: str) -> None:
    payload = _encode_image(fmt)
    with open_safe_image(payload) as image:
        assert image.format == fmt
        assert image.size == (16, 12)


def test_open_safe_image_accepts_mpo_camera_container() -> None:
    payload = _encode_mpo()
    with open_safe_image(payload) as image:
        assert image.format == "MPO"
        assert image.size == (20, 16)


def test_open_safe_image_blocks_ico_and_giant_canvas_before_decode() -> None:
    small_ico = _wrap_png_in_ico(_encode_image("PNG", size=(32, 32), mode="RGBA"), 32, 32)
    bomb_ico = _wrap_png_in_ico(_png_header_with_dimensions(13_000, 13_000), 0, 0)

    for ico_payload in (small_ico, bomb_ico):
        with pytest.raises(UnidentifiedImageError):
            open_safe_image(ico_payload)

    oversized_png = _png_header_with_dimensions(7_000, 7_000)
    with pytest.raises(PILImage.DecompressionBombError):
        open_safe_image(oversized_png)


def test_inbound_and_storage_entry_points_reject_ico(tmp_path: Path) -> None:
    small_ico = _wrap_png_in_ico(_encode_image("PNG", size=(32, 32), mode="RGBA"), 32, 32)
    mpo_bytes = _encode_mpo()

    assert _guess_image_format(small_ico) is None
    assert _guess_image_format(mpo_bytes) == "mpo"

    sample_file = tmp_path / "sample.png"
    sample_file.write_bytes(_encode_image("PNG"))
    image_model = MaiImage(sample_file)
    with pytest.raises(UnidentifiedImageError):
        image_model.get_image_format(small_ico)

    asset_store = ImageAssetStore(tmp_path / "assets", max_bytes=10 * 1024 * 1024, max_pixels=40_000_000)
    with pytest.raises(ValueError, match="无法解析图片内容"):
        asset_store.inspect(small_ico)


def test_docker_compose_disables_sqlite_web_by_default_and_binds_loopback() -> None:
    compose_text = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    match = re.search(
        r"^  sqlite-web:\n(?P<body>(?:^(?:    .*)?\n)*)",
        compose_text,
        re.MULTILINE,
    )
    assert match is not None
    service_block = match.group("body")
    assert 'profiles: ["debug"]' in service_block or "profiles:\n      - debug" in service_block
    assert '"127.0.0.1:8120:8080"' in service_block
    assert re.search(r'^\s*-\s*"?8120:8080"?\s*$', service_block, re.MULTILINE) is None
