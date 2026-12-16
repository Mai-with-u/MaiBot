"""本机主屏截图；只在工作线程中捕获和编码，不写截图文件。"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from io import BytesIO
from typing import List, Optional

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageGrab

import hashlib
import sys
import threading


@dataclass(frozen=True)
class DesktopScreenshot:
    data: bytes
    captured_at: str
    width: int
    height: int
    digest: str
    thumbnail: bytes = field(default=b"", repr=False, compare=False)


SCREEN_ENCODE_MSE_THRESHOLD = 4.0
_THUMBNAIL_SIZE = (320, 180)


def _thumbnail_mse(before: Image.Image, after: Image.Image) -> float:
    with ImageChops.difference(before, after) as diff:
        histogram = diff.histogram()
    pixels = before.width * before.height
    channels = len(histogram) // 256
    total = 0
    for channel in range(channels):
        offset = channel * 256
        for value, count in enumerate(histogram[offset:offset + 256]):
            if count:
                total += count * value * value
    return total / (pixels * channels)


class ScreenshotEncoder:
    """整屏 PNG 之前先比 320×180 缩略图；均方误差低于阈值则复用上一帧。"""

    def __init__(self, mse_threshold: float = SCREEN_ENCODE_MSE_THRESHOLD) -> None:
        self._mse_threshold = mse_threshold
        self._lock = threading.Lock()
        self._thumb: Optional[Image.Image] = None
        self._previous: Optional[DesktopScreenshot] = None

    def encode(self, image: Image.Image, captured_at: str) -> DesktopScreenshot:
        thumb = image.resize(_THUMBNAIL_SIZE, Image.Resampling.BILINEAR)
        if thumb.mode != "RGB":
            converted = thumb.convert("RGB")
            thumb.close()
            thumb = converted
        stored = False
        try:
            with self._lock:
                if self._previous is not None and self._thumb is not None and _thumbnail_mse(self._thumb, thumb) < self._mse_threshold:
                    return self._previous
                buffer = BytesIO()
                image.save(buffer, format="PNG")
                data = buffer.getvalue()
                shot = DesktopScreenshot(
                    data,
                    captured_at,
                    image.width,
                    image.height,
                    hashlib.sha256(data).hexdigest(),
                    thumbnail=thumb.tobytes(),
                )
                if self._thumb is not None:
                    self._thumb.close()
                self._thumb = thumb
                self._previous = shot
                stored = True
                return shot
        finally:
            if not stored:
                thumb.close()


_capture_encoder = ScreenshotEncoder()


def capture_desktop() -> DesktopScreenshot:
    if sys.platform != "win32":
        raise RuntimeError("本机桌面读取目前仅支持 Windows")
    with ImageGrab.grab(all_screens=False) as original:
        captured_at = datetime.now(timezone.utc).isoformat()
        image = original.convert("RGB")
    try:
        # 限制多模态输入尺寸，保留常见桌面文字；缩放和编码不占用事件循环。
        image.thumbnail((1920, 1920), Image.Resampling.LANCZOS)
        return _capture_encoder.encode(image, captured_at)
    finally:
        image.close()


def _thumbnail_bytes(shot: DesktopScreenshot) -> bytes:
    if shot.thumbnail:
        return shot.thumbnail
    with Image.open(BytesIO(shot.data)) as source:
        with source.convert("RGB") as rgb:
            with rgb.resize(_THUMBNAIL_SIZE, Image.Resampling.BILINEAR) as small:
                return small.tobytes()


def screen_change_ratio(previous: DesktopScreenshot, current: DesktopScreenshot) -> float:
    """在缩略图上计算明显变化的像素比例，过滤光标、时钟等小面积变化。"""
    if (previous.width, previous.height) != (current.width, current.height):
        return 1.0
    if previous.digest == current.digest:
        return 0.0
    before_bytes = _thumbnail_bytes(previous)
    after_bytes = _thumbnail_bytes(current)
    with (
        Image.frombytes("RGB", _THUMBNAIL_SIZE, before_bytes) as small_before,
        Image.frombytes("RGB", _THUMBNAIL_SIZE, after_bytes) as small_after,
        ImageChops.difference(small_before, small_after) as diff,
        diff.convert("L") as gray,
    ):
        histogram = gray.histogram()
    # 单像素亮度差不足 20/255 视为压缩、抗锯齿或轻微动画噪声。
    return sum(histogram[20:]) / (320 * 180)


class ScreenTimeline:
    """保留上一批末帧作起点和最新变化帧；队列有界，比较基准是上次保留的帧。"""

    def __init__(self) -> None:
        self.frames: List[DesktopScreenshot] = []
        self.changed = False

    def add(self, shot: DesktopScreenshot, threshold: float) -> bool:
        cached = (
            shot
            if shot.thumbnail
            else DesktopScreenshot(
                shot.data,
                shot.captured_at,
                shot.width,
                shot.height,
                shot.digest,
                thumbnail=_thumbnail_bytes(shot),
            )
        )
        if self.frames and screen_change_ratio(self.frames[-1], cached) < threshold:
            return False
        self.frames.append(cached)
        if len(self.frames) > 6:
            # 保留时间段起点和最近五个变化，舍弃过早的中间帧。
            del self.frames[1]
        self.changed = True
        return True

    def delivered(self) -> None:
        self.frames = self.frames[-1:]
        self.changed = False


def compose_screen_timeline(frames: List[DesktopScreenshot]) -> DesktopScreenshot:
    """从左到右、从上到下拼接变化帧，编号和时间均写入图片。"""
    if not 1 <= len(frames) <= 6:
        raise ValueError("屏幕时间线需要 1～6 帧")
    columns = min(2, len(frames))
    tile_width, tile_height, label_height = 960, 540, 32
    rows = (len(frames) + columns - 1) // columns
    with Image.new("RGB", (columns * tile_width, rows * (tile_height + label_height)), "#fff8ec") as canvas:
        draw = ImageDraw.Draw(canvas)
        font = ImageFont.load_default(size=18)
        for index, frame in enumerate(frames):
            left = index % columns * tile_width
            top = index // columns * (tile_height + label_height)
            # 标签使用 UTC ISO 时间，跨日期和时区时也不会误解先后。
            draw.text((left + 10, top + 8), f"#{index + 1}  {frame.captured_at}", fill="#1d1d1b", font=font)
            with Image.open(BytesIO(frame.data)) as source:
                source.thumbnail((tile_width - 8, tile_height - 8), Image.Resampling.LANCZOS)
                canvas.paste(source, (left + (tile_width - source.width) // 2,
                                     top + label_height + (tile_height - source.height) // 2))
            draw.rectangle((left, top, left + tile_width - 1, top + tile_height + label_height - 1), outline="#dcc4a3")
        buffer = BytesIO()
        canvas.save(buffer, format="PNG")
        data = buffer.getvalue()
        return DesktopScreenshot(data, frames[-1].captured_at, canvas.width, canvas.height,
                                 hashlib.sha256(data).hexdigest())
