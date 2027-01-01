from base64 import b64decode, b64encode
from datetime import datetime
from fastapi import FastAPI
from fastapi.testclient import TestClient
from io import BytesIO
from pathlib import Path
from sqlalchemy import Table
from sqlalchemy.orm import sessionmaker
from sqlmodel import Session, create_engine, select
from typing import Any, cast

import hashlib
import pysilk
import pytest
import wave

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
from src.maisaka.monitor.voice_media import monitor_voice_item, restore_legacy_voice_media
from src.webui.routers import system
from src.webui.routers.chat.serializers import serialize_message_sequence
from src.webui.services import voice_playback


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


@pytest.mark.parametrize("tencent", [True, False])
def test_silk_playback_preserves_voice_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tencent: bool) -> None:
    engine = _setup_file_db(tmp_path, monkeypatch)
    monkeypatch.setattr(system, "_DATA_DIR", tmp_path / "data")
    encoded = BytesIO()
    pysilk.encode(BytesIO(bytes(4800)), encoded, 24000, 24000, tencent=tencent)
    data = encoded.getvalue()
    if not tencent:
        data += b"\xff\xff"
    digest = hashlib.sha256(data).hexdigest()
    try:
        with Session(engine) as session:
            if tencent:
                # 旧版将未识别的 QQ 语音原样存为 .bin。
                path = Path("data", "voices", f"{digest}.bin")
                (tmp_path / path).parent.mkdir(parents=True)
                (tmp_path / path).write_bytes(data)
                session.add(BinaryData(data_hash=digest, full_path=path.as_posix()))
            else:
                assert FileUtils.store_voice(session, data) == digest
            session.commit()

        voice = VoiceComponent(binary_hash=digest, content="语音")
        first, repeated = serialize_message_sequence(MessageSequence([voice, voice]))
        original_url = monitor_voice_item(digest, "语音", 0)["url"]
        assert first == repeated
        assert first == {
            "type": "voice",
            "data": f"data:audio/silk;base64,{b64encode(data).decode()}",
            "playback_url": f"{original_url}?playback=true",
        }
        app = FastAPI()
        app.include_router(system.router, prefix="/api/webui")
        with TestClient(app) as client:
            playback = client.get(first["playback_url"])
            original = client.get(original_url)
        assert playback.status_code == 200
        assert playback.headers["content-type"] == "audio/wav"
        with wave.open(BytesIO(playback.content)) as wav:
            assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()) == (1, 2, 24000, 2400)
        assert original.headers["content-type"] == "audio/silk"
        assert original.content == FileUtils.read_voice(digest) == data
        inline = serialize_message_sequence(MessageSequence([]).voice(data, "语音"))[0]
        assert inline["data"] == first["data"]
        assert b64decode(inline["playback_url"].split(",", 1)[1]) == playback.content
    finally:
        engine.dispose()


def test_silk_playback_checks_decoded_size_before_decoding(monkeypatch: pytest.MonkeyPatch) -> None:
    encoded = BytesIO()
    pysilk.encode(BytesIO(bytes(1920)), encoded, 24000, 24000)
    monkeypatch.setattr(voice_playback, "_MAX_PACKETS", 1)
    with pytest.raises(ValueError, match="超过 64 MiB"):
        voice_playback.silk_to_wav(encoded.getvalue())


@pytest.mark.parametrize("data", [b"\x02#!SILK_V3", b"#!SILK_V3\x08\x00trunc", b"#!SILK_V3\xfe\xff"])
def test_invalid_silk_playback_reports_error_and_preserves_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: bytes
) -> None:
    engine = _setup_file_db(tmp_path, monkeypatch)
    monkeypatch.setattr(system, "_DATA_DIR", tmp_path / "data")
    try:
        with Session(engine) as session:
            digest = FileUtils.store_voice(session, data)
            session.commit()
        app = FastAPI()
        app.include_router(system.router)
        url = f"/system/maisaka-monitor/media/voice/{digest}"
        with TestClient(app) as client:
            assert client.get(url, params={"playback": True}).status_code == 422
            assert client.get(url).content == data
    finally:
        engine.dispose()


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
