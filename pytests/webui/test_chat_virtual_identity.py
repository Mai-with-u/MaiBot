from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException
from maim_message import MessageBase
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel, Session, create_engine
import asyncio
import pytest
import threading

from src.chat.message_receive import uni_message_sender
from src.chat.message_receive.chat_manager import ChatManager
from src.chat.message_receive.message import SessionMessage
from src.common.database import database
from src.platform_io.route_key_factory import RouteKeyFactory
from src.webui.routers.chat import routes, service
from src.webui.routers.websocket import unified
from src.webui.routers.websocket.manager import UnifiedWebSocketManager


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identity",
    [
        {"platform": "qq"},
        {"group_id": "virtual"},
        {"platform": "qq", "person_id": "missing"},
        {"platform": "qq", "person_id": "db-error"},
        {"platform": "different", "person_id": "valid"},
    ],
)
async def test_failed_virtual_open_cannot_route_to_owner(
    monkeypatch: pytest.MonkeyPatch,
    identity: Dict[str, str],
) -> None:
    manager = UnifiedWebSocketManager()
    chats = service.ChatConnectionManager()
    response = AsyncMock()
    monkeypatch.setattr(manager, "send_response", response)
    await manager.connect("conn", AsyncMock())
    owner = Mock(return_value="主人")
    initial = AsyncMock()
    loop_thread = threading.get_ident()
    lookup_threads: List[int] = []

    def lookup(person_id: str) -> Optional[SimpleNamespace]:
        lookup_threads.append(threading.get_ident())
        if person_id == "db-error":
            raise RuntimeError("数据库查询异常")
        if person_id == "missing":
            return None
        return SimpleNamespace(platform="qq", person_id=person_id, user_id="123", person_name="用户")

    monkeypatch.setattr(unified, "websocket_manager", manager)
    monkeypatch.setattr(unified, "chat_manager", chats)
    monkeypatch.setattr(unified, "get_internal_chat_user_name", owner)
    monkeypatch.setattr(unified, "send_initial_chat_state", initial)
    monkeypatch.setattr(service, "get_person_by_person_id", lookup)
    try:
        await unified._open_chat_session("conn", {"id": "owner", "session": "tab", "data": {}})
        chat = chats.get_session("conn:tab")
        assert chat is not None and chat.virtual_config is None
        await unified._open_chat_session("conn", {"id": "reopen", "session": "tab", "data": identity})
        result = response.await_args_list[-1].kwargs
        assert result["request_id"] == "reopen" and result["ok"] is False
        assert result["error"]["code"] == "virtual_identity_unavailable"
        assert manager.get_chat_session_id("conn", "tab") is None
        assert chats.get_session("conn:tab") is None
        owner.assert_called_once()
        initial.assert_awaited_once()

        await unified._open_chat_session(
            "conn", {"id": "retry", "session": "tab", "data": {"platform": "qq", "person_id": "valid"}}
        )
        assert response.await_args_list[-1].kwargs["ok"] is True
        chat = chats.get_session("conn:tab")
        assert chat is not None and chat.virtual_config is not None and chat.virtual_config.person_id == "valid"
        assert lookup_threads and loop_thread not in lookup_threads
    finally:
        await manager.disconnect("conn")


def test_clear_history_propagates_database_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    history = service.ChatHistoryManager()
    monkeypatch.setattr(history, "_resolve_session_ids", lambda **kwargs: {"session"})
    monkeypatch.setattr(service, "get_db_session", Mock(side_effect=RuntimeError("数据库不可用")))
    with pytest.raises(RuntimeError, match="数据库不可用"):
        history.clear_history(user_id="owner")


def test_history_only_reports_empty_after_successful_query(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service.chat_history, "_resolve_session_ids", lambda **kwargs: {"session"})
    query = Mock(side_effect=OSError("读取失败"))
    monkeypatch.setattr(service, "find_messages", query)
    with pytest.raises(OSError, match="读取失败"):
        routes.get_chat_history(limit=50, group_id=None)
    query.side_effect = None
    query.return_value = []
    assert routes.get_chat_history(limit=50, group_id=None) == {"success": True, "messages": [], "total": 0}


@pytest.fixture
def virtual_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ChatManager]:
    engine = create_engine(f"sqlite:///{tmp_path / 'history.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(database, "initialize_database", lambda: None)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(engine, class_=Session, expire_on_commit=False))
    manager = ChatManager()
    monkeypatch.setattr(service, "core_chat_manager", manager)
    monkeypatch.setattr(service, "is_bot_self", lambda platform, user_id: False)
    try:
        yield manager
    finally:
        engine.dispose()


def _store_virtual_message(manager: ChatManager, config: service.VirtualIdentityConfig, content: str) -> str:
    data = service.create_message_data(content, "owner", "主人", virtual_config=config)
    route = RouteKeyFactory.from_message_dict({**data, "platform": data["message_info"]["platform"]})
    message = SessionMessage.from_maim_message(MessageBase.from_dict(data), route_key=route)
    message.processed_plain_text = content
    manager.register_message(message)
    with database.get_db_session() as db:
        db.add(message.to_db_instance())
    return message.session_id


@pytest.mark.asyncio
async def test_virtual_history_uses_bound_platform_for_open_switch_and_clear(
    virtual_history: ChatManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    person = SimpleNamespace(platform="qq", person_id="p", user_id="123", person_name="测试")
    monkeypatch.setattr(service, "get_person_by_person_id", lambda key: person)
    config = service.resolve_initial_virtual_identity("qq", "p", None, None)
    group = config.group_id
    assert group
    qq_id = await asyncio.to_thread(_store_virtual_message, virtual_history, config, "QQ 消息")
    first = await asyncio.to_thread(routes.get_chat_history, limit=50, group_id=group)
    assert isinstance(first["messages"], list)
    assert first["messages"][0]["content"] == "QQ 消息"
    other = config.model_copy(update={"platform": "webui"})
    await asyncio.to_thread(_store_virtual_message, virtual_history, other, "另一平台")
    clear = AsyncMock()
    monkeypatch.setattr(routes.heartflow_manager, "clear_chat_history_context", clear)
    with pytest.raises(HTTPException) as ambiguous:
        await asyncio.to_thread(routes.get_chat_history, limit=50, group_id=group)
    assert ambiguous.value.status_code == 409
    with pytest.raises(HTTPException) as conflict:
        await routes.clear_chat_history(group_id=group)
    assert conflict.value.status_code == 409
    clear.assert_not_awaited()

    send = AsyncMock()
    monkeypatch.setattr(service.chat_manager, "send_message", send)
    await service.send_initial_chat_state("tab", "owner", "主人", config)
    await service.enable_virtual_identity("tab", "prefix", {"platform": "qq", "person_id": "p", "group_id": group})
    history = [call.args[1]["messages"] for call in send.await_args_list if call.args[1]["type"] == "history"]
    assert [[item["content"] for item in items] for items in history] == [["QQ 消息"], ["QQ 消息"]]

    await routes.clear_chat_history(group_id=group, platform="qq")
    clear.assert_awaited_once_with(qq_id)
    qq = await asyncio.to_thread(routes.get_chat_history, limit=50, group_id=group, platform="qq")
    webui = await asyncio.to_thread(routes.get_chat_history, limit=50, group_id=group, platform="webui")
    assert qq["messages"] == []
    assert isinstance(webui["messages"], list)
    assert [item["content"] for item in webui["messages"]] == ["另一平台"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("group", "platform"), [(None, "qq"), ("", None), ("123", "qq")])
async def test_invalid_virtual_clear_never_selects_owner_or_real_group(
    monkeypatch: pytest.MonkeyPatch, group: Optional[str], platform: Optional[str],
) -> None:
    clear = AsyncMock()
    monkeypatch.setattr(routes.heartflow_manager, "clear_chat_history_context", clear)
    with pytest.raises(HTTPException) as invalid:
        await routes.clear_chat_history(group_id=group, platform=platform)
    assert invalid.value.status_code == 400
    clear.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_virtual_group_isolates_platform_for_echo_typing_and_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    chats = service.ChatConnectionManager()
    person = SimpleNamespace(platform="qq", person_id="p", user_id="123", person_name="测试")
    monkeypatch.setattr(service, "get_person_by_person_id", lambda key: person)
    monkeypatch.setattr(service, "chat_manager", chats)
    monkeypatch.setattr(service.chat_bot, "message_process", AsyncMock())
    monkeypatch.setattr(uni_message_sender, "get_webui_chat_broadcaster", lambda: (chats, "internal", None))
    config = service.resolve_initial_virtual_identity("qq", "p", None, "shared")
    assert config.group_id == "webui_virtual_group_shared"
    qq, webui = AsyncMock(), AsyncMock()
    await chats.connect("qq", "conn", "first", "owner", "主人", config, None, qq)
    await chats.connect("web", "conn", "second", "owner", "主人", config.model_copy(update={"platform": "webui"}), None, webui)
    await service.handle_chat_message("qq", {"content": "消息"}, "主人", "owner", config)
    data = service.create_message_data("回复", "owner", "机器人", virtual_config=config)
    route = RouteKeyFactory.from_message_dict({**data, "platform": data["message_info"]["platform"]})
    reply = SessionMessage.from_maim_message(MessageBase.from_dict(data), route_key=route)
    assert await uni_message_sender.send_prepared_message_to_platform(reply, show_log=False)
    assert [call.args[0]["type"] for call in qq.await_args_list] == ["user_message", "typing", "typing", "bot_message"]
    webui.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_after_switch", [False, True])
async def test_accepted_message_keeps_its_sender_and_cannot_rebind_tab(
    monkeypatch: pytest.MonkeyPatch, fail_after_switch: bool,
) -> None:
    manager = UnifiedWebSocketManager()
    chats = service.ChatConnectionManager()
    person = SimpleNamespace(platform="qq", person_id="p", user_id="123", person_name="测试")
    monkeypatch.setattr(service, "get_person_by_person_id", lambda key: person)
    monkeypatch.setattr(service, "get_internal_chat_user_name", lambda: "主人")
    monkeypatch.setattr(unified, "get_internal_chat_user_name", lambda name: "主人")
    monkeypatch.setattr(service, "chat_manager", chats)
    monkeypatch.setattr(unified, "chat_manager", chats)
    monkeypatch.setattr(unified, "websocket_manager", manager)
    monkeypatch.setattr(unified, "send_initial_chat_state", AsyncMock())
    monkeypatch.setattr(unified, "_background_tasks", set())
    events = AsyncMock()
    monkeypatch.setattr(manager, "send_event", events)
    started = asyncio.Event()
    release = asyncio.Event()
    delivered = []

    async def process(payload: Dict[str, Any]) -> None:
        info = payload["message_info"]
        delivered.append((info["platform"], info["user_info"]["user_id"]))
        if len(delivered) == 1:
            started.set()
            await release.wait()
            if fail_after_switch:
                raise OSError("旧消息写入失败")

    monkeypatch.setattr(service.chat_bot, "message_process", process)
    await manager.connect("conn", AsyncMock())
    message = {"session": "tab", "data": {"content": "测试"}}
    try:
        await unified._open_chat_session("conn", {"session": "tab", "data": {}})
        await unified._handle_chat_message_send("conn", message)
        await asyncio.wait_for(started.wait(), 5)
        await unified._open_chat_session("conn", {"session": "tab", "data": {"platform": "qq", "person_id": "p"}})
        release.set()
        await asyncio.gather(*unified._background_tasks)
        chat = chats.get_session("conn:tab")
        assert chat is not None and chat.virtual_config is not None and chat.virtual_config.person_id == "p"
        assert chat.channel_key == "group:qq:webui_virtual_group_qq_123"
        assert not any(call.kwargs["event"] == "error" for call in events.await_args_list)
        await unified._handle_chat_message_send("conn", {"session": "tab", "data": {"files": [{}]}})
        await asyncio.gather(*unified._background_tasks)
        errors = [call.kwargs for call in events.await_args_list if call.kwargs["event"] == "error"]
        assert len(errors) == 1 and errors[0]["session"] == "tab" and "附件缺少" in errors[0]["data"]["content"]
        await unified._handle_chat_message_send("conn", message)
        # 应答已入队，后台任务尚未开始。关闭标签不能撤回已接受的消息。
        await unified._close_chat_session("conn", {"session": "tab"})
        await asyncio.gather(*unified._background_tasks)
        assert delivered == [("internal", "owner"), ("qq", "123")]
    finally:
        release.set()
        await asyncio.gather(*unified._background_tasks)
        await manager.disconnect("conn")


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["open", "enable", "disable"])
async def test_history_failure_keeps_previous_messages_and_identity(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    monkeypatch.setattr(service.chat_history, "_resolve_session_ids", lambda **kwargs: {"session"})
    monkeypatch.setattr(service, "find_messages", Mock(side_effect=OSError("读取失败")))
    sender = AsyncMock()
    monkeypatch.setattr(service.chat_manager, "send_message", sender)
    if action == "open":
        await service.send_initial_chat_state("tab", "owner", "人类", None)
    else:
        person = SimpleNamespace(platform="qq", person_id="p", user_id="123", person_name="测试")
        monkeypatch.setattr(service, "get_person_by_person_id", lambda key: person)
        previous = service.VirtualIdentityConfig(enabled=True, group_id="old") if action == "disable" else None
        config = {"enabled": action == "enable", "person_id": "p", "platform": "qq"}
        result = await service.handle_virtual_identity_update("tab", "prefix", {"config": config}, previous, "owner")
        assert result is previous
    events = [call.args[1] for call in sender.await_args_list]
    assert events[-1]["type"] == "error"
    assert events[-1]["code"] == "history_unavailable"
    assert not any(event["type"] in ("history", "virtual_identity_set") for event in events)
