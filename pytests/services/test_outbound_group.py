from datetime import datetime
from typing import Any, Optional
from unittest.mock import AsyncMock

import threading

import pytest

from src.chat.message_receive.chat_manager import BotChatSession
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.mai_message_data_model import GroupInfo, MaiMessage, MessageInfo, UserInfo
from src.common.data_models.message_component_data_model import MessageSequence, TextComponent
from src.services import send_service


@pytest.mark.parametrize(
    "stored_name,context_name,expected_name",
    [
        (None, None, ""),
        ("", "", ""),
        ("  ", "", ""),
        ("", "上下文群名", "上下文群名"),
        ("已保存群名", "", "已保存群名"),
    ],
)
def test_outbound_group_preserves_target_without_name(
    monkeypatch: pytest.MonkeyPatch,
    stored_name: Optional[str],
    context_name: Optional[str],
    expected_name: str,
) -> None:
    session = BotChatSession(
        session_id="group-session", platform="qq", group_id="648947612", group_name=stored_name, account_id="bot"
    )
    if context_name is not None:
        inbound = SessionMessage(message_id="incoming", timestamp=datetime.now(), platform="qq")
        group_id = session.group_id
        assert group_id is not None
        inbound.message_info = MessageInfo(
            user_info=UserInfo(user_id="member", user_nickname="成员"),
            group_info=GroupInfo(group_id=group_id, group_name=context_name),
        )
        session.set_context(inbound)
    monkeypatch.setitem(send_service._chat_manager.sessions, session.session_id, session)
    monkeypatch.setattr(send_service, "get_bot_account", lambda platform, account_id: account_id)

    message = send_service._build_outbound_session_message(MessageSequence([TextComponent("你好")]), session.session_id)

    assert message is not None
    assert message.message_info.group_info is not None
    assert message.message_info.group_info.group_id == "648947612"
    assert message.message_info.group_info.group_name == expected_name


def test_build_outbound_reads_reply_message_id_without_deepcopy(monkeypatch: pytest.MonkeyPatch) -> None:
    session = BotChatSession(
        session_id="group-session", platform="qq", group_id="648947612", group_name="群", account_id="bot"
    )
    monkeypatch.setitem(send_service._chat_manager.sessions, session.session_id, session)
    monkeypatch.setattr(send_service, "get_bot_account", lambda platform, account_id: account_id)

    reply = MaiMessage(message_id="anchor-1", timestamp=datetime.now(), platform="qq")
    monkeypatch.setattr(reply, "deepcopy", lambda: (_ for _ in ()).throw(AssertionError("should not deepcopy")))

    message = send_service._build_outbound_session_message(
        MessageSequence([TextComponent("回复")]),
        session.session_id,
        reply_message=reply,
    )

    assert message is not None
    assert message.reply_to == "anchor-1"


@pytest.mark.asyncio
async def test_send_to_target_resolves_private_transport_user_off_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = BotChatSession(session_id="private-session", platform="qq", user_id="user-1", account_id="bot")
    monkeypatch.setitem(send_service._chat_manager.sessions, session.session_id, session)
    monkeypatch.setattr(send_service, "get_bot_account", lambda platform, account_id: account_id)

    loop_thread_id = threading.get_ident()
    observed: dict[str, Any] = {}

    def fake_resolve(platform: str, user_id: str, account_id: Optional[str], scope: Optional[str]) -> str:
        observed["thread_id"] = threading.get_ident()
        observed["args"] = (platform, user_id, account_id, scope)
        return "transport-u1"

    monkeypatch.setattr("src.person_info.identity.resolve_private_transport_user", fake_resolve)

    async def fake_send(message: SessionMessage, **_kwargs: Any) -> SessionMessage:
        observed["sent"] = message
        return message

    monkeypatch.setattr(send_service, "send_session_message_with_message", AsyncMock(side_effect=fake_send))

    sent = await send_service._send_to_target_with_message(
        MessageSequence([TextComponent("你好")]),
        session.session_id,
    )

    assert sent is not None
    assert observed["thread_id"] != loop_thread_id
    assert observed["args"] == ("qq", "user-1", "bot", None)
    assert sent.message_info.additional_config["platform_io_target_user_id"] == "transport-u1"
