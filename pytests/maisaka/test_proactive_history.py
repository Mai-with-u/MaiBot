"""主动回合只能恢复当前聊天流的用户消息。"""

from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional
from unittest.mock import AsyncMock, Mock

from sqlalchemy import create_engine
from sqlmodel import SQLModel, Session
import pytest

from src.chat.message_receive.chat_manager import BotChatSession
from src.chat.message_receive.message import SessionMessage
from src.common import message_repository
from src.common.data_models.message_component_data_model import MessageSequence, TextComponent
from src.common.database.database_model import Messages
from src.common.utils.utils_message import MessageUtils
from src.maisaka.context.messages import SessionBackedMessage
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.services import bot_account_service


def _runtime(group_id: Optional[str]) -> MaisakaHeartFlowChatting:
    runtime = object.__new__(MaisakaHeartFlowChatting)
    runtime.session_id = "current"
    runtime.log_prefix = "[current]"
    runtime.chat_stream = BotChatSession("current", "test", user_id="u" if not group_id else None, group_id=group_id)
    runtime._chat_history = []

    def as_context(msg: SessionMessage, *, source_kind: str) -> SessionBackedMessage:
        return SessionBackedMessage.from_session_message(
            msg, raw_message=msg.raw_message, visible_text=msg.processed_plain_text or "", source_kind=source_kind
        )

    runtime._reasoning_engine = Mock(_build_history_message=AsyncMock(side_effect=as_context))
    return runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("group_id", [None, "g"])
async def test_proactive_history_is_scoped_to_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, group_id: Optional[str]
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'messages.db'}")
    SQLModel.metadata.tables["mai_messages"].create(engine)
    monkeypatch.setattr(bot_account_service, "get_all_bot_account_pairs", lambda: {("test", "bot")})

    @contextmanager
    def db_session(auto_commit: bool) -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(message_repository, "get_db_session", db_session)

    def row(sid: str, group: Optional[str], account: str, scope: str, user: str = "u") -> Messages:
        return Messages(
            session_id=sid,
            platform="test",
            user_id=user,
            user_nickname=user,
            group_id=group,
            account_id=account,
            scope=scope,
            message_id=f"{sid}-{user}",
            timestamp=datetime.now(),
            raw_content=MessageUtils.from_MaiSeq_to_db_record_msg(MessageSequence([TextComponent(sid)])),
        )

    runtime = _runtime(group_id)
    try:
        with Session(engine) as session:
            session.add_all(
                [
                    row("other-type", None if group_id else "g", "a", "main"),
                    row("other-account", group_id, "b", "main"),
                    row("other-scope", group_id, "a", "elsewhere"),
                    row("current", group_id, "a", "main", user="bot"),
                ]
            )
            session.commit()
            assert await runtime.restore_proactive_user_context() == 0
            assert not runtime._chat_history
            session.add(row("current", group_id, "a", "main"))
            session.commit()
        assert await runtime.restore_proactive_user_context() == 1
        (item,) = runtime._chat_history
        assert isinstance(item, SessionBackedMessage) and item.original_message.session_id == "current"
        assert await runtime.restore_proactive_user_context() == 0
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_history_query_failure_is_not_empty_history(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(auto_commit: bool = True) -> None:
        raise RuntimeError("history unavailable")

    monkeypatch.setattr(message_repository, "get_db_session", unavailable)
    monkeypatch.setattr(bot_account_service, "get_all_bot_account_pairs", set)
    runtime = _runtime(None)
    with pytest.raises(RuntimeError, match="history unavailable"):
        await runtime.restore_proactive_user_context()
    assert not runtime._chat_history
    with pytest.raises(RuntimeError, match="history unavailable"):
        message_repository.count_messages(session_id="current")
