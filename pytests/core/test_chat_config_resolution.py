"""会话查询失败不得改用默认学习配置或发布不完整的相通组成员。"""

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator
from unittest.mock import MagicMock, Mock

from sqlmodel import SQLModel, Session, create_engine
import pytest
import sys

from src.chat.message_receive.chat_manager import BotChatSession, ChatManager
from src.common.database import database
from src.common.database.database_model import ChatSession
from src.common.utils import utils_config
from src.common.utils.utils_config import ChatConfigUtils, ExpressionConfigUtils, JargonConfigUtils
from src.config.official_configs import LearningItem


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> ChatManager:
    module = sys.modules[ChatManager.__module__]
    manager = ChatManager()
    monkeypatch.setattr(module, "chat_manager", manager)
    fail = Mock(side_effect=OSError("会话查询失败"))
    monkeypatch.setattr(module, "get_db_session", fail)
    monkeypatch.setattr(database, "get_db_session", fail)
    return manager


@pytest.mark.asyncio
async def test_chat_startup_reports_load_failure_without_losing_active_sessions(manager: ChatManager) -> None:
    active = BotChatSession("active", "qq", user_id="123")
    manager.sessions["active"] = active
    with pytest.raises(OSError, match="会话查询失败"):
        await manager.initialize()
    assert manager.sessions == {"active": active}


@pytest.mark.asyncio
async def test_chat_startup_publishes_only_complete_loads(manager: ChatManager, monkeypatch: pytest.MonkeyPatch) -> None:
    db = MagicMock()
    monkeypatch.setattr(sys.modules[ChatManager.__module__], "get_db_session", db)
    stored = ChatSession(session_id="stored", platform="qq", user_id=None, group_id="456")
    active = BotChatSession("active", "qq", user_id="123")
    rows = [
        stored,
        ChatSession(session_id="active", platform="qq", user_id="123"),
        ChatSession(session_id="broken", platform="qq", user_id=None),
    ]
    db.return_value.__enter__.return_value.exec.return_value.all.return_value = rows
    manager.sessions["active"] = active
    with pytest.raises(AssertionError, match="UserID"):
        await manager.initialize()
    assert manager.sessions == {"active": active}

    rows.pop()
    await manager.initialize()
    assert manager.sessions["active"] is active
    assert manager.sessions["stored"].group_id == "456"


def test_session_failure_does_not_enable_learning(manager: ChatManager, monkeypatch: pytest.MonkeyPatch) -> None:
    learning = SimpleNamespace(
        learning_list=[
            LearningItem(platform="", item_id="", type="group", use=True, learn=True),
            LearningItem(platform="qq", item_id="123", type="group", use=False, learn=False),
        ]
    )
    monkeypatch.setattr(utils_config, "global_config", SimpleNamespace(expression=learning, jargon=learning))
    for resolve in (ExpressionConfigUtils.get_expression_config_for_chat, JargonConfigUtils.get_jargon_config_for_chat):
        with pytest.raises(OSError, match="会话查询失败"):
            resolve("session")
        assert resolve(None) == (True, True)

    manager.sessions["session"] = BotChatSession("session", "qq", group_id="123")
    assert ExpressionConfigUtils.get_expression_config_for_chat("session") == (False, False)
    assert JargonConfigUtils.get_jargon_config_for_chat("session") == (False, False)


@pytest.mark.parametrize("item_id", ["123", "*"])
def test_target_lookup_rejects_incomplete_members(manager: ChatManager, item_id: str) -> None:
    manager.sessions["session"] = BotChatSession("session", "qq", group_id="123")
    with pytest.raises(OSError, match="会话查询失败"):
        ChatConfigUtils.get_target_session_ids_with_wildcards(
            {"platform": "qq", "item_id": item_id, "rule_type": "group"}
        )


def test_wildcard_respects_chat_type_and_real_ids(
    manager: ChatManager, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
    SQLModel.metadata.create_all(engine)

    @contextmanager
    def db(auto_commit: bool = True) -> Iterator[Session]:
        with Session(engine, expire_on_commit=False) as session:
            yield session
            if auto_commit:
                session.commit()

    monkeypatch.setattr(sys.modules[ChatManager.__module__], "get_db_session", db)
    monkeypatch.setattr(database, "get_db_session", db)
    try:
        with db() as session:
            session.add(ChatSession(session_id="account-a", platform="qq", user_id="123", account_id="a"))
            session.add(ChatSession(session_id="account-b", platform="qq", user_id="123", account_id="b"))
            session.add(ChatSession(session_id="group", platform="qq", user_id="123", group_id="456"))
            session.add(ChatSession(session_id="other", platform="telegram", user_id="123"))

        resolve = ChatConfigUtils.get_target_session_ids_with_wildcards
        assert resolve({"platform": "qq", "item_id": "*", "rule_type": "private"}) == {"account-a", "account-b"}
        assert resolve({"platform": "*", "item_id": "123", "rule_type": "private"}) == {
            "account-a",
            "account-b",
            "other",
        }
        assert resolve({"platform": "*", "item_id": "*", "rule_type": "group"}) == {"group"}
        assert manager.get_existing_session_by_session_id("unknown") is None
    finally:
        engine.dispose()
