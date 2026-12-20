from base64 import b64encode
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import asyncio
import pytest

from src.webui.routers.chat import service
from src.webui.routers.chat.service import ChatConnectionManager, create_message_data, normalize_chat_images
from src.webui.routers.websocket import unified as unified_ws


PNG_BASE64 = b64encode(b"\x89PNG\r\n\x1a\nimage-bytes").decode("ascii")


def test_normalize_chat_images_accepts_base64_and_data_url() -> None:
    images = normalize_chat_images(
        [
            {
                "name": "base64.png",
                "mime_type": "image/png",
                "base64": PNG_BASE64,
            },
            {
                "name": "data-url.webp",
                "mimeType": "image/webp",
                "dataUrl": f"data:image/webp;base64,{PNG_BASE64}",
            },
        ]
    )

    assert images == [
        {
            "name": "base64.png",
            "mime_type": "image/png",
            "base64": PNG_BASE64,
        },
        {
            "name": "data-url.webp",
            "mime_type": "image/webp",
            "base64": PNG_BASE64,
        },
    ]


@pytest.mark.parametrize(
    "images",
    [
        [{"base64": PNG_BASE64}, {"mime_type": "text/plain", "base64": PNG_BASE64}],
        [{"base64": "not-base64"}],
        [{"base64": PNG_BASE64}] * 9,
    ],
)
def test_normalize_chat_images_rejects_invalid_payloads_and_limits_count(images) -> None:
    with pytest.raises(ValueError):
        normalize_chat_images(images)


def test_create_message_data_preserves_text_and_image_segments() -> None:
    message_data = create_message_data(
        content="看看这张图",
        user_id="webui_user_alice",
        user_name="Alice",
        images=[
            {
                "name": "cat.png",
                "mime_type": "image/png",
                "base64": PNG_BASE64,
            }
        ],
    )

    assert message_data["processed_plain_text"] == "看看这张图\n[图片]"
    assert message_data["message_segment"] == {
        "type": "seglist",
        "data": [
            {
                "type": "text",
                "data": "看看这张图",
            },
            {
                "type": "image",
                "data": PNG_BASE64,
            },
        ],
    }


@pytest.mark.asyncio
async def test_chat_websocket_send_accepts_image_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = Mock()
    manager.get_chat_session_id.return_value = "internal-session-1"
    manager.send_response = AsyncMock()
    chats = ChatConnectionManager()
    sender = AsyncMock()
    await chats.connect(
        session_id="internal-session-1", connection_id="connection-1", client_session_id="tab-1",
        user_id="owner", user_name="Alice", virtual_config=None, client_info=None, sender=sender,
    )
    monkeypatch.setattr(unified_ws, "chat_manager", chats)
    monkeypatch.setattr(unified_ws, "websocket_manager", manager)
    monkeypatch.setattr(unified_ws, "_background_tasks", set())
    monkeypatch.setattr(service, "chat_manager", chats)
    monkeypatch.setattr(service, "get_internal_chat_user_name", lambda: "Alice")
    process = AsyncMock()
    monkeypatch.setattr(service.chat_bot, "message_process", process)

    for field, bad_media in (("files", [{}]), ("images", [{"base64": "not-base64"}])):
        await unified_ws._handle_chat_message_send(
            "connection-1", {"id": "bad", "session": "tab-1", "data": {"content": "带附件", field: bad_media}}
        )
        manager.send_response.assert_awaited_once()
        assert manager.send_response.await_args.kwargs["request_id"] == "bad"
        assert not manager.send_response.await_args.kwargs["ok"]
        assert manager.send_response.await_args.kwargs["error"]["code"] == "message_rejected"
        assert not unified_ws._background_tasks
        sender.assert_not_awaited()
        manager.send_response.reset_mock()

    image = {"name": "cat.png", "mime_type": "image/png", "base64": PNG_BASE64}
    await unified_ws._handle_chat_message_send(
        "connection-1",
        {"id": "request-1", "session": "tab-1", "data": {"content": "带图消息", "images": [image]}},
    )
    manager.send_response.assert_awaited_once_with(
        "connection-1", request_id="request-1", ok=True, data={"accepted": True, "session": "tab-1"}
    )
    await asyncio.gather(*unified_ws._background_tasks)
    process.assert_awaited_once()
    delivered = process.await_args_list[0].args[0]
    assert delivered["processed_plain_text"] == "带图消息\n[图片]"
    echoes = [call.args[0] for call in sender.await_args_list if call.args[0]["type"] == "user_message"]
    assert len(echoes) == 1
    assert echoes[0]["images"] == [image]
    assert echoes[0]["sender"]["name"] == "Alice"
    assert echoes[0]["message_id"] == delivered["message_info"]["message_id"]


def test_resolve_chat_targets_filters_group_id_for_private_and_group(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager
    from datetime import datetime, timedelta
    from sqlmodel import SQLModel, Session, create_engine

    from src.common.database.database_model import ChatSession
    from src.webui.routers.chat import routes

    engine = create_engine(f"sqlite:///{tmp_path / 'resolve_targets.db'}")
    SQLModel.metadata.create_all(engine)

    @contextmanager
    def db_ctx(auto_commit: bool = True):
        with Session(engine, expire_on_commit=False, autoflush=False) as session:
            yield session
            if auto_commit:
                session.commit()

    now = datetime(2026, 12, 16, 12, 0, 0)
    with db_ctx() as session:
        # 活跃群聊里记录了 user_id=u1，但 group_id 非空，绝对不能冒充私聊匹配。
        session.add(
            ChatSession(
                session_id="group-only",
                platform="qq",
                user_id="u1",
                user_nickname="Alice",
                group_id="g1",
                group_name="技术群",
                last_active_timestamp=now,
            )
        )
        # 另一名用户 u2 既有群聊又有私聊，私聊只能命中 group_id 为空的记录。
        session.add(
            ChatSession(
                session_id="u2-group",
                platform="qq",
                user_id="u2",
                user_nickname="Bob",
                group_id="g2",
                group_name="群2",
                last_active_timestamp=now,
            )
        )
        session.add(
            ChatSession(
                session_id="u2-private",
                platform="qq",
                user_id="u2",
                user_nickname="Bob",
                group_id=None,
                last_active_timestamp=now - timedelta(minutes=10),
            )
        )

    monkeypatch.setattr(routes, "get_db_session", db_ctx)
    try:
        results = routes._resolve_chat_targets(
            [
                routes.ChatTargetResolveItem(platform="qq", item_id="u1", rule_type="private"),
                routes.ChatTargetResolveItem(platform="qq", item_id="u2", rule_type="private"),
                routes.ChatTargetResolveItem(platform="qq", item_id="g1", rule_type="group"),
            ]
        )
        assert results[0] == {"found": False, "session": None}
        assert results[1]["found"] is True and results[1]["session"]["session_id"] == "u2-private"
        assert results[2]["found"] is True and results[2]["session"]["session_id"] == "group-only"
    finally:
        engine.dispose()


def test_history_batches_media_and_reply_queries_and_exposes_errors(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    from datetime import datetime, timedelta
    from pathlib import Path
    from sqlalchemy import event
    from sqlmodel import SQLModel, Session, create_engine

    from src.chat.message_receive.message import SessionMessage
    from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
    from src.common.data_models.message_component_data_model import (
        EmojiComponent,
        ImageComponent,
        MessageSequence,
        ReplyComponent,
    )
    from src.common.database import database
    from src.common.database.database_model import Images, ImageType

    engine = create_engine(f"sqlite:///{tmp_path / 'history_batch.db'}")
    SQLModel.metadata.create_all(engine)

    @contextmanager
    def db_ctx(auto_commit: bool = True):
        with Session(engine, expire_on_commit=False, autoflush=False) as session:
            yield session
            if auto_commit:
                session.commit()

    monkeypatch.setattr(database, "initialize_database", lambda: None)
    monkeypatch.setattr(service, "get_db_session", db_ctx)
    monkeypatch.setattr(database, "get_db_session", db_ctx)
    monkeypatch.setattr(service, "is_bot_self", lambda *_args: False)
    monkeypatch.setenv("MAIBOT_INSTANCE_DIR", str(tmp_path))
    monkeypatch.setattr("src.common.utils.image_path.PROJECT_ROOT", tmp_path.resolve())

    img_dir = tmp_path / "data" / "images"
    img_dir.mkdir(parents=True)
    img_path = img_dir / "shared.png"
    img_path.write_bytes(b"\x89PNG\r\n\x1a\nshared")
    emoji_path = img_dir / "shared.gif"
    emoji_path.write_bytes(b"GIF89ashared")

    base_time = datetime(2026, 12, 16, 12, 0, 0)
    with db_ctx() as session:
        session.add(
            Images(
                image_hash="img-hash-1",
                image_type=ImageType.IMAGE,
                description="shared img",
                full_path=str(img_path),
            )
        )
        session.add(
            Images(
                image_hash="emoji-hash-1",
                image_type=ImageType.EMOJI,
                description="shared emoji",
                full_path=str(emoji_path),
            )
        )

    def make_msg(msg_id: str, offset_sec: int, comps) -> SessionMessage:
        m = SessionMessage(message_id=msg_id, timestamp=base_time + timedelta(seconds=offset_sec), platform="internal")
        m.session_id = "s-batch"
        m.message_info = MessageInfo(UserInfo(user_id="u1", user_nickname="Alice"))
        m.raw_message = MessageSequence(list(comps))
        m.processed_plain_text = f"text-{msg_id}"
        return m

    old_reply_1 = make_msg("old-1", 1, [])
    old_reply_2 = make_msg("old-2", 2, [])
    win_1 = make_msg(
        "win-1",
        10,
        [
            ImageComponent(binary_hash="img-hash-1"),
            EmojiComponent(binary_hash="emoji-hash-1"),
            ReplyComponent(target_message_id=" old-1 "),
        ],
    )
    win_2 = make_msg(
        "win-2",
        11,
        [
            ImageComponent(binary_hash="img-hash-1"),
            EmojiComponent(binary_hash="emoji-hash-1"),
            ReplyComponent(target_message_id="old-2"),
        ],
    )
    with db_ctx() as session:
        for msg in (old_reply_1, old_reply_2, win_1, win_2):
            session.add(msg.to_db_instance())

    monkeypatch.setattr(service.chat_history, "_resolve_session_ids", lambda **_kw: {"s-batch"})
    monkeypatch.setattr(service, "find_messages", lambda **_kw: [win_1, win_2])

    executed_sql: list[str] = []

    def _record_sql(_c, _cur, stmt, *_a) -> None:
        executed_sql.append(stmt)

    event.listen(engine, "before_cursor_execute", _record_sql)
    read_calls: list[str] = []
    real_read_bytes = Path.read_bytes

    def spy_read(self: Path) -> bytes:
        read_calls.append(self.name)
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", spy_read)
    try:
        items = service.chat_history.get_history(limit=2, user_id="u1")
        assert len(items) == 2
        # 2 个相同 hash 的图片和 2 个相同 hash 的表情，合为 1 次 IN 查库并各读盘 1 次。
        assert sum("FROM images" in sql for sql in executed_sql) == 1
        assert sum("FROM mai_messages" in sql for sql in executed_sql) == 1
        assert sorted(read_calls) == ["shared.gif", "shared.png"]
        assert items[0]["segments"][2]["data"]["target_message_content"] == "text-old-1"
        assert items[1]["segments"][2]["data"]["target_message_content"] == "text-old-2"

        # WBE-P3-08: 未预期异常（如 RuntimeError）继续上抛，而单条损坏媒体/引用（Scoped Error）降级隔离。
        monkeypatch.setattr(service, "serialize_message_sequence", Mock(side_effect=RuntimeError("serialize boom")))
        with pytest.raises(RuntimeError, match="serialize boom"):
            service.chat_history._message_to_dict(win_1)

        monkeypatch.setattr("src.services.message_service.get_message_by_id", Mock(side_effect=RuntimeError("db boom")))
        with pytest.raises(RuntimeError, match="db boom"):
            service.chat_history._enrich_reply_segments(
                [{"type": "reply", "data": {"target_message_id": " missing-id "}}],
                {},
                "s-batch",
            )

        monkeypatch.setattr("src.services.message_service.get_message_by_id", Mock(side_effect=OSError("io boom")))
        reply_segments = [{"type": "reply", "data": {"target_message_id": " missing-id "}}]
        service.chat_history._enrich_reply_segments(reply_segments, {}, "s-batch")
        assert reply_segments == [{"type": "reply", "data": {"target_message_id": " missing-id "}}]
    finally:
        event.remove(engine, "before_cursor_execute", _record_sql)
        engine.dispose()


def test_history_isolates_corrupt_media_row_without_crashing(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    from datetime import datetime, timedelta
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlmodel import SQLModel, Session, create_engine

    from src.chat.message_receive.message import SessionMessage
    from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
    from src.common.data_models.message_component_data_model import (
        ImageComponent,
        MessageSequence,
        TextComponent,
        VoiceComponent,
    )
    from src.common.database import database
    from src.common.database.database_model import BinaryData, Images, ImageType
    from src.webui.routers.chat import routes

    engine = create_engine(f"sqlite:///{tmp_path / 'corrupt_media.db'}")
    SQLModel.metadata.create_all(engine)

    @contextmanager
    def db_ctx(auto_commit: bool = True):
        with Session(engine, expire_on_commit=False, autoflush=False) as session:
            yield session
            if auto_commit:
                session.commit()

    monkeypatch.setattr(database, "initialize_database", lambda: None)
    monkeypatch.setattr(service, "get_db_session", db_ctx)
    monkeypatch.setattr(database, "get_db_session", db_ctx)
    monkeypatch.setattr(service, "is_bot_self", lambda *_args: False)
    monkeypatch.setenv("MAIBOT_INSTANCE_DIR", str(tmp_path))
    monkeypatch.setattr("src.common.utils.image_path.PROJECT_ROOT", tmp_path.resolve())
    monkeypatch.setattr("src.webui.routers.chat.serializers.get_instance_root", lambda: tmp_path.resolve())

    img_dir = tmp_path / "data" / "images"
    img_dir.mkdir(parents=True)
    ok_img = img_dir / "ok.png"
    ok_img.write_bytes(b"\x89PNG\r\n\x1a\nok")
    corrupt_voice = img_dir / "bad.mp3"
    corrupt_voice.write_bytes(b"corrupt-audio")

    base_time = datetime(2026, 12, 16, 12, 0, 0)
    with db_ctx() as session:
        # 1 条越界损坏图片路径 + 1 条哈希不匹配的语音 + 1 条正常图片
        session.add(
            Images(
                image_hash="bad-img",
                image_type=ImageType.IMAGE,
                description="bad",
                full_path="/etc/passwd",
            )
        )
        session.add(
            Images(
                image_hash="ok-img",
                image_type=ImageType.IMAGE,
                description="ok",
                full_path=str(ok_img),
            )
        )
        session.add(
            BinaryData(
                data_hash="bad-voice",
                full_path="data/images/bad.mp3",
            )
        )

    def make_msg(msg_id: str, sec: int, comps) -> SessionMessage:
        m = SessionMessage(message_id=msg_id, timestamp=base_time + timedelta(seconds=sec), platform="internal")
        m.session_id = "s-corrupt"
        m.message_info = MessageInfo(UserInfo(user_id="u1", user_nickname="Alice"))
        m.raw_message = MessageSequence(list(comps))
        m.processed_plain_text = f"plain-{msg_id}"
        return m

    bad_msg = make_msg(
        "m-bad",
        1,
        [
            TextComponent("前文"),
            ImageComponent(binary_hash="bad-img", content=""),
            VoiceComponent(binary_hash="bad-voice", content="[语音占位]"),
        ],
    )
    ok_msg = make_msg("m-ok", 2, [ImageComponent(binary_hash="ok-img")])
    monkeypatch.setattr(service.chat_history, "_resolve_session_ids", lambda **_kw: {"s-corrupt"})
    monkeypatch.setattr(service, "find_messages", lambda **_kw: [bad_msg, ok_msg])

    app = FastAPI()
    app.include_router(routes.router)
    client = TestClient(app)
    try:
        resp = client.get("/api/chat/history")
        assert resp.status_code == 200, resp.text
        messages = resp.json()["messages"]
        assert len(messages) == 2
        assert messages[0]["segments"] == [
            {"type": "text", "data": "前文"},
            {"type": "text", "data": "[图片]"},
            {"type": "text", "data": "[语音占位]"},
        ]
        assert messages[1]["segments"][0]["type"] == "image"
        assert messages[1]["segments"][0]["data"].startswith("data:image/png;base64,")
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_ai_search_agent_calls_model_on_main_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    from types import SimpleNamespace
    from src.common import runtime_loop
    from src.llm_models.payload_content.context_item import build_portable_output_items
    from src.webui.services import ai_search_agent
    from src.webui.services.ai_search_models import AISearchCandidate, AISearchRequest

    main_loop = asyncio.new_event_loop()
    ready = threading.Event()
    loops: list[asyncio.AbstractEventLoop] = []

    def run_loop() -> None:
        asyncio.set_event_loop(main_loop)
        ready.set()
        main_loop.run_forever()

    thread = threading.Thread(target=run_loop, daemon=True)
    thread.start()
    assert ready.wait(timeout=5)
    try:
        runtime_loop.set_main_loop(main_loop)
        caller_loop = asyncio.get_running_loop()
        assert caller_loop is not main_loop

        responses = iter([
            ai_search_agent.LLMResponseResult(
                model_name="m",
                output_items=build_portable_output_items(logical_turn_id="t1", content="not-json"),
            ),
            ai_search_agent.LLMResponseResult(
                model_name="m",
                output_items=build_portable_output_items(logical_turn_id="t2", content='{"answer": "ok"}'),
            ),
        ])

        async def generate(_factory, *, options):
            del options
            loops.append(asyncio.get_running_loop())
            return next(responses)

        monkeypatch.setattr(
            ai_search_agent,
            "_get_ai_search_model",
            lambda: SimpleNamespace(generate_response_with_context=generate),
        )
        res = await ai_search_agent.run_ai_search_agent(
            AISearchRequest(query="hello", candidates=[AISearchCandidate(id="help", title="Help")])
        )
        assert res.answer == "ok"
        assert loops == [main_loop, main_loop]
    finally:
        runtime_loop.set_main_loop(None)
        main_loop.call_soon_threadsafe(main_loop.stop)
        thread.join(timeout=5)
        main_loop.close()


@pytest.mark.asyncio
async def test_git_mirror_timeout_handles_process_lookup_error_and_cleans_readonly(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import stat
    import subprocess
    from src.webui.services import git_mirror_service as git

    communicated = False

    class _ExitedProcess:
        pid = 999999

        def poll(self):
            return None

        def communicate(self):
            nonlocal communicated
            communicated = True
            return ("", "")

    monkeypatch.setattr(git.subprocess, "Popen", lambda *a, **kw: _ExitedProcess())
    if git.os.name != "nt":
        monkeypatch.setattr(git.os, "killpg", Mock(side_effect=ProcessLookupError))

    orig_wait_for = git.asyncio.wait_for

    async def timeout_immediately(awaitable, timeout=None):
        del timeout
        # 消费掉被 shield 包装的内部 coroutine，避免未 await 警告。
        if hasattr(awaitable, "close"):
            awaitable.close()
        raise asyncio.TimeoutError

    monkeypatch.setattr(git.asyncio, "wait_for", timeout_immediately)
    with pytest.raises(subprocess.TimeoutExpired):
        await git._run_git_process(["git", "status"])
    monkeypatch.setattr(git.asyncio, "wait_for", orig_wait_for)
    assert communicated is True

    target = tmp_path / "readonly_repo"
    ro_dir = target / ".git" / "objects"
    ro_file = ro_dir / "pack.idx"

    async def create_readonly_and_fail(*_args, **_kwargs):
        ro_dir.mkdir(parents=True, exist_ok=True)
        ro_file.write_text("ro", encoding="utf-8")
        os.chmod(ro_file, stat.S_IREAD)
        return subprocess.CompletedProcess([], 128, "", "clone failed")

    monkeypatch.setattr(git, "_run_git_process", create_readonly_and_fail)
    with pytest.raises(Exception) as exc_info:
        await git.clone_repository("Owner", "Repo", target, custom_url="https://example.com/o/r.git")
    assert getattr(exc_info.value, "status_code", None) == 502
    assert not target.exists()


@pytest.mark.asyncio
async def test_mcp_router_defers_sdk_imports_until_test_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib
    import sys

    for mod_name in ("src.webui.routers.mcp", "src.mcp_module.connection", "src.mcp_module.manager"):
        sys.modules.pop(mod_name, None)

    mcp_router = importlib.import_module("src.webui.routers.mcp")
    assert "src.mcp_module.connection" not in sys.modules
    assert "src.mcp_module.manager" not in sys.modules

    class _FakeConn:
        def __init__(self, *_a):
            self.last_error = ""
            self.protocol_version = "2025-03-26"
            self.tools = ()

        async def connect(self):
            return True

        async def close(self):
            return None

    monkeypatch.setattr(mcp_router, "MCPConnection", _FakeConn)
    res = await mcp_router.test_mcp_connection(mcp_router.MCPServerItemConfig(name="demo", transport="stdio", command="echo"))
    assert res.success is True
    assert "src.mcp_module.manager" in sys.modules


@pytest.mark.asyncio
async def test_agent_write_routes_validate_agent_atomically_inside_main_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from fastapi import HTTPException
    from src.webui.routers import agent as agent_router

    fake_service = SimpleNamespace(agent=None)
    monkeypatch.setattr(agent_router, "agent_service", fake_service)

    async def swap_and_run(coro):
        fake_service.agent = None
        return await coro

    monkeypatch.setattr(agent_router, "run_on_main_loop", swap_and_run)

    calls = [
        agent_router.control(agent_router.AgentControl(operation="pause")),
        agent_router.cancel_task(agent_router.AgentCancelRequest(task_id="t1")),
        agent_router.reset_session(agent_router.AgentSessionResetRequest(scope_key="")),
        agent_router.respond_permission(agent_router.AgentPermissionResponseRequest(request_id="r1", decision="allow_once")),
        agent_router.set_session_mode(agent_router.AgentSessionModeRequest(mode_id="code")),
        agent_router.set_session_config(agent_router.AgentSessionConfigRequest(config_id="k", value="v")),
        agent_router.message(agent_router.AgentMessage(text="hi")),
    ]
    for call in calls:
        fake_service.agent = object()
        with pytest.raises(HTTPException) as exc_info:
            await call
        assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_desktop_pet_remote_chat_releases_payload_and_peer_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import gc
    import json
    import weakref
    from fastapi import HTTPException
    from src.desktop_pet import remote_server
    from src.desktop_pet.remote_server import RecentRequests, RemotePeer
    from src.webui.routers import desktop_pet_remote

    recent = RecentRequests()
    monkeypatch.setattr(desktop_pet_remote, "_recent_requests", recent)
    peer = RemotePeer(Mock(), "pet-client", {"screen_read": False})
    peer.skin_assets["k"] = ("image/png", b"skin-bytes")
    peer_ref = weakref.ref(peer)
    monkeypatch.setattr(desktop_pet_remote, "_peer", lambda _req, ref=peer_ref: ref())

    raw_bytes = json.dumps({"text": "x" * 1024, "images": []}).encode("utf-8")

    class _FakeRequest:
        headers = {"content-length": str(len(raw_bytes))}

        async def stream(self):
            yield raw_bytes

    async def fail_remote_chat(_peer, _req_id, _payload):
        raise ValueError("远端失败")

    monkeypatch.setattr(desktop_pet_remote, "_service", lambda: Mock(remote_chat=fail_remote_chat))
    monkeypatch.setattr(remote_server, "get_main_loop", lambda: asyncio.get_running_loop())

    with pytest.raises(HTTPException) as exc_info:
        await desktop_pet_remote.remote_chat("a" * 32, cast(Any, _FakeRequest()))
    assert exc_info.value.status_code == 422

    peer.mark_disconnected()
    assert peer.skin_assets == {}
    del peer, exc_info
    await asyncio.sleep(0)
    gc.collect()
    assert peer_ref() is None
