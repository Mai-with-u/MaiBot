from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, Mock
import asyncio
import gc
import inspect
import json
import weakref

from PIL import Image
import pytest
from fastapi import WebSocket
from sqlmodel import Session, SQLModel, create_engine

from src.chat.message_receive.chat_manager import chat_manager
from src.common.database.database_model import ImageType, Images
from src.core.internal_chat import INTERNAL_CHAT_PLATFORM, INTERNAL_CHAT_USER_ID
from src.desktop_pet import rendering, remote_server
from src.desktop_pet.attachments import read_request
from src.desktop_pet.rendering import render_history_events
from src.desktop_pet.remote_server import RecentRequests, RemotePeer, validate_chat_request, validate_event, validate_hello
from src.desktop_pet.service import DesktopPetService
from src.maisaka.monitor import event_store


def test_remote_history_accepts_cursor_requests():
    validate_event({"type": "history", "request_id": "page-1", "cursors": {}})
    validate_event({"type": "history", "request_id": "page-2", "cursors": {"owner": 25}})


@pytest.mark.parametrize("cursors", [None, [], {"owner": -1}, {"owner": True}, {"owner": "25"},
                                    {str(index): 1 for index in range(101)}])
def test_remote_history_rejects_invalid_cursors(cursors):
    with pytest.raises(ValueError):
        validate_event({"type": "history", "request_id": "page", "cursors": cursors})


@pytest.mark.asyncio
async def test_history_reuses_monitor_cursor_and_only_resolves_owner_sessions(monkeypatch):
    service = DesktopPetService()
    command = AsyncMock()
    monkeypatch.setattr(service, "_command", command)
    resolve = Mock(return_value={"owner-session"})
    monkeypatch.setattr(chat_manager, "resolve_session_ids_by_target", resolve)
    load = Mock(return_value=event_store.MonitorEventPage(
        events=[{"event": "message.sent", "data": {
            "event_id": 25, "message_id": "reply", "content": "历史回复", "media": [],
        }}], oldest_event_id=20, has_more=True,
    ))
    monkeypatch.setattr(event_store, "load_session_event_page", load)

    await service._publish_history({"request_id": "first", "cursors": {}})
    resolve.assert_called_once_with(
        platform=INTERNAL_CHAT_PLATFORM, target_id=INTERNAL_CHAT_USER_ID, chat_type="private",
    )
    load.assert_called_once_with(session_id="owner-session", before_event_id=0)
    first_call = command.await_args
    assert first_call is not None
    response = first_call.args[0]
    assert response["cursors"] == {"owner-session": 20}
    assert response["has_more"]
    assert response["items"] == [{"id": "reply", "who": "mai",
                                  "parts": [{"kind": "text", "text": "历史回复"}]}]

    load.reset_mock()
    load.return_value = event_store.MonitorEventPage(events=[], oldest_event_id=0, has_more=False)
    await service._publish_history({"request_id": "older", "cursors": {"owner-session": 20, "other": 99}})
    load.assert_called_once_with(session_id="owner-session", before_event_id=20)
    older_call = command.await_args
    assert older_call is not None
    assert older_call.args[0]["has_more"] is False


@pytest.mark.asyncio
async def test_history_failure_is_reported_without_advancing_cursor(monkeypatch):
    service = DesktopPetService()
    command = AsyncMock()
    monkeypatch.setattr(service, "_command", command)
    monkeypatch.setattr(chat_manager, "resolve_session_ids_by_target", Mock(return_value={"owner-session"}))
    monkeypatch.setattr(event_store, "load_session_event_page", Mock(side_effect=RuntimeError("database unavailable")))
    await service._publish_history({"request_id": "failed", "cursors": {"owner-session": 20}})
    failed_call = command.await_args
    assert failed_call is not None
    assert failed_call.args[0] == {
        "type": "history", "request_id": "failed", "error": "database unavailable",
    }


def test_history_renders_messages_and_merges_media_updates():
    events = [
        {"event": "planner.started", "data": {}},
        {"event": "message.ingested", "data": {"message_id": "user", "content": "处理中"}},
        {"event": "message.updated", "data": {"message_id": "user", "content": "图片内容"}},
        {"event": "message.sent", "data": {"message_id": "bot", "content": "收到"}},
    ]
    items = render_history_events(events)
    assert [item["id"] for item in items] == ["user", "bot"]
    assert items[0]["parts"] == [{"kind": "text", "text": "图片内容"}]
    assert [item["who"] for item in items] == ["me", "mai"]


def test_legacy_hello_does_not_enable_chat_binding():
    client_id, capabilities = validate_hello({
        "type": "hello", "version": 1, "client_id": "pet-1",
        "capabilities": {"screen_read": False, "skin_assets": True, "chat_binding": True},
    })
    assert client_id == "pet-1"
    assert capabilities == {"screen_read": False, "skin_assets": True, "skin_loading": False}


@pytest.mark.parametrize("extra_fields", [{}, {"conversation_id": "qq-group"}])
def test_chat_protocol_reads_only_text_and_images(tmp_path, extra_fields):
    payload = {"text": " 私聊 ", "images": [], **extra_fields}
    request_id = "a" * 32
    path = tmp_path / f"{request_id}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    expected = {"text": "私聊", "images": []}
    assert validate_chat_request(payload) == expected
    assert read_request(tmp_path, request_id) == expected
    assert not path.exists()


def test_history_batches_media_folds_superseded_and_gracefully_handles_missing_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "src.webui" not in inspect.getsource(rendering)

    img_path = tmp_path / "pic.png"
    buf = BytesIO()
    Image.new("RGB", (4, 4), (255, 0, 0)).save(buf, format="PNG")
    img_path.write_bytes(buf.getvalue())

    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine, tables=[Images.__table__])
    with Session(engine) as session:
        session.add(Images(
            image_hash="hash-ok", description="ok", full_path=str(img_path), image_type=ImageType.IMAGE,
        ))
        session.add(Images(
            image_hash="hash-missing-file", description="gone", full_path=str(tmp_path / "missing.png"),
            image_type=ImageType.EMOJI,
        ))
        session.commit()

    db_sessions = 0

    @contextmanager
    def fake_db_session(auto_commit: bool = False):
        nonlocal db_sessions
        db_sessions += 1
        with Session(engine) as session:
            yield session

    read_calls = 0
    real_read_bytes = Path.read_bytes

    def spy_read_bytes(self: Path) -> bytes:
        nonlocal read_calls
        if self == img_path:
            read_calls += 1
        return real_read_bytes(self)

    monkeypatch.setattr(rendering, "get_db_session", fake_db_session)
    monkeypatch.setattr(rendering, "resolve_stored_image_path", lambda p: Path(p))
    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)

    events = [
        {
            "event": "message.ingested",
            "data": {"message_id": "m1", "content": "处理中", "media": [{"kind": "image", "hash": "hash-superseded"}]},
        },
        {
            "event": "message.updated",
            "data": {"message_id": "m1", "content": "第一条", "media": [{"kind": "image", "hash": "hash-ok"}]},
        },
        {
            "event": "message.sent",
            "data": {
                "message_id": "m2",
                "content": "回复",
                "media": [
                    {"kind": "image", "hash": "hash-ok"},
                    {"kind": "emoji", "hash": "hash-missing-file"},
                    {"kind": "image", "hash": "hash-not-in-db"},
                ],
            },
        },
    ]
    items = render_history_events(events)
    assert db_sessions == 1
    assert read_calls == 1
    assert [item["id"] for item in items] == ["m1", "m2"]
    assert items[0]["parts"][1]["kind"] == "image"
    assert items[0]["parts"][1]["src"].startswith("data:image/png;base64,")
    assert items[1]["parts"] == [
        {"kind": "text", "text": "回复"},
        items[0]["parts"][1],
        {"kind": "text", "text": "[表情已失效]"},
        {"kind": "text", "text": "[图片已失效]"},
    ]


@pytest.mark.asyncio
async def test_recent_requests_releases_failed_task_payload_and_expires_actively(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _TrackablePayload(dict):
        pass

    monkeypatch.setattr(remote_server, "REQUEST_TTL", 0.15)
    recent = RecentRequests()
    peer = RemotePeer(cast(WebSocket, object()), "pet-1", {"screen_read": False})
    peer.skin_assets["abc"] = ("image/png", b"png-bytes")
    payload = _TrackablePayload({"text": "x" * 1024, "images": []})
    payload_ref = weakref.ref(payload)
    peer_ref = weakref.ref(peer)
    req_id = "b" * 32

    async def fail_op(bound_peer=peer, bound_payload=payload) -> None:
        _ = (bound_peer, bound_payload)
        raise ValueError("上游失败")

    with pytest.raises(ValueError, match="上游失败"):
        await recent.execute("pet-1", "chat", req_id, payload, fail_op)
    peer.mark_disconnected()
    assert peer.skin_assets == {}
    del fail_op, payload, peer
    # Yield one loop turn so BaseEventLoop._run_once releases the wake handle frame.
    await asyncio.sleep(0)
    gc.collect()
    assert len(recent._entries) == 1
    assert payload_ref() is None
    assert peer_ref() is None

    # Cached failure still returns the same error type/message on retry before TTL expires.
    with pytest.raises(ValueError, match="上游失败"):
        await recent.execute("pet-1", "chat", req_id, {"text": "x" * 1024, "images": []}, AsyncMock())

    # Active call_later timer removes the entry without needing another execute() call.
    await asyncio.sleep(0.2)
    assert len(recent._entries) == 0
