from base64 import b64encode
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from sqlalchemy import Table
from sqlalchemy.orm import sessionmaker
from sqlmodel import Session, create_engine, select

import pytest

from src.chat.message_receive.message import SessionMessage
from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import (
    ForwardComponent,
    ForwardNodeComponent,
    MessageSequence,
    VoiceComponent,
)
from src.common.database import database
from src.common.database.database_model import BinaryData, Messages
from src.common.utils.utils_file import FileUtils
from src.common.utils.utils_message import MessageUtils
from src.maisaka.monitor.message_payload import build_monitor_message_media
from src.maisaka.monitor.voice_media import restore_legacy_voice_media
from src.webui.routers.chat.serializers import serialize_message_sequence


def _table(model: type[Any]) -> Table:
    table = cast(Any, model).__table__
    if not isinstance(table, Table):
        raise TypeError(f"{model.__name__} 没有 SQLAlchemy Table")
    return table


def test_voice_history_restores_original_audio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine("sqlite://")
    _table(BinaryData).create(engine)
    _table(Messages).create(engine)
    monkeypatch.setattr(database, "initialize_database", lambda: None)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(engine, class_=Session, autoflush=False))
    monkeypatch.setenv("MAIBOT_INSTANCE_DIR", str(tmp_path))

    data = b"ID3" + bytes(range(256))
    message = SessionMessage(message_id="voice-1", timestamp=datetime.now(), platform="internal")
    message.message_info = MessageInfo(UserInfo("bot", "Bot"))
    message.session_id = "private-chat"
    message.reply_frequency = 1
    message.raw_message = MessageSequence([]).voice(data, "你好").voice(data, "再听一次")
    MessageUtils.store_message_to_db(message)
    assert all(
        comp.binary_data == b""
        for comp in message.raw_message.components
        if isinstance(comp, VoiceComponent)
    )

    with Session(engine) as session:
        history = SessionMessage.from_db_instance(session.exec(select(Messages)).one()).raw_message
        path = tmp_path / session.exec(select(BinaryData)).one().full_path
        old_sent = {"schema_version": 1, "session_id": message.session_id, "message_id": message.message_id, "media": []}
        other_chat = {**old_sent, "session_id": "other-chat"}
        restore_legacy_voice_media(session, [
            {"event": "message.sent", "data": old_sent}, {"event": "message.ingested", "data": other_chat},
        ])
    assert old_sent["media"] == build_monitor_message_media(message)
    assert [item["kind"] for item in old_sent["media"]] == ["voice", "voice"]
    assert not other_chat["media"]
    expected = {"type": "voice", "data": f"data:audio/mpeg;base64,{b64encode(data).decode()}"}
    assert path.read_bytes() == data
    assert serialize_message_sequence(message.raw_message) == [expected, expected]
    assert serialize_message_sequence(history) == [expected, expected]

    path.unlink()
    assert serialize_message_sequence(history) == [
        {"type": "text", "data": "你好"}, {"type": "text", "data": "再听一次"},
    ]
    engine.dispose()


def _setup_file_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """创建跨线程可用的文件型 SQLite 测试库并隔离实例目录。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'voice_e2e.db'}")
    _table(BinaryData).create(engine)
    _table(Messages).create(engine)
    monkeypatch.setattr(database, "initialize_database", lambda: None)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(engine, class_=Session, autoflush=False))
    monkeypatch.setenv("MAIBOT_INSTANCE_DIR", str(tmp_path))
    return engine


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enable_asr", "preset_content", "expected_text"),
    [
        (True, "", "[语音: 测试语音]"),
        (False, "", "[语音消息]"),
        (True, "[语音: 预填内容]", "[语音: 预填内容]"),
    ],
)
async def test_inbound_voice_process_and_store_persists_audio_for_playback_and_to_seg(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    enable_asr: bool,
    preset_content: str,
    expected_text: str,
) -> None:
    """入站语音预处理清空字节前必须先落盘并写入 BinaryData，确保 WebUI 播放与 to_seg() 正常。"""
    engine = _setup_file_db(tmp_path, monkeypatch)
    data = b"ID3" + bytes(range(256))

    async def _fake_asr(voice_bytes: bytes) -> str:
        assert voice_bytes == data
        return "测试语音"

    monkeypatch.setattr("src.common.utils.utils_voice.get_voice_text", _fake_asr)

    message = SessionMessage(message_id="voice-inbound-1", timestamp=datetime.now(), platform="qq")
    message.message_info = MessageInfo(UserInfo("user-1", "Tester"))
    message.session_id = "private-chat"
    message.reply_frequency = 1
    message.raw_message = MessageSequence([]).voice(data, preset_content)

    try:
        await message.process(
            enable_heavy_media_analysis=False,
            enable_voice_transcription=enable_asr,
        )
        voice_comp = message.raw_message.components[0]
        assert isinstance(voice_comp, VoiceComponent)
        assert voice_comp.content == expected_text
        assert voice_comp.binary_data == b""
        assert voice_comp.binary_hash

        await MessageUtils.store_message_to_db_async(message)

        with Session(engine) as session:
            db_record = session.exec(select(BinaryData)).one()
            assert db_record.data_hash == voice_comp.binary_hash
            assert (tmp_path / db_record.full_path).read_bytes() == data
            history = SessionMessage.from_db_instance(session.exec(select(Messages)).one()).raw_message

        expected_url = f"data:audio/mpeg;base64,{b64encode(data).decode()}"
        assert serialize_message_sequence(history) == [{"type": "voice", "data": expected_url}]

        restored_voice = history.components[0]
        assert isinstance(restored_voice, VoiceComponent)
        seg = await restored_voice.to_seg()
        assert seg.type == "voice"
        assert seg.data == b64encode(data).decode("ascii")

        media_items = build_monitor_message_media(message)
        assert len(media_items) == 1
        assert media_items[0]["kind"] == "voice"
        assert media_items[0]["hash"] == voice_comp.binary_hash
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_forward_voice_component_persists_audio_through_process_and_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """合并转发节点中的语音组件在预处理与入库后也能完整保留音频原件并清空内存字节。"""
    engine = _setup_file_db(tmp_path, monkeypatch)
    data = b"ID3" + bytes(range(128))
    forward_voice = MessageSequence([]).voice(data, "").components[0]
    assert isinstance(forward_voice, VoiceComponent)

    message = SessionMessage(message_id="voice-forward-1", timestamp=datetime.now(), platform="qq")
    message.message_info = MessageInfo(UserInfo("user-1", "Tester"))
    message.session_id = "group-chat"
    message.reply_frequency = 1
    message.raw_message = MessageSequence(
        [
            ForwardNodeComponent(
                [ForwardComponent(user_nickname="Alice", message_id="fwd-1", content=[forward_voice], user_id="u1")]
            )
        ]
    )

    try:
        await message.process(enable_heavy_media_analysis=False, enable_voice_transcription=False)
        assert forward_voice.binary_data == b""
        assert forward_voice.binary_hash

        await MessageUtils.store_message_to_db_async(message)
        assert FileUtils.read_voice(forward_voice.binary_hash) == data
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_process_voice_component_preserves_binary_when_persist_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """语音落盘或写库失败时必须上抛异常并保留原始字节，避免静默丢数据。"""
    engine = _setup_file_db(tmp_path, monkeypatch)
    data = b"ID3" + bytes(range(64))

    def _boom(_session: Any, _voice_bytes: bytes, **_kwargs: Any) -> str:
        raise OSError("disk full")

    monkeypatch.setattr(FileUtils, "store_voice", staticmethod(_boom))

    message = SessionMessage(message_id="voice-err-1", timestamp=datetime.now(), platform="qq")
    component = VoiceComponent(binary_hash="init-hash", binary_data=data)

    try:
        with pytest.raises(OSError, match="disk full"):
            await message.process_voice_component(component)
        assert component.binary_data == data
    finally:
        engine.dispose()
