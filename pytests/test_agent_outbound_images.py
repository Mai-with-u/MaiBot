"""独立 Agent 出站图片聊天作用域 DB 回溯与超限自动降采样测试。"""

from datetime import datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Optional

import os
import pytest
from PIL import Image

from src.agent import images as agent_images
from src.agent import messaging as agent_messaging
from src.common.data_models.message_component_data_model import (
    ForwardComponent,
    ForwardNodeComponent,
    ImageComponent,
    MessageSequence,
    ReplyComponent,
)
from src.maisaka.context.message_id_alias import to_display_message_id
from src.maisaka.context.messages import ContentContextMessage


def _make_png_bytes(width: int = 32, height: int = 32, color: tuple[int, int, int, int] = (40, 120, 220, 255)) -> bytes:
    buf = BytesIO()
    Image.new("RGBA", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_oversized_png_bytes(target_min_bytes: int = 3_100_000) -> bytes:
    """构造超过出站大小阈值的无损噪声 PNG（带 Alpha 通道）。"""
    width, height = 1200, 900
    raw = os.urandom(width * height * 4)
    img = Image.frombytes("RGBA", (width, height), raw)
    buf = BytesIO()
    img.save(buf, format="PNG", compress_level=0)
    data = buf.getvalue()
    assert len(data) > target_min_bytes
    return data


def _fake_session_message(message_id: str, components: List[Any]) -> Any:
    return SimpleNamespace(
        message_id=message_id,
        raw_message=SimpleNamespace(components=components),
    )


class _FakeService:
    def __init__(self, workspace: Path, agent_id: str = "agent_self") -> None:
        self.workspace = workspace
        self.agent_id = agent_id

    def image_path(self, reference: str) -> Path:
        return (self.workspace / reference).resolve()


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

    msg_compacted = _fake_session_message("584880728", [small_img])
    msg_reply = _fake_session_message("584880999", [ReplyComponent(target_message_id="584880728")])
    msg_forward = _fake_session_message(
        "584881111",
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
    msg_other_chat = _fake_session_message("999000111", [other_chat_img])

    db_by_chat = {
        chat_a: [msg_compacted, msg_reply, msg_forward],
        chat_b: [msg_other_chat],
    }

    def fake_get_message_by_id(message_id: str, chat_id: Optional[str] = None) -> Any:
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
    ) -> List[Any]:
        del start_time, end_time, limit_mode
        pool = db_by_chat.get(chat_id, [])
        return pool[-limit:] if limit > 0 else list(pool)

    async def empty_in_memory_sources(caller: str) -> dict[str, List[ImageComponent]]:
        del caller
        return {}

    from src.services import message_service

    monkeypatch.setattr(agent_messaging, "source_images", empty_in_memory_sources)
    monkeypatch.setattr(message_service, "get_message_by_id", fake_get_message_by_id)
    monkeypatch.setattr(message_service, "get_messages_by_time_in_chat", fake_get_messages_by_time_in_chat)

    service = _FakeService(tmp_path)

    # 1. 被上下文压缩裁出内存的消息：直接按 message_id 回溯，且普通小图保持 PNG 原始字节保真
    imgs, atts = await agent_images.resolve_images(service, chat_a, ["584880728"])  # type: ignore[arg-type]
    assert len(imgs) == 1
    assert imgs[0].binary_data == small_png
    assert atts[0]["path"].endswith(".png")

    # 2. 引用带图消息的纯文本回复：允许 1 跳追溯同一聊天内的被引用消息图片
    imgs_reply, _ = await agent_images.resolve_images(service, chat_a, ["584880999"])  # type: ignore[arg-type]
    assert len(imgs_reply) == 1
    assert imgs_reply[0].binary_data == small_png

    # 3. 合并转发节点中的图片：通过短显示别名与图片 binary_hash 均可回溯
    short_alias = to_display_message_id("584881111")
    imgs_alias, _ = await agent_images.resolve_images(service, chat_a, [short_alias])  # type: ignore[arg-type]
    assert len(imgs_alias) == 1
    assert imgs_alias[0].binary_data == nested_png

    imgs_hash, _ = await agent_images.resolve_images(service, chat_a, [nested_img.binary_hash])  # type: ignore[arg-type]
    assert len(imgs_hash) == 1
    assert imgs_hash[0].binary_data == nested_png

    # 4. 严格聊天隔离：chat_a 不可通过 message_id 或 hash 借用 chat_b 的图片
    with pytest.raises(ValueError, match="当前聊天上下文中没有图片"):
        await agent_images.resolve_images(service, chat_a, ["999000111"])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="当前聊天上下文中没有图片"):
        await agent_images.resolve_images(service, chat_a, [other_chat_img.binary_hash])  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_outbound_oversized_image_auto_downscales_while_inbound_preserves_original(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oversized_png = _make_oversized_png_bytes()
    oversized_img = ImageComponent(binary_hash="", binary_data=oversized_png)
    chat_id = "chat_big_image"

    async def fake_sources(caller: str) -> dict[str, List[ImageComponent]]:
        assert caller == chat_id
        return {"big_msg_1": [oversized_img]}

    monkeypatch.setattr(agent_messaging, "source_images", fake_sources)
    service = _FakeService(tmp_path)

    # 出站超过 2.8 MB 自动转为 JPEG 并压到限额以内
    out_imgs, out_atts = await agent_images.resolve_images(service, chat_id, ["big_msg_1"])  # type: ignore[arg-type]
    assert len(out_imgs) == 1
    assert len(out_imgs[0].binary_data) <= agent_images.OUTBOUND_ACP_MAX_IMAGE_BYTES
    assert out_atts[0]["path"].endswith(".jpeg")
    with Image.open(BytesIO(out_imgs[0].binary_data)) as decoded:
        assert decoded.format == "JPEG"
        assert decoded.mode == "RGB"

    # 入站（Agent -> IM 聊天）保留原始无损字节不做强制压缩
    ws_img = tmp_path / "generated.png"
    ws_img.write_bytes(oversized_png)
    in_imgs, in_atts = await agent_images.resolve_images(service, service.agent_id, ["generated.png"])  # type: ignore[arg-type]
    assert len(in_imgs) == 1
    assert in_imgs[0].binary_data == oversized_png
    assert in_atts[0]["path"].endswith(".png")


def test_fit_outbound_image_bytes_applies_exif_transpose() -> None:
    """带 EXIF 90° 旋转标记的大图转 JPEG 时应先正确旋正尺寸。"""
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


@pytest.mark.asyncio
async def test_source_images_falls_back_to_raw_message_components_and_skips_empty_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.chat.heart_flow.heartflow_manager import heartflow_manager

    raw_png = _make_png_bytes(16, 16, (10, 20, 30, 255))
    img_with_hash = ImageComponent(binary_hash="", binary_data=raw_png)
    img_empty_hash = ImageComponent(binary_hash="", binary_data=b"")

    class _EmptyMediaSequenceMessage(ContentContextMessage):
        @property
        def media_sequence(self) -> MessageSequence:
            return MessageSequence([])

    fake_msg = _EmptyMediaSequenceMessage(
        raw_message=MessageSequence([img_with_hash, img_empty_hash]),
        visible_text="[图片]",
        timestamp=datetime.now(),
        message_id="msg_raw_only_1",
    )
    fake_runtime = SimpleNamespace(_chat_history=[fake_msg])

    async def fake_get_chat(session_id: str) -> Any:
        assert session_id == "chat_raw_fallback"
        return fake_runtime

    monkeypatch.setattr(heartflow_manager, "get_or_create_heartflow_chat", fake_get_chat)

    available = await agent_messaging.source_images("chat_raw_fallback")
    assert "msg_raw_only_1" in available
    assert to_display_message_id("msg_raw_only_1") in available
    assert img_with_hash.binary_hash in available
    assert "" not in available
