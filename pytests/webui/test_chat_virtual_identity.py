from types import SimpleNamespace
from typing import Dict, List, Optional
from unittest.mock import AsyncMock, Mock

import pytest
import threading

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
