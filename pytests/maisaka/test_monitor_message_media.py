from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest.mock import AsyncMock, Mock

from sqlalchemy import event
from sqlmodel import SQLModel, Session, create_engine

import asyncio
import threading

import pytest

from src.chat.message_receive.message import SessionMessage
from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import (
    EmojiComponent,
    ImageComponent,
    MessageSequence,
    TextComponent,
)
from src.common.database.database_model import Images, ImageType
from src.maisaka import runtime as runtime_module
from src.maisaka.context.messages import InternalContextMessage, LLMContextMessage
from src.maisaka.monitor.event_store import sanitize_monitor_payload
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.maisaka.visual import chat_history_refresher as refresher


def test_monitor_batches_media_paths_and_placeholder_descriptions() -> None:
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.tables["images"].create(engine)
    with Session(engine) as session:
        session.add_all(
            [
                Images(
                    image_hash="same", image_type=ImageType.IMAGE, description=" 图 ", full_path="a", vlm_processed=True
                ),
                Images(image_hash="same", image_type=ImageType.EMOJI, description="笑", full_path="b"),
                Images(image_hash="wait", image_type=ImageType.IMAGE, description="未完成", full_path="c"),
                Images(
                    image_hash="gone",
                    image_type=ImageType.EMOJI,
                    description="缺文件",
                    full_path="d",
                    no_file_flag=True,
                ),
            ]
        )
        session.commit()
        queries: List[Any] = []

        @event.listens_for(engine, "before_cursor_execute")
        def record_query(conn, cursor, statement, parameters, context, executemany) -> None:
            queries.append(parameters)

        payload = {
            "media": [
                {"kind": "image", "hash": "same", "text": "[图片，识别中.....]", "data_url": "large"},
                {"kind": "image", "hash": "same", "text": "用户提供的说明"},
                {"kind": "emoji", "hash": "same", "text": "[表情包]"},
                {"kind": "image", "hash": "wait", "text": "[图片，识别中.....]"},
                {"kind": "emoji", "hash": "gone", "text": "[表情包]"},
            ],
            "nested": ({"kind": "image", "hash": "same", "text": "[图片，识别中.....]"},),
        }
        result = sanitize_monitor_payload(payload, session=session)

    assert queries == [("same", "wait", "gone")]
    assert [item.get("path") for item in result["media"]] == ["a", "a", "b", "c", None]
    assert [item["text"] for item in result["media"]] == [
        "[图片：图]",
        "用户提供的说明",
        "[表情包: 笑]",
        "[图片，识别中.....]",
        "[表情包]",
    ]
    assert result["nested"] == [result["media"][0]]
    assert payload["media"][0]["text"] == "[图片，识别中.....]"
    assert "data_url" not in result["media"][0]
    engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("outgoing", "history_first"), [(False, False), (True, False), (False, True)])
async def test_monitor_updates_duplicate_images_off_loop(
    monkeypatch: pytest.MonkeyPatch, outgoing: bool, history_first: bool
) -> None:
    runtime = object.__new__(MaisakaHeartFlowChatting)
    runtime.session_id = "monitor-images"
    runtime.log_prefix = "[测试]"
    message = SessionMessage(message_id="m1", timestamp=datetime.now(), platform="qq")
    message.message_info = MessageInfo(user_info=UserInfo("sender", "发送者"))
    image = ImageComponent(binary_hash="hash")
    duplicate = ImageComponent(binary_hash="hash", content="[图片，识别中.....]")
    message.raw_message = MessageSequence([image, TextComponent("正文"), duplicate])
    reads: List[Tuple[int, List[str]]] = []
    messages: List[Dict[str, Any]] = []
    updated = asyncio.Event()

    def read_images(hashes: List[str], kind: ImageType) -> Dict[str, refresher._ImageRecordView]:
        reads.append((threading.get_ident(), hashes))
        return {"hash": refresher._ImageRecordView("描述", True, False)}

    async def emitted(**kwargs: Any) -> None:
        messages.append(kwargs)
        if len(messages) == 2:
            updated.set()

    monkeypatch.setattr(refresher.config_manager, "is_vlm_task_configured", lambda: True)
    monkeypatch.setattr(refresher, "_MONITOR_PENDING_IMAGE_REFRESHERS", {})
    monkeypatch.setattr(refresher, "_load_image_record_views", read_images)
    monkeypatch.setattr(runtime_module, "emit_message_sent" if outgoing else "emit_message_ingested", emitted)
    monkeypatch.setattr(runtime_module, "emit_message_updated", emitted)
    if outgoing:
        runtime._emit_monitor_message_sent(message=message, speaker_name="发送者", source_kind="bot")
    else:
        runtime._emit_monitor_message_ingested(message)
    assert not reads
    assert len(refresher._MONITOR_PENDING_IMAGE_REFRESHERS["hash"]) == 1
    if history_first:
        image.content = duplicate.content = "[图片：描述]"
    refresher.log_tracked_image_recognition_completed("hash")
    await asyncio.wait_for(updated.wait(), timeout=3)

    assert len(reads) == 1
    assert reads[0][0] != threading.get_ident()
    assert reads[0][1] == ["hash"]
    assert not refresher._MONITOR_PENDING_IMAGE_REFRESHERS
    assert image.content == duplicate.content == "[图片：描述]"
    assert [item["content"] for item in messages] == ["正文", "正文"]
    assert [media["text"] for media in messages[0]["media"]] == ["[图片，识别中.....]"] * 2
    assert [media["text"] for media in messages[1]["media"]] == ["[图片：描述]"] * 2


@pytest.mark.asyncio
async def test_history_batches_pending_media_and_updates_on_main_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'history.db'}")
    SQLModel.metadata.tables["images"].create(engine)
    with Session(engine) as session:
        session.add_all(
            [
                Images(
                    image_hash="photo", image_type=ImageType.IMAGE, description="图", full_path="a", vlm_processed=True
                ),
                Images(image_hash="sticker", image_type=ImageType.EMOJI, description="笑", full_path="b"),
            ]
        )
        session.commit()

    reads: List[Tuple[int, Any]] = []
    writes: List[int] = []

    @event.listens_for(engine, "before_cursor_execute")
    def record_query(conn, cursor, statement, parameters, context, executemany) -> None:
        reads.append((threading.get_ident(), parameters))

    apply_descriptions = refresher._apply_visual_descriptions

    def track_apply(*args: Any) -> bool:
        writes.append(threading.get_ident())
        return apply_descriptions(*args)

    monkeypatch.setattr(refresher, "get_db_session", lambda auto_commit: Session(engine))
    monkeypatch.setattr(refresher, "_apply_visual_descriptions", track_apply)
    history: List[LLMContextMessage] = [
        InternalContextMessage(
            raw_message=MessageSequence([ImageComponent(binary_hash="photo"), EmojiComponent(binary_hash="sticker")]),
            visible_text="",
            timestamp=datetime.now(),
        )
        for _ in range(100)
    ]
    for expected in (100, 0):
        assert (
            await refresher.refresh_chat_history_visual_placeholders(
                chat_history=history,
                build_history_message=AsyncMock(),
                build_visible_text=Mock(),
            )
            == expected
        )
    assert [params for _, params in reads] == [("photo", "IMAGE"), ("sticker", "EMOJI")]
    assert all(thread != threading.get_ident() for thread, _ in reads)
    assert set(writes) == {threading.get_ident()}
    assert all(message.processed_plain_text == "[图片：图][表情包: 笑]" for message in history)
    engine.dispose()
