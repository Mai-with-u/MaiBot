from datetime import datetime
from sqlmodel import SQLModel, Session, col, create_engine, select
from types import SimpleNamespace
from typing import Iterator, List, Optional, Tuple
from unittest.mock import Mock

import pytest

from src.chat.message_receive.chat_manager import BotChatSession
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.message_component_data_model import MessageSequence, TextComponent
from src.common.database import database
from src.common.database.database_model import Messages
from src.common.utils.utils_message import MessageUtils
from src.services import memory_flow_service as flow
from src.services import send_service


@pytest.fixture
def messages(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine, tables=[SQLModel.metadata.tables["mai_messages"]])
    monkeypatch.setattr(database, "initialize_database", lambda: None)
    monkeypatch.setattr(database, "SessionLocal", lambda: Session(engine, expire_on_commit=False))
    try:
        yield
    finally:
        engine.dispose()


def _add(chat: str, user: str, mid: str, reply_to: Optional[str] = None) -> None:
    with database.get_db_session() as db:
        db.add(
            Messages(
                session_id=chat,
                user_id=user,
                user_nickname=user,
                message_id=mid,
                reply_to=reply_to,
                timestamp=datetime(2026, 1, 1),
                platform="qq",
                processed_plain_text=f"{user} 的发言",
                raw_content=MessageUtils.from_MaiSeq_to_db_record_msg(MessageSequence([])),
            )
        )


def _rows() -> List[Tuple[str, str, Optional[str]]]:
    with database.get_db_session(auto_commit=False) as db:
        rows = db.exec(select(Messages).order_by(col(Messages.id))).all()
        return [(m.session_id, m.message_id, m.reply_to) for m in rows]


def test_echo_limits_target_check_and_reference_updates_to_source_session(messages) -> None:
    _add("A", "bot", "temp")
    _add("A", "alice", "1", "temp")
    _add("B", "bob", "900")
    _add("B", "bob", "2", "temp")
    assert MessageUtils.update_message_id("temp", "900")
    assert _rows() == [("A", "900", None), ("A", "1", "900"), ("B", "900", None), ("B", "2", "temp")]


@pytest.mark.parametrize("other", [("B", "temp"), ("A", "temp"), ("A", "900")])
def test_echo_rejects_ambiguous_source_or_local_collision(messages, other: Tuple[str, str]) -> None:
    _add("A", "bot", "temp")
    _add("A", "alice", "1", "temp")
    _add(other[0], "bot", other[1])
    before = _rows()
    assert not MessageUtils.update_message_id("temp", "900")
    assert _rows() == before


def test_simultaneous_sends_have_distinct_echo_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = BotChatSession(session_id="chat", platform="test", group_id="group", account_id="bot")
    monkeypatch.setitem(send_service._chat_manager.sessions, chat.session_id, chat)
    monkeypatch.setattr(send_service, "get_bot_account", lambda platform, account_id: account_id)
    monkeypatch.setattr(send_service, "time", SimpleNamespace(time=lambda: 1000.0))
    content = MessageSequence([TextComponent(text="你好")])
    first = send_service._build_outbound_session_message(content, chat.session_id)
    second = send_service._build_outbound_session_message(content, chat.session_id)
    assert first and second and first.timestamp == second.timestamp
    assert first.message_id.startswith("send_api_") and first.message_id != second.message_id


@pytest.fixture
def reply(messages, monkeypatch: pytest.MonkeyPatch) -> SessionMessage:
    monkeypatch.setattr(flow, "is_bot_self", lambda platform, user: user == "bot")
    monkeypatch.setattr(flow, "get_person_id", lambda platform, user: f"{platform}:{user}")
    monkeypatch.setattr(flow, "Person", lambda person_id: SimpleNamespace(person_id=person_id, is_known=True))
    outbound = SessionMessage(message_id="sent", timestamp=datetime(2026, 1, 2), platform="qq")
    outbound.session_id = "A"
    outbound.reply_to = "42"
    return outbound


def test_person_and_evidence_share_one_scoped_reply_lookup(
    reply: SessionMessage, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add("A", "alice", "42")
    _add("B", "bob", "42")
    _add("A", "charlie", "43")
    lookup = Mock(wraps=flow.find_messages)
    monkeypatch.setattr(flow, "find_messages", lookup)
    person, evidence = flow.PersonFactWritebackService()._load_person_fact_inputs(reply)
    assert person and person.person_id == "qq:alice"
    assert [(m.session_id, m.message_id) for m in evidence.target_messages] == [("A", "42")]
    assert all(m.session_id == "A" for m in evidence.context_messages)
    assert len([call for call in lookup.call_args_list if "message_id" in call.kwargs]) == 1


@pytest.mark.parametrize("senders", [[], ["alice", "dave"], ["bot"]])
def test_unresolved_reply_never_uses_another_speaker(reply: SessionMessage, senders: List[str]) -> None:
    for sender in senders:
        _add("A", sender, "42")
    _add("B", "bob", "42")
    _add("A", "charlie", "43")
    person, evidence = flow.PersonFactWritebackService()._load_person_fact_inputs(reply)
    assert person is None
    assert not evidence.target_messages


def test_failed_reply_lookup_propagates_without_searching_recent_messages(
    reply: SessionMessage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lookup = Mock(side_effect=OSError("lookup failed"))
    monkeypatch.setattr(flow, "find_messages", lookup)
    with pytest.raises(OSError, match="lookup failed"):
        flow.PersonFactWritebackService()._load_person_fact_inputs(reply)
    lookup.assert_called_once_with(session_id="A", message_id="42", limit=2)


def test_context_failure_does_not_leave_a_partial_evidence_window(
    reply: SessionMessage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add("A", "alice", "42")
    target = flow.find_messages(session_id="A", message_id="42", limit=2)
    lookup = Mock(side_effect=[target, OSError("context failed")])
    monkeypatch.setattr(flow, "find_messages", lookup)
    with pytest.raises(OSError, match="context failed"):
        flow.PersonFactWritebackService()._load_person_fact_inputs(reply)
    assert lookup.call_count == 2
