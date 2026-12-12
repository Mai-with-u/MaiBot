"""聊天规则按真实会话匹配，查询失败时保留原始错误。"""

from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator
from unittest.mock import MagicMock, Mock

from sqlmodel import SQLModel, Session, create_engine
import pytest
import sys

from src.chat.message_receive.chat_manager import BotChatSession, ChatManager
from src.chat.message_receive.message import SessionMessage
from src.common.data_models.mai_message_data_model import MessageInfo, UserInfo
from src.common.database import database
from src.common.database.database_model import ChatSession
from src.common.utils import utils_config
from src.common.utils.utils_config import ChatConfigUtils, ExpressionConfigUtils, JargonConfigUtils
from src.common.utils.utils_message import MessageUtils
from src.config.official_configs import ExtraPromptItem, LearningItem, TalkRuleGroup, TalkRuleGroups, TalkRulesItem
from src.maisaka.focus.group_runtime import FocusGroupRuntime
from src.maisaka.runtime import MaisakaHeartFlowChatting
from src.maisaka.scenes.group.behavior import GroupChatScene


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> ChatManager:
    module = sys.modules[ChatManager.__module__]
    manager = ChatManager()
    monkeypatch.setattr(module, "chat_manager", manager)
    fail = Mock(side_effect=OSError("会话查询失败"))
    monkeypatch.setattr(module, "get_db_session", fail)
    monkeypatch.setattr(database, "get_db_session", fail)
    return manager


def test_prompt_rules_match_in_memory_without_database_queries(
    manager: ChatManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager.sessions["session"] = BotChatSession("session", "qq", group_id="0")
    prompts = [ExtraPromptItem(platform="qq", item_id=str(i), prompt=f"规则{i}") for i in range(100)]
    monkeypatch.setattr(utils_config.global_config.chat.reply_style, "chat_prompts", prompts)
    assert ChatConfigUtils.get_chat_prompts_for_chat("session", True) == ["规则0"]


def test_prompt_rules_resolve_session_once_and_keep_order(
    manager: ChatManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = MagicMock()
    monkeypatch.setattr(sys.modules[ChatManager.__module__], "get_db_session", db)
    first = db.return_value.__enter__.return_value.exec.return_value.first
    first.side_effect = [ChatSession(session_id="stored", platform="qq", user_id="123"), None]
    prompts = [
        ExtraPromptItem(platform="qq", item_id="123", prompt="群聊"),
        ExtraPromptItem(platform="qq", item_id="123", rule_type="private", prompt=" 第一条 "),
        ExtraPromptItem(platform="other", item_id="123", rule_type="private", prompt="其他平台"),
        ExtraPromptItem(platform="qq", item_id="123", rule_type="private", prompt="第二条"),
    ]
    monkeypatch.setattr(utils_config.global_config.chat.reply_style, "chat_prompts", prompts)
    assert ChatConfigUtils.get_chat_prompt_for_chat("stored", None) == "第一条\n第二条"
    assert ChatConfigUtils.get_chat_prompts_for_chat("stored", True) == []
    assert db.call_count == 1
    assert ChatConfigUtils.get_chat_prompts_for_chat("missing", None) == []
    assert db.call_count == 2


def test_talk_rules_resolve_session_once_and_preserve_zero(
    manager: ChatManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = MagicMock()
    monkeypatch.setattr(sys.modules[ChatManager.__module__], "get_db_session", db)
    db.return_value.__enter__.return_value.exec.return_value.first.return_value = ChatSession(
        session_id="stored", platform="qq", group_id="1", user_id=None
    )
    rules = [
        TalkRulesItem(platform="qq", item_id="*", value=0.6),
        TalkRulesItem(platform="qq", item_id="1", value=0.0),
        TalkRulesItem(platform="qq", item_id="1", value=0.8),
    ]
    groups = TalkRuleGroups(groups=[TalkRuleGroup(rules=rules)])
    monkeypatch.setattr(utils_config.global_config.chat.reply_timing, "talk_rule_groups", groups)
    assert ChatConfigUtils.get_talk_value("stored", True) == 0.0
    assert db.call_count == 1


def test_running_group_uses_its_stream_even_when_evicted_from_cache(
    manager: ChatManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = BotChatSession("group", "qq", group_id="123")
    runtime = object.__new__(MaisakaHeartFlowChatting)
    runtime.session_id = stream.session_id
    runtime.session_name = "测试群"
    runtime.chat_stream = stream
    runtime._talk_frequency_adjust = 0.5
    monkeypatch.setattr(runtime, "_is_focus_mode_active_for_current_chat", lambda: False)
    rules = [TalkRulesItem(platform="qq", item_id="123", value=0.8)]
    timing = utils_config.global_config.chat.reply_timing
    monkeypatch.setattr(timing, "talk_rule_groups", TalkRuleGroups(groups=[TalkRuleGroup(rules=rules)]))
    style = utils_config.global_config.chat.reply_style
    prompts = [
        ExtraPromptItem(platform="qq", item_id="123", prompt="第一条"),
        ExtraPromptItem(platform="qq", item_id="456", prompt="其他群"),
        ExtraPromptItem(platform="qq", item_id="123", prompt="第二条"),
    ]
    monkeypatch.setattr(style, "chat_prompts", prompts)
    focus = object.__new__(FocusGroupRuntime)
    focus.members = {stream.session_id: runtime}
    monkeypatch.setattr(focus, "is_member_valid", lambda member: True)

    assert manager.get_session_by_session_id(stream.session_id) is None
    assert GroupChatScene().effective_reply_frequency(runtime) == 0.4
    assert focus._roster().endswith("第一条\n第二条")


def test_reply_frequency_preserves_zero_and_surfaces_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    message = SessionMessage("msg", datetime.now(), "qq")
    message.session_id = "session"
    message.message_info = MessageInfo(user_info=UserInfo("123", "测试"))
    resolve = Mock(side_effect=ValueError("频率规则错误"))
    monkeypatch.setattr(ChatConfigUtils, "get_talk_value", resolve)
    message.reply_frequency = 0.0
    MessageUtils.fill_reply_frequency_if_available(message)
    resolve.assert_not_called()
    message.reply_frequency = None
    with pytest.raises(ValueError, match="频率规则错误"):
        MessageUtils.fill_reply_frequency_if_available(message)


@pytest.mark.asyncio
async def test_chat_startup_reports_load_failure_without_losing_active_sessions(manager: ChatManager) -> None:
    active = BotChatSession("active", "qq", user_id="123")
    manager.sessions["active"] = active
    with pytest.raises(OSError, match="会话查询失败"):
        await manager.initialize()
    assert manager.sessions == {"active": active}


@pytest.mark.asyncio
async def test_chat_startup_publishes_only_complete_loads(
    manager: ChatManager, monkeypatch: pytest.MonkeyPatch
) -> None:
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
