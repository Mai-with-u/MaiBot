"""独立 Agent 出站图片聊天作用域 DB 回溯与超限自动降采样测试。"""

from datetime import datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, cast

import os
import pytest
from PIL import Image

from src.agent import images as agent_images
from src.agent import messaging as agent_messaging
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.message_component_data_model import (
    ForwardComponent,
    ForwardNodeComponent,
    ImageComponent,
    MessageSequence,
    ReplyComponent,
    TextComponent,
)
from src.maisaka.context.message_id_alias import to_display_message_id
from src.maisaka.context.messages import ContentContextMessage


def _make_png_bytes(width: int = 32, height: int = 32, color: tuple[int, int, int, int] = (40, 120, 220, 255)) -> bytes:
    buf = BytesIO()
    Image.new("RGBA", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_oversized_png_bytes(target_min_bytes: int = 2_400_000) -> bytes:
    """构造超过出站大小阈值的无损噪声 PNG（带 Alpha 通道）。"""
    width, height = 1000, 800
    raw = os.urandom(width * height * 4)
    img = Image.frombytes("RGBA", (width, height), raw)
    buf = BytesIO()
    img.save(buf, format="PNG", compress_level=0)
    data = buf.getvalue()
    assert len(data) > target_min_bytes
    return data


def _make_session_message(message_id: str, components: List[Any]) -> SessionMessage:
    msg = SessionMessage(message_id=message_id, timestamp=datetime.now(), platform="qq")
    msg.raw_message = MessageSequence(components)
    return msg


class _FakeService:
    def __init__(self, workspace: Path, agent_id: str = "agent_self") -> None:
        self.workspace = workspace
        self.agent_id = agent_id

    def image_path(self, reference: str) -> Path:
        workspace = self.workspace.resolve()
        path = (workspace / Path(reference).expanduser()).resolve()
        if not path.is_relative_to(workspace):
            raise ValueError("附图必须位于当前 Agent 工作目录。")
        return path


@pytest.mark.asyncio
async def test_outbound_image_db_fallback_handles_compacted_reply_alias_hash_and_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat_a = "chat_group_alpha"
    chat_b = "chat_group_beta"

    small_png = _make_png_bytes(48, 36, (25, 160, 90, 255))
    small_img = ImageComponent(binary_hash="", binary_data=small_png)

    nested_png = _make_png_bytes(24, 24, (200, 80, 40, 255))
    nested_img = ImageComponent(binary_hash="", binary_data=nested_png)

    other_chat_png = _make_png_bytes(20, 20, (90, 90, 90, 255))
    other_chat_img = ImageComponent(binary_hash="", binary_data=other_chat_png)

    msg_compacted = _make_session_message("584880728", [small_img])
    msg_reply = _make_session_message("584880999", [ReplyComponent(target_message_id="584880728")])
    msg_text_only = _make_session_message("584881000", [TextComponent("纯文本消息")])
    msg_forward = _make_session_message(
        "ROBOT1.0_forward_584881111",
        [
            ForwardNodeComponent(
                [
                    ForwardComponent(
                        user_id="u1",
                        user_nickname="Alice",
                        message_id="fwd_1",
                        content=[nested_img],
                    )
                ]
            )
        ],
    )
    msg_other_chat = _make_session_message("999000111", [other_chat_img])

    db_by_chat: Dict[str, List[SessionMessage]] = {
        chat_a: [msg_compacted, msg_reply, msg_text_only, msg_forward],
        chat_b: [msg_other_chat],
    }
    recent_scan_calls = 0

    def fake_get_message_by_id(message_id: str, chat_id: Optional[str] = None) -> Optional[SessionMessage]:
        pool = db_by_chat.get(chat_id or "", [])
        for item in pool:
            if item.message_id == message_id:
                return item
        return None

    def fake_get_messages_by_time_in_chat(
        chat_id: str,
        start_time: float,
        end_time: float,
        limit: int = 0,
        limit_mode: str = "latest",
    ) -> List[SessionMessage]:
        nonlocal recent_scan_calls
        recent_scan_calls += 1
        del start_time, end_time, limit_mode
        pool = db_by_chat.get(chat_id, [])
        return pool[-limit:] if limit > 0 else list(pool)

    async def empty_in_memory_sources(caller: str) -> Dict[str, List[ImageComponent]]:
        del caller
        return {}

    from src.services import message_service

    monkeypatch.setattr(agent_messaging, "source_images", empty_in_memory_sources)
    monkeypatch.setattr(message_service, "get_message_by_id", fake_get_message_by_id)
    monkeypatch.setattr(message_service, "get_messages_by_time_in_chat", fake_get_messages_by_time_in_chat)

    service = cast(Any, _FakeService(tmp_path))

    # 1. 被上下文压缩裁出内存的消息：直接按 message_id 回溯，且普通小图保持 PNG 原始字节保真
    imgs, atts = await agent_images.resolve_images(service, chat_a, ["584880728"])
    assert len(imgs) == 1
    assert imgs[0].binary_data == small_png
    assert atts[0]["path"].endswith(".png")

    # 2. 引用带图消息的纯文本回复：允许 1 跳追溯同一聊天内的被引用消息图片
    imgs_reply, _ = await agent_images.resolve_images(service, chat_a, ["584880999"])
    assert len(imgs_reply) == 1
    assert imgs_reply[0].binary_data == small_png

    # 3. 精确命中无图消息时应直接返回空并报错，不再冗余扫描最近 200 条消息
    assert recent_scan_calls == 0
    with pytest.raises(ValueError, match="当前聊天上下文中没有图片"):
        await agent_images.resolve_images(service, chat_a, ["584881000"])
    assert recent_scan_calls == 0

    # 4. 合并转发节点中的图片：通过短显示别名与图片 binary_hash 均可回溯
    short_alias = to_display_message_id(msg_forward.message_id)
    assert short_alias != msg_forward.message_id
    imgs_alias, _ = await agent_images.resolve_images(service, chat_a, [short_alias])
    assert recent_scan_calls == 1
    assert len(imgs_alias) == 1
    assert imgs_alias[0].binary_data == nested_png

    imgs_hash, _ = await agent_images.resolve_images(service, chat_a, [nested_img.binary_hash])
    assert len(imgs_hash) == 1
    assert imgs_hash[0].binary_data == nested_png

    # 5. 严格聊天隔离：chat_a 不可通过 message_id 或 hash 借用 chat_b 的图片
    with pytest.raises(ValueError, match="当前聊天上下文中没有图片"):
        await agent_images.resolve_images(service, chat_a, ["999000111"])
    with pytest.raises(ValueError, match="当前聊天上下文中没有图片"):
        await agent_images.resolve_images(service, chat_a, [other_chat_img.binary_hash])


@pytest.mark.asyncio
async def test_outbound_image_db_error_propagates_instead_of_being_swallowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def empty_in_memory_sources(caller: str) -> Dict[str, List[ImageComponent]]:
        del caller
        return {}

    def broken_get_message_by_id(message_id: str, chat_id: Optional[str] = None) -> Optional[SessionMessage]:
        del message_id, chat_id
        raise RuntimeError("sqlite busy")

    from src.services import message_service

    monkeypatch.setattr(agent_messaging, "source_images", empty_in_memory_sources)
    monkeypatch.setattr(message_service, "get_message_by_id", broken_get_message_by_id)

    service = cast(Any, _FakeService(tmp_path))
    with pytest.raises(RuntimeError, match="sqlite busy"):
        await agent_images.resolve_images(service, "chat_db_err", ["584880728"])


@pytest.mark.asyncio
async def test_outbound_oversized_image_auto_downscales_while_inbound_preserves_original_and_strips_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oversized_png = _make_oversized_png_bytes()
    oversized_img = ImageComponent(binary_hash="", binary_data=oversized_png)
    chat_id = "chat_big_image"

    async def fake_sources(caller: str) -> Dict[str, List[ImageComponent]]:
        assert caller == chat_id
        return {"big_msg_1": [oversized_img]}

    monkeypatch.setattr(agent_messaging, "source_images", fake_sources)
    service = cast(Any, _FakeService(tmp_path))

    # 出站超过阈值自动转为 JPEG 并压到限额以内
    out_imgs, out_atts = await agent_images.resolve_images(service, chat_id, [" big_msg_1 "])
    assert len(out_imgs) == 1
    assert len(out_imgs[0].binary_data) <= agent_images.OUTBOUND_ACP_MAX_IMAGE_BYTES
    assert out_atts[0]["path"].endswith(".jpeg")
    with Image.open(BytesIO(out_imgs[0].binary_data)) as decoded:
        assert decoded.format == "JPEG"
        assert decoded.mode == "RGB"

    # 入站（Agent -> IM 聊天）保留原始无损字节，并正确处理首尾空白路径
    ws_img = tmp_path / "generated.png"
    ws_img.write_bytes(oversized_png)
    in_imgs, in_atts = await agent_images.resolve_images(service, service.agent_id, ["  generated.png  "])
    assert len(in_imgs) == 1
    assert in_imgs[0].binary_data == oversized_png
    assert in_atts[0]["path"].endswith(".png")


def test_fit_outbound_image_bytes_applies_exif_transpose_and_trns_transparency() -> None:
    """带 EXIF 90° 旋转标记或 RGB+tRNS 透明块的超限图应先旋正/合白底再转 JPEG。"""
    raw = os.urandom(400 * 200 * 3)
    img = Image.frombytes("RGB", (400, 200), raw)
    exif = Image.Exif()
    exif[274] = 6  # Orientation: Rotate 90 CW
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=98, exif=exif)
    rotated_bytes = buf.getvalue()

    fitted = agent_images._fit_outbound_image_bytes(rotated_bytes, max_bytes=len(rotated_bytes) - 1)
    assert len(fitted) < len(rotated_bytes)
    with Image.open(BytesIO(fitted)) as out:
        assert out.format == "JPEG"
        assert out.size[1] > out.size[0]

    # RGB PNG + tRNS 透明色（黑色作为透明色）应通过 has_transparency_data 合成白底
    trns_large = Image.new("RGB", (320, 320), (0, 0, 0))
    trns_large_buf = BytesIO()
    trns_large.save(trns_large_buf, format="PNG", transparency=(0, 0, 0), compress_level=0)
    trns_large_bytes = trns_large_buf.getvalue()
    fitted_trns_bytes = agent_images._fit_outbound_image_bytes(trns_large_bytes, max_bytes=len(trns_large_bytes) - 1)
    with Image.open(BytesIO(fitted_trns_bytes)) as out_trns:
        assert out_trns.format == "JPEG"
        pixel = out_trns.getpixel((16, 16))
        assert isinstance(pixel, tuple)
        assert pixel[0] > 240 and pixel[1] > 240 and pixel[2] > 240


def test_fit_outbound_image_bytes_clamps_jpeg_max_dimension() -> None:
    """超过 JPEG 单边像素上限（65500px）的超长条图应先等比限缩再压缩。"""
    width, height = 66_000, 16
    raw = os.urandom(width * height * 3)
    img = Image.frombytes("RGB", (width, height), raw)
    buf = BytesIO()
    img.save(buf, format="PNG", compress_level=0)
    tall_or_wide_bytes = buf.getvalue()
    assert len(tall_or_wide_bytes) > agent_images.OUTBOUND_ACP_MAX_IMAGE_BYTES

    fitted = agent_images._fit_outbound_image_bytes(tall_or_wide_bytes)
    assert len(fitted) <= agent_images.OUTBOUND_ACP_MAX_IMAGE_BYTES
    with Image.open(BytesIO(fitted)) as out:
        assert out.format == "JPEG"
        assert max(out.size) <= agent_images.OUTBOUND_JPEG_MAX_DIMENSION


@pytest.mark.asyncio
async def test_source_images_skips_empty_binary_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.chat.heart_flow.heartflow_manager import heartflow_manager

    raw_png = _make_png_bytes(16, 16, (10, 20, 30, 255))
    img_with_hash = ImageComponent(binary_hash="", binary_data=raw_png)
    img_empty_hash = ImageComponent(binary_hash="", binary_data=b"")

    fake_msg = ContentContextMessage(
        raw_message=MessageSequence([img_with_hash, img_empty_hash]),
        visible_text="[图片]",
        timestamp=datetime.now(),
        message_id="msg_mem_1",
    )
    fake_runtime = SimpleNamespace(_chat_history=[fake_msg])

    async def fake_get_chat(session_id: str) -> Any:
        assert session_id == "chat_mem_skip_empty"
        return fake_runtime

    monkeypatch.setattr(heartflow_manager, "get_or_create_heartflow_chat", fake_get_chat)

    available = await agent_messaging.source_images("chat_mem_skip_empty")
    assert "msg_mem_1" in available
    assert to_display_message_id("msg_mem_1") in available
    assert img_with_hash.binary_hash in available
    assert "" not in available


def test_relay_image_prune_atomic_write_and_binary_search_jpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AGENT-P3-06: 中转图片配额清理跳过 .tmp 与 protected、原子落盘且 JPEG 压缩采用二分搜索。"""
    folder = tmp_path / "relay"
    folder.mkdir(parents=True, exist_ok=True)
    oldest = folder / "a_old.jpg"
    middle = folder / "b_mid.jpg"
    newest = folder / "c_new.jpg"
    protected = folder / "d_protected.jpg"
    tmp_file = folder / ".d_tmp.jpg.tmp"

    for idx, (path, payload) in enumerate(
        [(oldest, b"a" * 80), (middle, b"b" * 80), (newest, b"c" * 80), (protected, b"p" * 80), (tmp_file, b"t" * 80)],
        start=1,
    ):
        path.write_bytes(payload)
        os.utime(path, (1000 + idx, 1000 + idx))

    agent_images._prune_relay_images(folder, max_bytes=200, max_files=2, protected=protected)
    assert not oldest.exists()
    assert not middle.exists()
    assert protected.exists()
    assert tmp_file.exists()
    assert newest.exists()

    # 构造平滑复杂图测试 _fit_outbound_image_bytes 二分搜索（编码次数远少于线性枚举）
    img = Image.new("RGB", (600, 600))
    pixels = [(x * 7 % 256, y * 11 % 256, (x ^ y) * 5 % 256) for y in range(600) for x in range(600)]
    img.putdata(pixels)
    buf = BytesIO()
    img.save(buf, format="PNG")
    raw_png = buf.getvalue()

    save_calls = 0
    orig_save = Image.Image.save

    def _spy_save(self: Image.Image, *args: Any, **kwargs: Any) -> Any:
        nonlocal save_calls
        save_calls += 1
        return orig_save(self, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "save", _spy_save)
    fitted = agent_images._fit_outbound_image_bytes(raw_png, max_bytes=60_000)
    assert len(fitted) <= 60_000
    assert save_calls <= 10
