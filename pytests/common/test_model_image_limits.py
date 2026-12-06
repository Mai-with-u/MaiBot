from io import BytesIO
from typing import List, Tuple
from PIL import Image

import base64
import pytest

from src.llm_models.image_normalizer import normalize_context_images, normalize_image_part
from src.llm_models.payload_content.context_item import (
    AssistantMessageItem,
    ContextContentPart,
    ContextImagePart,
    ContextItem,
    ContextItemMeta,
    ContextTextPart,
    ProviderReplayFragment,
    ProviderScope,
    UserMessageItem,
)
from src.llm_models.utils import compress_messages


def _user_message(item: ContextItem) -> UserMessageItem:
    if not isinstance(item, UserMessageItem):
        raise TypeError("结果必须是用户消息")
    return item


def _assistant_message(item: ContextItem) -> AssistantMessageItem:
    if not isinstance(item, AssistantMessageItem):
        raise TypeError("结果必须是助手消息")
    return item


def _image_part(part: ContextContentPart) -> ContextImagePart:
    if not isinstance(part, ContextImagePart):
        raise TypeError("内容必须是图片")
    return part


def picture(size: Tuple[int, int], color: str = "red") -> ContextImagePart:
    output = BytesIO()
    Image.new("RGB", size, color).save(output, format="PNG")
    return ContextImagePart("png", base64.b64encode(output.getvalue()).decode("ascii"))


@pytest.mark.parametrize("size", [(10, 20), (600, 400), (20, 2000), (2000, 20), (1, 2000)])
def test_resizing_and_splitting_obey_both_dimensions(size: Tuple[int, int]) -> None:
    parts = normalize_image_part(picture(size), max_side=100, min_side=32)
    assert 1 <= len(parts) <= 16
    for part in parts:
        with Image.open(BytesIO(base64.b64decode(part.image_base64))) as image:
            assert min(image.size) >= 32
            assert max(image.size) <= 100


def test_compliant_picture_preserves_original_bytes() -> None:
    part = picture((60, 80))
    assert normalize_image_part(part, max_side=100, min_side=32) == [part]
    assert normalize_image_part(part, max_side=100, min_side=32)[0] is part


def test_request_limit_keeps_recent_images_and_history_immutable() -> None:
    older = picture((10, 10), "red")
    newer = picture((10, 10), "blue")
    first = UserMessageItem(ContextItemMeta.create(), (older,))
    last = AssistantMessageItem(ContextItemMeta.create(), (ContextTextPart("描述"), newer))
    result = normalize_context_images([first, last], max_images=1)
    assert _user_message(result[0]).parts == (ContextTextPart("[图片因模型数量限制已省略]"),)
    assert result[1] is last
    assert first.parts == (older,)


def test_limit_counts_generated_slices() -> None:
    item = UserMessageItem(ContextItemMeta.create(), (picture((20, 2000)),))
    result = normalize_context_images([item], max_images=2, max_side=100)
    images: List[ContextImagePart] = [
        part for part in _user_message(result[0]).parts if isinstance(part, ContextImagePart)
    ]
    assert len(images) == 2
    assert _image_part(item.parts[0]).image_base64 != images[0].image_base64


@pytest.mark.parametrize("max_images,max_side", [(1, 8000), (0, 8)])
def test_changed_assistant_images_invalidate_provider_replay(max_images: int, max_side: int) -> None:
    replay = ProviderReplayFragment.from_payload(
        ProviderScope(1, "openai", "provider", "endpoint", "model"), {"content": "original"}
    )
    original = AssistantMessageItem(
        ContextItemMeta.create(), (picture((10, 10)), picture((10, 10), "blue")), replay=replay
    )
    result = normalize_context_images([original], max_images=max_images, max_side=max_side)
    assert _assistant_message(result[0]).replay is None
    assert original.replay is replay


def test_one_pixel_maximum_terminates_splitting() -> None:
    parts = normalize_image_part(picture((1, 30)), max_side=1)
    assert len(parts) == 16


def test_invalid_limits_are_exposed() -> None:
    with pytest.raises(ValueError):
        normalize_context_images([], max_side=100, min_side=101)


def _jpeg_with_exif(size: Tuple[int, int], *, exif_padding: int = 0) -> ContextImagePart:
    output = BytesIO()
    save_kwargs = {"format": "JPEG", "quality": 90}
    if exif_padding > 0:
        # 写入足够大的 EXIF 块，确保 JPEG 跳过头部快速探测而走 PIL 打开路径。
        exif = Image.Exif()
        exif[0x010E] = "X" * exif_padding
        save_kwargs["exif"] = exif.tobytes()
    Image.new("RGB", size, "orange").save(output, **save_kwargs)
    return ContextImagePart("jpeg", base64.b64encode(output.getvalue()).decode("ascii"))


def _bmp_as_png_part(size: Tuple[int, int]) -> ContextImagePart:
    output = BytesIO()
    Image.new("RGB", size, "purple").save(output, format="BMP")
    return ContextImagePart("png", base64.b64encode(output.getvalue()).decode("ascii"))


def test_jpeg_and_bmp_normalize_without_is_animated_attribute_error() -> None:
    jpeg_small = _jpeg_with_exif((64, 48))
    jpeg_with_large_exif = _jpeg_with_exif((64, 48), exif_padding=1024)
    jpeg_oversized = _jpeg_with_exif((240, 160), exif_padding=1024)
    bmp_part = _bmp_as_png_part((64, 48))

    assert normalize_image_part(jpeg_small, max_side=100, min_side=32) == [jpeg_small]
    assert normalize_image_part(jpeg_with_large_exif, max_side=100, min_side=32) == [jpeg_with_large_exif]

    resized_jpeg = normalize_image_part(jpeg_oversized, max_side=100, min_side=32)
    assert len(resized_jpeg) == 1
    assert resized_jpeg[0].normalized_image_format == "jpeg"
    with Image.open(BytesIO(base64.b64decode(resized_jpeg[0].image_base64))) as image:
        assert max(image.size) <= 100

    converted_bmp = normalize_image_part(bmp_part, max_side=100, min_side=32)
    assert len(converted_bmp) == 1
    assert converted_bmp[0].normalized_image_format == "png"
    with Image.open(BytesIO(base64.b64decode(converted_bmp[0].image_base64))) as image:
        assert image.format == "PNG"


def test_mislabeled_jpeg_corrects_image_format_without_reencoding() -> None:
    jpeg_part = _jpeg_with_exif((64, 48), exif_padding=1024)
    mislabeled = ContextImagePart("gif", jpeg_part.image_base64)

    result = normalize_image_part(mislabeled, max_side=100, min_side=32)
    assert len(result) == 1
    assert result[0].normalized_image_format == "jpeg"
    assert result[0].image_base64 == jpeg_part.image_base64


def test_animated_webp_and_apng_convert_to_static_first_frame() -> None:
    frames = [Image.new("RGBA", (40, 40), color) for color in ("red", "blue")]

    webp_buf = BytesIO()
    frames[0].save(webp_buf, format="WEBP", save_all=True, append_images=frames[1:], duration=100, loop=0)
    webp_part = ContextImagePart("webp", base64.b64encode(webp_buf.getvalue()).decode("ascii"))
    webp_out = normalize_image_part(webp_part, max_side=100, min_side=1)
    assert len(webp_out) == 1
    assert webp_out[0].normalized_image_format == "png"
    with Image.open(BytesIO(base64.b64decode(webp_out[0].image_base64))) as image:
        assert not getattr(image, "is_animated", False)

    apng_buf = BytesIO()
    frames[0].save(apng_buf, format="PNG", save_all=True, append_images=frames[1:], duration=100, loop=0)
    apng_part = ContextImagePart("png", base64.b64encode(apng_buf.getvalue()).decode("ascii"))
    apng_out = normalize_image_part(apng_part, max_side=100, min_side=1)
    assert len(apng_out) == 1
    assert apng_out[0].normalized_image_format == "png"
    with Image.open(BytesIO(base64.b64decode(apng_out[0].image_base64))) as image:
        assert not getattr(image, "is_animated", False)


def test_compress_messages_handles_jpeg_and_bmp_without_is_animated_error(monkeypatch: pytest.MonkeyPatch) -> None:
    errors: List[str] = []
    monkeypatch.setattr("src.llm_models.utils.logger.error", lambda msg, *args, **kwargs: errors.append(str(msg)))

    # 构造多色高熵 JPEG，确保同时触发 reformat_static_image 与 rescale_image 两条路径。
    gradient = Image.new("RGB", (200, 200))
    gradient.putdata([((x * 13) % 256, (y * 17) % 256, ((x + y) * 7) % 256) for y in range(200) for x in range(200)])
    jpeg_buf = BytesIO()
    gradient.save(jpeg_buf, format="JPEG", quality=95)
    jpeg_part = ContextImagePart("jpeg", base64.b64encode(jpeg_buf.getvalue()).decode("ascii"))
    bmp_part = _bmp_as_png_part((120, 120))
    item = UserMessageItem(ContextItemMeta.create(), (jpeg_part, bmp_part))

    compressed = compress_messages([item], img_target_size=2048)
    assert errors == []
    assert len(compressed) == 1
    parts = [part for part in _user_message(compressed[0]).parts if isinstance(part, ContextImagePart)]
    assert len(parts) == 2
    for part in parts:
        assert part.normalized_image_format == "jpeg"
        with Image.open(BytesIO(base64.b64decode(part.image_base64))) as image:
            assert image.format == "JPEG"
    assert len(parts[0].image_base64) < len(jpeg_part.image_base64)
    assert len(parts[1].image_base64) < len(bmp_part.image_base64)
